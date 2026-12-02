"""Phase A only: retrospective ESPN coverage, SELECT-only Turso."""
import ast
import json
import os
import sqlite3
from pathlib import Path
from datetime import datetime, timezone
from collections import Counter
import numpy as np
import pandas as pd
import requests
from scripts.backtest_mc_v2 import anchors, teams, base_name, full_name, stamp, capture_quotes, MARKETS, history_count
from scripts.monte_carlo import query as database_query

def query(sql, args):
    if not sql.lstrip().upper().startswith("SELECT "):
        raise RuntimeError("Read-only query required")
    return database_query(sql, args)

def load_cohort():
    quotes=[]
    last=""
    while True:
        batch=query("SELECT key,payload FROM sports_records WHERE namespace='source' AND key LIKE 'the_odds_api_game_v2:%' AND key>? ORDER BY key LIMIT 20",(last,))
        if not batch:break
        for key,payload in batch:
            r=json.loads(payload); t=stamp(r.get("fetched_at")); e=r.get("event") or {}
            if t and all(e.get(k) for k in ("id","home_team","away_team","commence_time")):
                quotes.extend(capture_quotes(e,t.isoformat(),t,MARKETS))
        last=batch[-1][0]
    rows=[]; eligible=[]; funnel=Counter({k:0 for k in ("player_match","game_match","timestamp","PTS_anchor","REB_anchor","AST_anchor","history_15","history_30")}); skipped=Counter(); last=""; total=0; diagnosed=0
    identities={}
    for game, start, name in query("SELECT DISTINCT json_extract(payload,'$.card.Game'),json_extract(payload,'$.card.Start (UTC)'),json_extract(payload,'$.card.Player') FROM sports_records WHERE namespace='forecast'",()):
        identities.setdefault((teams(game),start),{}).setdefault(base_name(name),set()).add(full_name(name))
    while True:
        batch=query("""SELECT f.key,f.payload,g.payload,m.payload FROM sports_records f
        JOIN sports_records g ON g.namespace='grade' AND g.key=f.key
        JOIN sports_records m ON m.namespace='monte_carlo_results' AND m.key='player-game-mc-v1:'||f.key
        LEFT JOIN sports_records a ON a.namespace='audit_error' AND a.key=f.key
        WHERE f.namespace='forecast' AND f.key>? AND lower(json_extract(f.payload,'$.card.Stat')) LIKE '%fantasy%'
        AND json_extract(g.payload,'$.outcome') IN ('WIN','LOSS')
        AND COALESCE(json_extract(a.payload,'$.legacy_retired'),0)=0 ORDER BY f.key LIMIT 30""",(last,))
        if not batch:break
        for key,fp,gp,mp in batch:
            total+=1
            f,g,m=map(json.loads,(fp,gp,mp)); c=f["card"]; r=f["result"]
            try:
                cutoff=stamp(f["created_at"]); start=stamp(c["Start (UTC)"]); generated=stamp(m["generated_at"])
                side=r["direction"]
                if not cutoff or not start or not generated or not cutoff<=generated<start or side not in ("MORE","LESS") or m["direction"]!=side or m["forecast_id"]!=key:
                    raise ValueError("invalid frozen pairing")
                p0=float(m["analytical_calibrated"]); p1=float(m["simulated_probability"])
                if not all(np.isfinite(p) and 0<=p<=1 for p in (p0,p1)):raise ValueError("invalid baseline probability")
                a=anchors(c,quotes,cutoff,funnel,identities.get((teams(c["Game"]),c["Start (UTC)"]),{}))
                h=r["games"]
                if isinstance(h,dict):
                    src=query("SELECT payload FROM sports_records WHERE namespace='source' AND key=?",(h["source_ref"],))
                    if not src:raise ValueError("missing history source")
                    h=json.loads(src[0][0])["data"]
                if isinstance(h,str):h=json.loads(h)
                eligible.append((key,f,c,r,cutoff,h))
            except (ValueError,TypeError,KeyError,IndexError,ZeroDivisionError) as e:
                skipped[str(e) if isinstance(e,ValueError) else type(e).__name__]+=1
                pass
        last=batch[-1][0]
    if len(eligible)!=94 or funnel["AST_anchor"]!=94:
        raise RuntimeError(f"Expected 94 anchor-complete forecasts; got {len(eligible)} / {funnel['AST_anchor']}")
    return eligible

def history_functions():
    # Load unchanged function bodies without executing Streamlit app startup.
    tree=ast.parse(Path("app.py").read_text())
    names={"history_connection","saved_fetch","stat_number","stat_minutes","parse_player_log","fetch_player_history"}
    nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    assert {n.name for n in nodes}==names
    for n in nodes:
        n.decorator_list=[]
    env=dict(pd=pd,sqlite3=sqlite3,json=json,datetime=datetime,timezone=timezone,requests=requests,HISTORY_DB=Path("research_outputs/history_probe_cache.sqlite3"))
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"app.py","exec"),env)
    return env

