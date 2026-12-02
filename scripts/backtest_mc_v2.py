"""Read-only matched replay; no provider calls or production writes."""
import csv
import hashlib
import json
from collections import Counter
import numpy as np
import pandas as pd
from scripts.monte_carlo import query
from scripts.monte_carlo_v2 import simulate_synthetic_pinnacle_fantasy
from sportsbook_capture import capture_quotes
from odds_fallback import MARKETS
from market_compare import compare_no_vig
from line_edges import stamp
import re

def norm(s):
    return re.sub(r"[^a-z0-9]","",str(s).lower())

def cols(c):
    v=c.get("Stat Key")
    return tuple(v.split("+") if isinstance(v,str) else v or [])

def anchors(card, quotes, cutoff):
    start=stamp(card["Start (UTC)"])
    rows=[q for q in quotes if q["Platform"]=="pinnacle"
          and stamp(q["Provider fetched at"])<=cutoff
          and stamp(q["Odds checked (UTC)"])<=cutoff
          and 0<=(cutoff-stamp(q["Provider fetched at"])).total_seconds()<=1800
          and "_alternate" not in q["Market ID"]]
    out={}
    for stat in ("PTS","REB","AST"):
        candidates=[]
        for line in sorted({q["Line"] for q in rows if cols(q)==(stat,)}):
            c=dict(card,Line=line,**{"Stat Key":[stat]})
            p=compare_no_vig(c,rows,norm,norm,cols,lambda c:{})
            if p and p.get("book")=="pinnacle":
                candidates.append((line,p["more"]))
        if len(candidates)!=1:
            raise ValueError("missing or ambiguous "+stat+" anchor")
        out[stat]=candidates[0]
    return out

def diagnostic(f, quotes, number, reason):
    card=f["card"]
    cutoff=stamp(f["created_at"])
    start=stamp(card["Start (UTC)"])
    def player(s):
        s=str(s or "")
        if "," in s:
            last,first=s.split(",",1)
            s=first+" "+last
        return norm(s)
    def teams(s):
        return tuple(sorted(norm(t) for t in str(s).split(" vs ")))
    pin=[q for q in quotes if q["Platform"]=="pinnacle"]
    same=[q for q in pin if player(q["Player"])==player(card["Player"])]
    game=[q for q in same if teams(q["Game"])==teams(card["Game"]) and start and stamp(q["Start (UTC)"]) and abs((stamp(q["Start (UTC)"])-start).total_seconds())<=900]
    pts=[q for q in game if cols(q)==("PTS",)]
    standard=[q for q in pts if "_alternate" not in q["Market ID"]]
    pre=[q for q in standard if cutoff and stamp(q["Provider fetched at"])<=cutoff and stamp(q["Odds checked (UTC)"])<=cutoff]
    fresh=[q for q in pre if 0<=(cutoff-stamp(q["Provider fetched at"])).total_seconds()<=1800]
    def keys(rows):
        return dict(Counter(repr(q.get("Stat Key")) for q in rows))
    def details(q):
        return {k:q.get(k) for k in ("Player","Game","Fixture ID","Stat Key","Market ID","Start (UTC)","Provider fetched at","Odds checked (UTC)","Line","Direction","Odds")}
    report=dict(number=number,reason=reason,forecast_player=card["Player"],forecast_game=card["Game"],forecast_event_id=f.get("event_id"),forecast_created=f["created_at"],forecast_start=card["Start (UTC)"],total_quotes=len(quotes),pinnacle=len(pin),player_match=len(same),raw_player_pairs=[[card["Player"],s] for s in sorted({q["Player"] for q in same})],game_match=len(game),raw_games=sorted({q["Game"] for q in same}),pts_match=len(pts),standard_pts=len(standard),pregame_cutoff=len(pre),fresh_30min=len(fresh),pinnacle_stat_keys=keys(pin),player_stat_keys=keys(same),game_stat_keys=keys(game),fresh_lines=sorted({q["Line"] for q in fresh}))
    if number<=5:
        def distance(q):
            return abs((stamp(q["Provider fetched at"])-cutoff).total_seconds()) if cutoff else float("inf")
        report["closest_same_player_quotes"]=[details(q) for q in sorted(same,key=distance)[:3]]
        if not same:
            from difflib import SequenceMatcher
            names=sorted({q["Player"] for q in pin},key=lambda s:(-SequenceMatcher(None,player(s),player(card["Player"])).ratio(),s))
            report["closest_name_strings_not_verified"] = names[:3]
    print("MC_V2_MATCH_DIAGNOSTIC "+json.dumps(report,ensure_ascii=False),flush=True)

