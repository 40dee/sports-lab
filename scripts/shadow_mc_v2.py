"""Prospective research only. Read market quotes without modifying primary forecasts."""
import hashlib
import json
import os
import sys
from collections import Counter
import numpy as np
import pandas as pd
import requests
from scripts.game_monte_carlo import get, signature, stamp, query
from scripts.backtest_mc_v2 import anchors, teams, base_name, full_name, history_count
from scripts.history_refetch_probe import history_functions
from scripts import monte_carlo_v2
from scripts.mc_v2_oddspapi import fetch_pinnacle_quotes
from line_edges import saved_quotes
from scripts.game_monte_carlo import CachedQuoteStore

NS="shadow_mc_v2_forecasts"
MC_V2_ANCHOR_SOURCE = os.getenv("MC_V2_ANCHOR_SOURCE", monte_carlo_v2.MC_V2_ANCHOR_SOURCE)
def now(): return pd.Timestamp.now(tz="UTC")
def emit(kind, **data): print(kind,json.dumps(data,allow_nan=False),flush=True)

def dependency_status(side,m,key,cutoff,start):
    if side == "PASS": return "ineligible_pass"
    if not m or side not in ("MORE","LESS") or m.get("direction")!=side or m.get("forecast_id")!=key or not cutoff<=stamp(m.get("generated_at"))<start:
        return "missing_mc_v1"
    return None

def oddspapi_anchors(card, quotes, cutoff, forecast_names=None):
    """Apply the shared Pinnacle matcher and Power Devig once to raw prices."""
    return anchors(card, quotes, cutoff, forecast_names=forecast_names)


def choose_anchors(card, *, live_quotes, cached_quotes, shadow_cutoff, forecast_cutoff,
                   forecast_names, source):
    if source == "oddspapi":
        try:
            return oddspapi_anchors(card, live_quotes(), shadow_cutoff(), forecast_names), "oddspapi"
        except ValueError as error:
            # Require one complete, unambiguous set from a single provider.
            emit("MC_V2_ODDSPAPI_FALLBACK", player=card.get("Player"), game=card.get("Game"),
                 reason=str(error))
    elif source != "the_odds_api":
        raise ValueError("unknown MC_V2_ANCHOR_SOURCE")
    return anchors(card, cached_quotes(), forecast_cutoff, forecast_names=forecast_names), "the_odds_api"