def main():
    out=Path("research_outputs"); out.mkdir(exist_ok=True)
    cohort=load_cohort()
    env=history_functions()
    original=env["saved_fetch"]
    calls=[]; names=[]
    def observe(url,params,*args,**kwargs):
        if not url.startswith("https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/") or not url.endswith("/gamelog"):
            raise RuntimeError("Unexpected provider request")
        data=original(url,params,*args,**kwargs)
        calls.append(int(params["season"])-1)
        athlete=data.get("athlete") or {}
        if isinstance(athlete,dict) and str(athlete.get("id",""))==str(active_id):
            name=athlete.get("displayName") or athlete.get("fullName")
            if name:names.append(name)
        return data
    env["saved_fetch"]=observe
    records=[]
    for key,f,c,r,cutoff,h in cohort:
        cutoff=pd.Timestamp(cutoff)
        year=cutoff.year if cutoff.month>=10 else cutoff.year-1
        season=f"{year}-{str(year+1)[-2:]}"
        frozen=pd.DataFrame(h)
        ids=set(frozen["PLAYER_ID"].dropna().astype(str))
        active_id=str(r.get("player_id") or (next(iter(ids)) if len(ids)==1 else ""))
        rec=dict(forecast_id=key,player_id=active_id,player_name=c["Player"],forecast_season=season,forecast_creation_timestamp=cutoff.isoformat(),frozen_history_count=history_count(h,cutoff),status="ok",identity_changed=None,n_pre_cutoff=None)
        calls.clear(); names.clear()
        try:
            if not active_id or ids!={active_id}:raise ValueError("identity_ambiguous")
            frame=env["fetch_player_history"](active_id,c["Player"],season=season)
            if set(calls)!={year,year-1} or frame.attrs.get("history_warnings"):
                rec["status"]="season_mismatch"
            else:
                if set(frame.PLAYER_ID.astype(str))!={active_id}:raise ValueError("identity_ambiguous")
                frame=frame.drop_duplicates(["PLAYER_ID","GAME_ID"]).copy()
                frame=frame[pd.to_datetime(frame.GAME_DATE,utc=True,errors="coerce")<cutoff]
                core=frame[["PTS","REB","AST"]].apply(pd.to_numeric,errors="coerce")
                rec["n_pre_cutoff"]=int(np.isfinite(core).all(axis=1).sum())
                if rec["n_pre_cutoff"]<rec["frozen_history_count"]:
                    rec["status"]="fetch_returned_fewer_than_frozen"
            if names:
                rec["identity_changed"]=any(full_name(n)!=full_name(c["Player"]) for n in names)
        except Exception as e:
            rec["status"]="identity_ambiguous" if str(e)=="identity_ambiguous" else "fetch_error"
            rec["error_type"]=type(e).__name__
        rec["fetched_seasons"]=sorted(set(calls))
        records.append(rec)
        if rec["status"]=="fetch_returned_fewer_than_frozen":break
    status=Counter(r["status"] for r in records)
    counts=pd.Series([r["n_pre_cutoff"] for r in records if r["status"]=="ok"],dtype="int64")
    summary=dict(mode="R",provenance="retrospective; source may postdate forecast",season_mismatch=status["season_mismatch"],fetch_returned_fewer_than_frozen=status["fetch_returned_fewer_than_frozen"],identity_changed=sum(r["identity_changed"] is True for r in records),identity_unknown=sum(r["identity_changed"] is None for r in records),processed=len(records),status_counts=dict(status))
    summary.update(aggregate_forecasts=len(counts),excluded_forecasts=len(records)-len(counts),unprocessed_forecasts=len(cohort)-len(records))
    summary.update(n_ge_30=int((counts>=30).sum()),n_between_15_29=int(counts.between(15,29).sum()),n_lt_15=int((counts<15).sum()),minimum=int(counts.min()) if len(counts) else None,maximum=int(counts.max()) if len(counts) else None,mean=float(counts.mean()) if len(counts) else None,median=float(counts.median()) if len(counts) else None,histogram={"<10":int((counts<10).sum()),"10-14":int(counts.between(10,14).sum()),"15":int((counts==15).sum()),"16-19":int(counts.between(16,19).sum()),"20-24":int(counts.between(20,24).sum()),"25-29":int(counts.between(25,29).sum()),"30+":int((counts>=30).sum())})
    path=out/f"history_refetch_probe_{os.getenv('GITHUB_RUN_ID','local')}.json"
    path.write_text(json.dumps(dict(summary=summary,per_forecast=records),indent=2))
    print("HISTORY_REFETCH_PROBE",json.dumps(summary),flush=True)
    if status["fetch_returned_fewer_than_frozen"]>0:raise SystemExit(1)

if __name__=="__main__":
    main()