def main():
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
    rows=[]; skipped=Counter(); last=""; total=0; diagnosed=0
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
                a=anchors(c,quotes,cutoff)
                h=r["games"]
                if isinstance(h,dict):
                    src=query("SELECT payload FROM sports_records WHERE namespace='source' AND key=?",(h["source_ref"],))
                    if not src:raise ValueError("missing history source")
                    h=json.loads(src[0][0])["data"]
                if isinstance(h,str):h=json.loads(h)
                v=simulate_synthetic_pinnacle_fantasy(h,cutoff,a,float(c["Line"]),side,int(hashlib.sha256(key.encode()).hexdigest()[:16],16))
                rows.append(dict(forecast_id=key,created_at=f["created_at"],event_id=f.get("event_id"),player=c["Player"],line=c["Line"],direction=side,y=int(g["outcome"]=="WIN"),Analytical=p0,MC_V1=p1,MC_V2_A=v["A"],MC_V2_B=v["B"],historical_mean=v["historical_mean"],synthetic_mean=v["synthetic_mean"],blended_mean=v["blended_mean"],variance_A=v["variance_A"],variance_B=v["variance_B"],anchors=json.dumps(a)))
            except (ValueError,TypeError,KeyError,IndexError,ZeroDivisionError) as e:
                skipped[str(e) if isinstance(e,ValueError) else type(e).__name__]+=1
                if diagnosed<10:
                    diagnosed+=1
                    diagnostic(f,quotes,diagnosed,str(e))
        last=batch[-1][0]
    models=["Analytical","MC_V1","MC_V2_A","MC_V2_B"]
    df=pd.DataFrame(rows,columns=["forecast_id","created_at","event_id","player","line","direction","y",*models,"historical_mean","synthetic_mean","blended_mean","variance_A","variance_B","anchors"])
    df.to_csv("mc_v2_matched.csv",index=False)
    metrics=[]; calibration=[]
    for model in models:
        if df.empty:continue
        p=df[model].to_numpy(); y=df.y.to_numpy(); q=np.clip(p,1e-6,1-1e-6)
        metrics.append(dict(model=model,n=len(y),brier=float(np.mean((p-y)**2)),log_loss=float(-np.mean(y*np.log(q)+(1-y)*np.log1p(-q))),hit_rate=float(y.mean()),mean_probability=float(p.mean()),directional_accuracy=float(np.mean((p>=.5)==y))))
        for i in range(10):
            mask=(p>=i/10)&((p<(i+1)/10) if i<9 else (p<=1))
            if mask.any():calibration.append(dict(model=model,bucket=i,n=int(mask.sum()),mean_probability=float(p[mask].mean()),hit_rate=float(y[mask].mean())))
    pd.DataFrame(metrics,columns=["model","n","brier","log_loss","hit_rate","mean_probability","directional_accuracy"]).to_csv("mc_v2_metrics.csv",index=False)
    pd.DataFrame(calibration,columns=["model","bucket","n","mean_probability","hit_rate"]).to_csv("mc_v2_calibration.csv",index=False)
    report=dict(candidate_count=total,matched=len(rows),skipped=dict(skipped),quote_rows=len(quotes),metrics=metrics,method="continuous Gaussian moment approximation; same frozen direction; no push mass in V2")
    with open("mc_v2_report.json","w") as out:json.dump(report,out,indent=2)
    print(json.dumps(report,indent=2))

if __name__=="__main__":main()