def inference(dry_run=False):
    print('Shadow inference started.',flush=True)
    players=set(); written=0
    current=now()
    day=current.tz_convert("America/Los_Angeles").date().isoformat()
    board=get("board","board") or {}
    scan=stamp(board.get("v4_scan_at"))
    if pd.isna(scan) or scan.tz_convert("America/Los_Angeles").date().isoformat()!=day:
        emit("MC_V2_SHADOW_SKIP",reason="no current board");print("Found 0 eligible players. Wrote 0 shadow forecasts.",flush=True);return
    cards={signature(c):c for c in board.get("v4_rows",[]) if str(c.get("Platform")).lower()=="prizepicks" and c.get("Decoded") and "fantasy" in str(c.get("Stat")).lower() and stamp(c.get("Start (UTC)"))>current}
    if not cards:
        print('Found 0 eligible players. Wrote 0 shadow forecasts.',flush=True);return
    env=history_functions()
    cache={}
    def fetch(url,params,*args,**kwargs):
        if not url.startswith("https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/") or not url.endswith("/gamelog"):
            raise RuntimeError("unexpected provider")
        key=(url,tuple(sorted(params.items())))
        if key not in cache:
            response=requests.get(url,params=params,timeout=25)
            response.raise_for_status()
            cache[key]=response.json()
        return cache[key]
    env["saved_fetch"]=fetch
    forecasts={}; identities={}; last=""
    while True:
        batch=query("""SELECT key,payload FROM sports_records WHERE namespace='forecast' AND updated >= ? AND key>? AND datetime(json_extract(payload, '$.card."Start (UTC)"')) > datetime('now') AND substr(json_extract(payload,'$.card."Start (UTC)"'),1,10) IN (?,?) ORDER BY key LIMIT 100""",((pd.Timestamp.now(tz='UTC')-pd.Timedelta(days=2)).isoformat(),last,day,(pd.Timestamp(day)+pd.Timedelta(days=1)).date().isoformat()))
        if not batch: break
        for key,payload in batch:
            f=json.loads(payload);c=f.get("card") or {}
            try:sig=signature(c)
            except (ValueError,TypeError,KeyError):continue
            identities.setdefault((teams(c["Game"]),c["Start (UTC)"]),{}).setdefault(base_name(c["Player"]),set()).add(full_name(c["Player"]))
            created=stamp(f.get("created_at"))
            if sig in cards and pd.notna(created) and created<current and (sig not in forecasts or created<stamp(forecasts[sig][1]["created_at"])):
                forecasts[sig]=(key,f)
        last=batch[-1][0]
    live = None
    cached = None

    def live_quotes():
        nonlocal live
        if live is None:
            try:
                live = fetch_pinnacle_quotes((cards[sig] for sig in forecasts), day)
            except (ValueError, TypeError, KeyError) as error:
                emit("MC_V2_ODDSPAPI_FETCH_FAILED", error=type(error).__name__,
                     reason=str(error) if isinstance(error, ValueError) else type(error).__name__)
                live = []
        return live

    def cached_quotes():
        nonlocal cached
        if cached is None:
            cached, _ = saved_quotes(CachedQuoteStore(), day)
        return cached

    counts=Counter()
    for sig,c in cards.items():
        key=None
        try:
            if sig not in forecasts:raise ValueError("no frozen forecast")
            key,f=forecasts[sig];r=f["result"];start=stamp(c["Start (UTC)"]);cutoff=stamp(f["created_at"])
            if now()>=start:raise ValueError("game started")
            if get(NS,"V2-A:"+key) and get(NS,"V2-B:"+key):
                counts["already_saved"]+=1;continue
            m=get("monte_carlo_results","player-game-mc-v1:"+key)
            side=r["direction"]
            status=dependency_status(side,m,key,cutoff,start)
            if status: raise ValueError(status)
            # The live quote may postdate the frozen primary forecast, but it
            # must precede this shadow evaluation and the start of the game.
            a, anchor_source = choose_anchors(
                c, live_quotes=live_quotes, cached_quotes=cached_quotes,
                shadow_cutoff=now, forecast_cutoff=cutoff,
                forecast_names=identities.get((teams(c["Game"]),c["Start (UTC)"]),{}),
                source=MC_V2_ANCHOR_SOURCE,
            )
            history=r["games"]
            if isinstance(history,dict):history=get("source",history["source_ref"])["data"]
            if isinstance(history,str):history=json.loads(history)
            ids=set(pd.DataFrame(history).PLAYER_ID.dropna().astype(str))
            pid=str(r.get("player_id") or (next(iter(ids)) if len(ids)==1 else ""))
            if not pid or ids!={pid}:raise ValueError("ambiguous frozen player ID")
            h=env["fetch_player_history"](pid,c["Player"],season=f["season"])
            if h.attrs.get("history_warnings") or set(h.PLAYER_ID.astype(str))!={pid}:raise ValueError("history validation failed")
            if history_count(h,cutoff)<30:raise ValueError("requires 30 appearances")
            v=monte_carlo_v2.simulate_synthetic_pinnacle_fantasy(None,cutoff,a,float(c["Line"]),side,int(hashlib.sha256(key.encode()).hexdigest()[:16],16),history_override=h)
            calculated=now()
            if calculated>=start:raise ValueError("game started during simulation")
            common=dict(forecast_id=key,player_id=pid,stat_type=c["Stat"],line=float(c["Line"]),direction=side,calculated_at=calculated.isoformat(),start=start.isoformat(),day=day,forecast_created=cutoff.isoformat(),anchors=a,anchor_source=anchor_source,devig_method="power",analytical=float(m["analytical_calibrated"]),mc_v1=float(m["simulated_probability"]),history_games=30,history_provenance="prospective ESPN fetch",model_version="mc-v2-shadow-v1")
            args=[]
            for variant in ("A","B"):
                engine="V2-"+variant
                row=dict(common,engine_id=engine,probability=v[variant])
                args.extend((NS,engine+":"+key,json.dumps(row,allow_nan=False),calculated.isoformat()))
            if now()>=start:raise ValueError("game started before write")
            players.add(pid)
            counts["eligible_pairs"]+=1
            if dry_run:
                emit("MC_V2_SHADOW_DRY_RUN",forecast_id=key,player_id=pid,anchor_source=anchor_source,probability_A=v["A"],probability_B=v["B"])
                continue
            before={engine:get(NS,engine+":"+key) for engine in ("V2-A","V2-B")}
            if now()>=start:raise ValueError("game started before write")
            query("INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?),(?,?,?,?) ON CONFLICT(namespace,key) DO NOTHING",tuple(args))
            for engine in ("V2-A","V2-B"):
                saved=get(NS,engine+":"+key)
                if not saved:raise RuntimeError("shadow readback missing")
                if before[engine] is None and saved.get("calculated_at")==calculated.isoformat():written+=1
            counts["paired_write_attempts"]+=1
        except Exception as exc:
            counts["excluded"]+=1
            emit("MC_V2_SHADOW_EXCLUSION",forecast_id=key,player=c.get("Player"),reason=str(exc) if isinstance(exc,ValueError) else type(exc).__name__)
    emit("MC_V2_SHADOW",day=day,candidates=len(cards),counts=dict(counts),dry_run=dry_run,eligible_players=len(players),verified_new_records=written)
    print(f"Found {len(players)} eligible players. Wrote {written} shadow forecasts.",flush=True)

def settlement():
    # Existing V3 grades are authoritative; never regrade or write outcomes.
    last=""; days={}
    while True:
        rows=query("""SELECT s.key,s.payload,g.payload FROM sports_records s LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=json_extract(s.payload,'$.forecast_id') WHERE s.namespace=? AND s.key>? ORDER BY s.key LIMIT 100""",(NS,last))
        if not rows:break
        for key,sp,gp in rows:
            s=json.loads(sp);g=json.loads(gp) if gp else {}
            bucket=days.setdefault((s["day"],s["engine_id"]),[])
            if g.get("outcome") in ("WIN","LOSS"):
                bucket.append((int(g["outcome"]=="WIN"),s))
        last=rows[-1][0]
    for (day,engine),rows in sorted(days.items()):
        emit("MC_V2_SHADOW_SETTLEMENT",day=day,engine=engine,n=len(rows),brier={name:float(np.mean([(s[field]-y)**2 for y,s in rows])) if rows else None for name,field in (("shadow","probability"),("Analytical","analytical"),("MC_V1","mc_v1"))})

if __name__=="__main__":
    try:
        settlement() if "--settle" in sys.argv else inference(dry_run="--dry-run" in sys.argv)
    except Exception as exc:
        emit("MC_V2_SHADOW_ERROR",error=type(exc).__name__)
        if "--strict" in sys.argv:raise
