"""Read-only audit of saved insufficient-evidence grades; no app imports."""
import json
import os
import urllib.request
import urllib.parse
import unicodedata
import re
from collections import Counter

def get_json(url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)

def query(sql, args):
    assert sql.lstrip().upper().startswith("SELECT ")
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    body = {"requests": [{"type":"execute","stmt":{"sql":sql,"args":[{"type":"text","value":str(a)} for a in args]}},{"type":"close"}]}
    result = get_json(url, json.dumps(body).encode(), {"Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})["results"][0]
    if result["type"] != "ok":
        raise RuntimeError("Read-only SELECT failed")
    return [[v.get("value") for v in row] for row in result["response"]["result"]["rows"]]

def norm(name):
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii","ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(jr|sr|ii|iii|iv|v)\.?$", "", s).strip())

def inspect(summary, event, player_id, name):
    header = summary.get("header") or {}
    competitions = header.get("competitions") or []
    if str(header.get("id") or "") != event and not any(str(c.get("id")) == event for c in competitions):
        return "Justified Exclusion", "ESPN event identity not verified", []
    if not any(c.get("status",{}).get("type",{}).get("completed") for c in competitions):
        return "Justified Exclusion", "ESPN event not confirmed final", []
    matches = []
    for group in (summary.get("boxscore") or {}).get("players", []):
        for section in group.get("statistics", []):
            for row in section.get("athletes", []):
                athlete = row.get("athlete") or {}
                aid = str(athlete.get("id") or "")
                exact = bool(player_id and aid == player_id)
                name_match = bool(norm(name) and norm(name) == norm(athlete.get("displayName") or athlete.get("fullName")))
                if not (exact or name_match):
                    continue
                values = row.get("stats") or []
                labels = section.get("labels") or []
                stats = dict(zip(labels, values)) if len(labels) == len(values) else {}
                matches.append({"id":aid,"name":athlete.get("displayName"),"exact_id":exact,"name_match":name_match,"team":group.get("team",{}).get("id"),"didNotPlay":row.get("didNotPlay"),"reason":row.get("reason"),"stats":stats})
    exact = [m for m in matches if m["exact_id"]]
    named = [m for m in matches if m["name_match"]]
    # A name-only match is evidence for investigation, not a verified identity.
    selected = exact or (named if len({m["id"] for m in named}) == 1 else [])
    for m in selected:
        minutes = str(m["stats"].get("MIN","")).strip()
        try:
            played = sum(float(v) for v in minutes.split(":")) > 0
        except ValueError:
            played = False
        if played and m["didNotPlay"] is not True:
            if m["exact_id"] and not m["name_match"]:
                return "Justified Exclusion", "Frozen ID played but name differs; identity review required", matches
            if m["exact_id"]:
                return "Grading Bug", "Frozen ID and name match; positive minutes", matches
            return "Grading Bug", "Potential ID mismatch: unique normalized name played; identity requires confirmation", matches
    if exact and all(m["didNotPlay"] is True for m in exact) and any(m["name_match"] for m in exact):
        return "Valid DNP", "ESPN explicitly marks frozen player DNP", matches
    return "Justified Exclusion", "No verified participation or explicit DNP; inspect identity and box score completeness", matches

def main():
    cursor = ""
    records = []
    while True:
        page = query("""SELECT g.key,g.payload,f.payload FROM sports_records g
          LEFT JOIN sports_records f ON f.namespace='forecast' AND f.key=g.key
          WHERE g.namespace='grade' AND g.key>?
          AND UPPER(json_extract(g.payload,'$.outcome'))='EXCLUDED_INSUFFICIENT_EVIDENCE'
          ORDER BY g.key LIMIT 50""", (cursor,))
        if not page:
            break
        for key, grade, forecast in page:
            records.append((key,json.loads(grade),json.loads(forecast) if forecast else {}))
            cursor = key
    trace(records)
    print("RAW_EXCLUSION_COUNT",len(records),flush=True)
    print("SCOPE: all saved insufficient-evidence grades; no arbitrary LIMIT 17. Dashboard dedup/date filters may differ.",flush=True)
    cache = {}
    counts = Counter()
    for key, grade, f in records:
        card = f.get("card") or {}
        event = str(grade.get("event_id") or f.get("event_id") or "")
        pid = str((f.get("result") or {}).get("player_id") or "")
        name = card.get("Player")
        if event not in cache:
            try:
                cache[event] = get_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?"+urllib.parse.urlencode({"event":event})) if event.isdigit() else None
            except Exception as e:
                cache[event] = {"audit_fetch_error":type(e).__name__}
        summary = cache[event]
        if not summary or "audit_fetch_error" in summary:
            verdict, detail, matches = "Justified Exclusion", "ESPN unavailable or missing event ID; not independently validated", []
        else:
            verdict, detail, matches = inspect(summary,event,pid,name)
        counts[verdict] += 1
        print("AUDIT_ROW",json.dumps({"forecast_id":key,"player":name,"event_id":event,"stat":card.get("Stat"),"line":card.get("Line"),"frozen_player_id":pid,"exclusion_reason":grade.get("note") or grade.get("reason"),"grade":grade,"verdict":verdict,"detail":detail,"espn_matches":matches},ensure_ascii=False),flush=True)
    print("AUDIT_SUMMARY",json.dumps(dict(counts)),flush=True)
    print("EXPECTED_COUNT_MATCH",len(records)==17,flush=True)


def trace(records):
    import ast, hashlib, math
    from pathlib import Path
    from decimal import Decimal
    from datetime import datetime, timedelta, timezone
    from types import SimpleNamespace
    import pandas as pd
    import numpy as np
    from result_scopes import standard_playable_rows, timestamp, normalized
    tree = ast.parse(Path("app.py").read_text())
    env = dict(pd=pd,np=np,Decimal=Decimal,hashlib=hashlib,re=re,json=json,encode=lambda x:json.dumps(x,sort_keys=True))
    def load(node):
        exec(compile(ast.Module(body=[node],type_ignores=[]),"app.py","exec"),env)
    for name in ("utc_timestamp","identity","fantasy_weights","market_signature","unique_forecasts"):
        load(next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name))
    cols=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="market_columns"]
    load(cols[0]); env["_base_market_columns"]=env["market_columns"]; load(cols[-1])
    # Fetch compact metadata for ALL forecasts, not only excluded ones: a settled
    # earlier forecast can displace an excluded forecast.
    forecasts=[]; grades={}; cursor=""
    for ns in ("forecast","grade"):
        cursor=""
        while True:
            if ns=="forecast":
                fields=("Fixture ID","Platform","Player","Stat Key","Period","Line","Line Type","Line type","Game","Start (UTC)","Stat","Available Sides")
                card="json_object("+",".join("'"+k+"',json_extract(payload,'$.card.\""+k+"\"')" for k in fields)+")"
                expr="json_object('created_at',json_extract(payload,'$.created_at'),'event_id',json_extract(payload,'$.event_id'),'card',"+card+",'result',json_object('direction',json_extract(payload,'$.result.direction'),'selection_allowed',json_extract(payload,'$.result.selection_allowed'),'tie',json_extract(payload,'$.result.tie')))"
            else:
                expr="json_object('status',json_extract(payload,'$.status'),'outcome',json_extract(payload,'$.outcome'))"
            page=query("SELECT key,"+expr+" FROM sports_records WHERE namespace=? AND key>? ORDER BY key LIMIT 100",(ns,cursor))
            if not page: break
            for key,payload in page:
                obj=json.loads(payload); cursor=key
                if ns=="forecast": forecasts.append((key,obj))
                else: grades[key]=obj
    unique=env["unique_forecasts"](forecasts)
    unique_ids={k for k,f in unique}
    winners={env["market_signature"](f["card"],f.get("event_id")):k for k,f in unique}
    rows=[]
    for key,f in unique:
        c=f["card"]; r=f["result"]; g=grades.get(key,{})
        tier=c.get("Line Type") or c.get("Line type") or "Unverified"
        sides=c.get("Available Sides")
        # SQLite json_extract returns 0/1 for booleans; restore Python bool semantics.
        allowed=r.get("selection_allowed")
        selectable=allowed!=0 and r.get("direction") in ("MORE","LESS") and not r.get("tie") and (r.get("direction") in sides if isinstance(sides,list) else str(tier).lower() in ("standard","regular"))
        rows.append({"ID":key,"Platform":c.get("Platform"),"Line type":tier,"Selectable":selectable,"Created (UTC)":f.get("created_at"),"Start (UTC)":c.get("Start (UTC)"),"Outcome":g.get("outcome","PENDING"),"Grade status":g.get("status"),"Event":f.get("event_id"),"Player":c.get("Player"),"Stat columns":env["market_columns"](c),"Period":c.get("Period") or "fullgame"})
    kept=standard_playable_rows(rows)
    byid={r["ID"]:r for r in rows}
    def sig(r):
        return (str(r["Event"]),normalized(r["Player"]),tuple(sorted(r["Stat columns"] or [])),str(r["Period"]).lower())
    keptmap={sig(r):r["ID"] for r in kept}
    keptids={r["ID"] for r in kept}
    counts=Counter(); dates={}
    for key,g,f in records:
        c=f.get("card") or {}; row=byid.get(key); replacement=None
        if not row:
            reason="unique_forecasts dedup or missing forecast"
            replacement=winners.get(env["market_signature"](c,f.get("event_id"))) if c else None
        elif str(row["Platform"]).lower()!="prizepicks": reason="platform"
        elif str(row["Line type"]).lower() not in ("standard","regular"): reason="line type"
        elif not row["Selectable"]: reason="not selectable"
        elif not timestamp(row["Created (UTC)"]) or not timestamp(row["Start (UTC)"]) or timestamp(row["Created (UTC)"])>=timestamp(row["Start (UTC)"]): reason="pregame eligibility"
        elif not row["Event"] or not row["Stat columns"] or not row["Player"]: reason="identity"
        elif key not in keptids:
            reason="earliest selectable line per stat"; replacement=keptmap.get(sig(row))
        elif row["Platform"]!="prizepicks": reason="dashboard exact platform filter"
        else: reason="visible all dates"
        counts[reason]+=1
        print("FILTER_TRACE",json.dumps({"id":key,"player":c.get("Player"),"stat":c.get("Stat"),"line":c.get("Line"),"line_type":c.get("Line Type") or c.get("Line type"),"reason":reason,"retained_id":replacement,"retained_outcome":grades.get(replacement,{}).get("outcome")}),flush=True)
        event=str(f.get("event_id") or g.get("event_id") or "")
        start=timestamp(c.get("Start (UTC)"))
        print("FROZEN_CARD",json.dumps({"id":key,"player":c.get("Player"),"game":c.get("Game"),"start_utc":c.get("Start (UTC)"),"event_id":event,"grade_event_id":g.get("event_id"),"fixture_id":c.get("Fixture ID"),"team":c.get("Team"),"opponent":c.get("Opponent")}),flush=True)
        if start:
            day=start.date()
            for offset in (-1,0,1):
                d=(day+timedelta(days=offset)).strftime("%Y%m%d")
                if d not in dates:
                    try:
                        data=get_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/scoreboard?dates="+d+"&limit=100")
                        dates[d]=[{"id":e.get("id"),"date":e.get("date"),"name":e.get("name"),"teams":[{"id":t.get("team",{}).get("id"),"name":t.get("team",{}).get("displayName"),"abbreviation":t.get("team",{}).get("abbreviation")} for comp in e.get("competitions",[]) for t in comp.get("competitors",[])]} for e in data.get("events",[])]
                    except Exception as exc: dates[d]={"error":type(exc).__name__}
                    print("ESPN_SCOREBOARD",json.dumps({"date":d,"events":dates[d]}),flush=True)

    from collections import defaultdict
    from zoneinfo import ZoneInfo
    date_groups=defaultdict(list)
    for key,g,f in records:
        c=f.get("card") or {}
        stamp=timestamp(c.get("Start (UTC)"))
        day=stamp.astimezone(ZoneInfo("America/Los_Angeles")).date().isoformat() if stamp else "Unknown"
        if key in keptids and c.get("Platform")=="prizepicks":
            date_groups[day].append({"id":key,"player":c.get("Player"),"stat":c.get("Stat"),"line":c.get("Line")})
        print("EXCLUSION_TIMELINE",json.dumps({"id":key,"player":c.get("Player"),"created_at":f.get("created_at"),"graded_at":g.get("graded_at"),"reason":g.get("note"),"date_pacific":day}),flush=True)
    print("DATE_FILTER_GROUPS",json.dumps(dict(date_groups)),flush=True)
    print("DATE_FILTER_COUNTS",json.dumps({d:len(v) for d,v in date_groups.items()}),flush=True)
    print("FILTER_SUMMARY",json.dumps(dict(counts)),flush=True)
    for event in sorted({str(f.get("event_id") or g.get("event_id") or "") for _,g,f in records}):
        if not event.isdigit(): continue
        try:
            data=get_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event="+event)
            print("EVENT_ROSTER",json.dumps({"event":event,"header":data.get("header"),"players":[{"team":p.get("team",{}).get("displayName"),"athletes":[{"id":a.get("athlete",{}).get("id"),"name":a.get("athlete",{}).get("displayName"),"dnp":a.get("didNotPlay"),"reason":a.get("reason")} for section in p.get("statistics",[]) for a in section.get("athletes",[])]} for p in data.get("boxscore",{}).get("players",[])]}),flush=True)
        except Exception as exc: print("EVENT_ROSTER_ERROR",event,type(exc).__name__,flush=True)


if __name__ == "__main__":
    main()
