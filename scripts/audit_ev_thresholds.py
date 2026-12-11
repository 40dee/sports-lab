"""Read-only saved-board EV audit. No app startup, provider calls or writes."""
import ast
import argparse
import hashlib
import json
import math
import os
import re
import sys
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import pandas as pd
from line_edges import saved_quotes
from market_compare import matchup_key

def query(sql, args=()):
    if not sql.lstrip().upper().startswith("SELECT "):
        raise ValueError("Only SELECT permitted")
    url = urlsplit(os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://", 1))
    if url.scheme != "https" or not url.hostname or not url.hostname.endswith(".turso.io"):
        raise ValueError("Invalid Turso host")
    body = {"requests":[{"type":"execute","stmt":{"sql":sql,"args":[{"type":"text","value":str(a)} for a in args],"want_rows":True}},{"type":"close"}]}
    req = Request("https://"+url.netloc+"/v2/pipeline", data=json.dumps(body).encode(),
                  headers={"Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})
    with urlopen(req, timeout=60) as response:
        result = json.load(response)["results"][0]
    if result["type"] != "ok":
        raise RuntimeError("Read-only query failed")
    return [[cell.get("value") for cell in row] for row in result["response"]["result"]["rows"]]

def load_helpers():
    tree = ast.parse((Path(__file__).resolve().parents[1]/"app.py").read_text())
    env = dict(pd=pd, math=math, re=re, hashlib=hashlib, Decimal=Decimal,
               encode=lambda v:json.dumps(v,default=str,sort_keys=True,allow_nan=False))
    names = ("utc_timestamp","identity","fantasy_weights","market_columns","market_signature",
             "unique_forecasts","forecast_index","saved_prediction","normalize_player","engine_team_key",
             "engine_no_vig","pick_offered_sides","ui_number","line_edge_info","consensus_edge_info","_has_pinnacle")
    for name in names:
        nodes = [n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name]
        if not nodes:
            raise RuntimeError("Missing production helper: "+name)
        for node in nodes:
            node.decorator_list=[]
            exec(compile(ast.Module(body=[node],type_ignores=[]),"app.py","exec"),env)
            if name=="market_columns" and node is nodes[0]:
                env["_base_market_columns"]=env[name]
    return env

def valid_pair(book):
    try:
        a,b=float(book["more"]),float(book["less"])
        return 0<=a<=1 and 0<=b<=1 and abs(a+b-1)<1e-6
    except (TypeError,ValueError,KeyError):
        return False

def main():
    e=load_helpers()
    now=datetime.now(timezone.utc)
    tz=ZoneInfo("America/Los_Angeles")
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument("date", nargs="?", default=now.astimezone(tz).date().isoformat())
    day=datetime.strptime(parser.parse_args().date,"%Y-%m-%d").date()
    start=datetime.combine(day,datetime.min.time(),tz).astimezone(timezone.utc)
    end=datetime.combine(day+timedelta(days=1),datetime.min.time(),tz).astimezone(timezone.utc)
    data=query("SELECT payload,updated FROM sports_records WHERE namespace='board' AND key='board'")
    if len(data)!=1:
        raise RuntimeError("Saved board missing")
    board=json.loads(data[0][0])
    rows=board.get("v4_rows") or []
    def today(c):
        stamp=e["utc_timestamp"](c.get("Start (UTC)"))
        return pd.notna(stamp) and start<=stamp<end
    cards={e["identity"](c):c for c in rows if today(c) and str(c.get("Platform","")).lower()=="prizepicks" and str(c.get("Line Type","")).lower() in ("standard","regular")}
    forecasts=[]
    cursor=""
    while True:
        page=query("""SELECT key,json_object('id',json_extract(payload,'$.id'),'created_at',json_extract(payload,'$.created_at'),'event_id',json_extract(payload,'$.event_id'),'card',json_extract(payload,'$.card'),'result',json_object('direction',json_extract(payload,'$.result.direction'),'market',json_extract(payload,'$.result.market'))) FROM sports_records WHERE namespace='forecast' AND key>? AND julianday(json_extract(payload,'$.card."Start (UTC)"'))>=julianday(?) AND julianday(json_extract(payload,'$.card."Start (UTC)"'))<julianday(?) ORDER BY key LIMIT 100""",(cursor,start.isoformat(),end.isoformat()))
        if not page:break
        for key,payload in page:
            cursor=key
            forecasts.append((key,json.loads(payload)))
    index=e["forecast_index"](forecasts)
    class ReadStore:
        def query(self,sql,args,read=True):
            return query(sql,args)
    quotes,captures=saved_quotes(ReadStore(),day.isoformat())
    games=defaultdict(list)
    for row in rows+quotes:
        games[matchup_key(row.get("Game"),e["engine_team_key"])].append(row)
    counts=Counter()
    additional=Counter()
    baseline=Counter()
    for card in cards.values():
        counts["standard_total"]+=1
        frozen=e["saved_prediction"](index,card) or {}
        result=frozen.get("result") or {}
        direction=result.get("direction")
        upcoming=e["utc_timestamp"](card["Start (UTC)"])>now
        if upcoming:counts["upcoming_standard"]+=1
        if direction in ("MORE","LESS"):counts["with_model_direction"]+=1
        info=e["consensus_edge_info"](card,result,games[matchup_key(card.get("Game"),e["engine_team_key"])])
        market=info.get("market") or {}
        exact=market.get("match_method")=="teams-time-player-stat-period-line"
        pin=exact and any(str(b.get("book","")).lower()=="pinnacle" and valid_pair(b) for b in (market.get("books") or [market]) if isinstance(b,dict))
        if pin:counts["valid_exact_pinnacle"]+=1
        p=info.get("best_probability")
        high=bool(info.get("sharp_ev"))
        low=p is not None and p>=.535
        moved=bool(info.get("line_edge"))
        stat=card.get("Stat","Unknown")
        for label,flag in (("sharp_54",high),("aligned_535",info.get("aligned")),("sharp_535",low),("pinnacle_backed_535",pin and low),("moved_line",moved),("additional_exact",low and not high)):
            if flag:counts[label]+=1
        if high:baseline[stat]+=1
        if low and not high:additional[stat]+=1
        # Actual Plays filter also requires a model direction and upcoming game.
        if upcoming and direction in ("MORE","LESS"):
            counts["ui_eligible"]+=1
            if high or moved:counts["ui_sharp_54"]+=1
            if low or moved:counts["ui_sharp_535"]+=1
            if low and not high and not moved:
                counts["ui_additional"]+=1
                print("ADDITIONAL_UI",json.dumps(dict(player=card.get("Player"),stat=stat,line=card.get("Line"),side=info.get("best_side"),probability=p)),flush=True)
    keys=("standard_total","upcoming_standard","with_model_direction","valid_exact_pinnacle","sharp_54","aligned_535","sharp_535","pinnacle_backed_535","moved_line","additional_exact","ui_eligible","ui_sharp_54","ui_sharp_535","ui_additional")
    print("AUDIT_SCOPE",json.dumps(dict(day=str(day),read_at=now.isoformat(),board_updated=data[0][1],saved_quotes=len(quotes),forecast_count=len(forecasts),scope="Unique Standard/Regular PrizePicks cards starting today Pacific; separate upcoming UI approximation")),flush=True)
    print("EV_COUNTS",json.dumps({k:counts[k] for k in keys}),flush=True)
    print("SHARP_54_BY_STAT",json.dumps(dict(baseline)),flush=True)
    print("ADDITIONAL_535_BY_STAT",json.dumps(dict(additional)),flush=True)
    if not cards:print("WARNING: no current-day standard cards in saved board; do not interpret as verified empty live slate")

if __name__=="__main__":
    main()
