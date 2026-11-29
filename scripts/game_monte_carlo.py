"""Offline pregame player simulations. Only Turso reads and isolated result writes."""
import json
import hashlib
from datetime import datetime, timezone
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import numpy as np
import pandas as pd
from scripts.monte_carlo import query
from probability_calibration import display_probability, raw_probability

RUNS=10000
STATS=("PTS","REB","AST","FG3M","STL","BLK","TOV")
FANTASY={"PTS":10,"REB":12,"AST":15,"STL":30,"BLK":30,"TOV":-10}
VERSION="player-game-mc-v1"
def stamp(x):
    return pd.to_datetime(x,utc=True,errors="coerce")

def signature(c):
    return (str(c.get("Game")),str(stamp(c.get("Start (UTC)"))),str(c.get("Player")),str(c.get("Platform")).lower(),str(c.get("Stat")).lower(),str(c.get("Period")).lower(),float(c["Line"]))

def simulate(history, cutoff, season, pace, seed, runs=RUNS):
    if not np.isfinite(pace) or not .9<=pace<=1.1:
        raise ValueError("Invalid saved pace")
    h=pd.DataFrame(history)
    h["GAME_DATE"]=pd.to_datetime(h["GAME_DATE"],utc=True,errors="coerce")
    h=h[(h.GAME_DATE<cutoff)&(h.SEASON==season)].sort_values("GAME_DATE",ascending=False).drop_duplicates("GAME_ID").head(15)
    h=h[["MIN",*STATS]].apply(pd.to_numeric,errors="coerce").dropna()
    h=h[(h.MIN>0)&(h.MIN<=70)&(h[list(STATS)]>=0).all(axis=1)&(h.PTS>=3*h.FG3M)]
    if len(h)<3: raise ValueError("Insufficient complete pregame box scores")
    w=.90**np.arange(len(h)); w/=w.sum()
    rng=np.random.default_rng(seed)
    minutes=np.minimum(48,rng.choice(h.MIN.to_numpy(),size=runs,p=w))
    # Shared minutes and a sampled historical rate profile preserve some within-player dependence.
    profiles=h[list(STATS)].to_numpy()/h.MIN.to_numpy()[:,None]
    rates=profiles[rng.choice(len(h),size=runs,p=w)]
    means=rates*minutes[:,None]*pace
    box={s:rng.poisson(means[:,i]) for i,s in enumerate(STATS) if s!="PTS"}
    # Points include simulated threes, never fewer than three times made threes.
    box["PTS"]=3*box["FG3M"]+rng.poisson(np.maximum(0,means[:,0]-3*means[:,3]))
    return box,minutes,len(h)

def score(box,card):
    name=str(card.get("Stat","")).lower().strip()
    if "fantasy" in name:
        return sum(box[s]*w for s,w in FANTASY.items())/10
    mapping={"points":"PTS","rebounds":"REB","assists":"AST","3 point fg":"FG3M","3 point field goals":"FG3M","steals":"STL","blocks":"BLK","turnovers":"TOV"}
    name=name.replace("over under player ","").replace(" (incl. overtime)","")
    return sum(box[mapping[x.strip()]] for x in name.split("+"))

def probabilities(values,line):
    ties=int(np.isclose(values,line,rtol=0,atol=1e-9).sum())
    more=int((values>line+1e-9).sum()); less=len(values)-more-ties
    n=more+less
    return dict(more=more,less=less,push=ties,p_more=more/len(values),p_less=less/len(values),p_push=ties/len(values),conditional_more=more/n if n else None,conditional_less=less/n if n else None)

def get(ns,key):
    rows=query("SELECT payload FROM sports_records WHERE namespace=? AND key=?",(ns,key))
    return json.loads(rows[0][0]) if rows else None

def main():
    current=pd.Timestamp.now(tz="UTC")
    day=current.tz_convert("America/Los_Angeles").date().isoformat()
    board=get("board","board") or {}
    scan=stamp(board.get("v4_scan_at"))
    if pd.isna(scan) or scan.tz_convert("America/Los_Angeles").date().isoformat()!=day:
        raise SystemExit("No current-day saved board; no simulation written.")
    cards={}
    for c in board.get("v4_rows",[]):
        start=stamp(c.get("Start (UTC)"))
        if str(c.get("Platform")).lower()=="prizepicks" and c.get("Decoded") and pd.notna(start) and start>current and start.tz_convert("America/Los_Angeles").date().isoformat()==day:
            cards[signature(c)]=c
    if not cards: raise SystemExit("No upcoming saved PrizePicks lines.")
    forecasts={}; last=""
    while True:
        rows=query("""SELECT key,payload FROM sports_records WHERE namespace='forecast' AND key>? AND substr(json_extract(payload,'$.card."Start (UTC)"'),1,10) IN (?,?) ORDER BY key LIMIT 100""",(last,day,(pd.Timestamp(day)+pd.Timedelta(days=1)).date().isoformat()))
        if not rows: break
        for key,payload in rows:
            f=json.loads(payload); c=f.get("card") or {}
            try: sig=signature(c)
            except (ValueError,TypeError,KeyError): continue
            created=stamp(f.get("created_at"))
            if sig in cards and pd.notna(created) and created<min(current,stamp(c["Start (UTC)"])):
                if sig not in forecasts or created<stamp(forecasts[sig][1]["created_at"]): forecasts[sig]=(key,f)
        last=rows[-1][0]
    groups={}
    for sig,(key,f) in forecasts.items():
        groups.setdefault((str(f.get("event_id") or sig[:2]),sig[2]),[]).append((sig,key,f))
    output=[]; skipped=[]
    for sig in cards.keys()-forecasts.keys(): skipped.append(dict(player=sig[2],stat=sig[4],line=sig[-1],reason="No exact frozen forecast"))
    for group,entries in groups.items():
        entries.sort(key=lambda x:stamp(x[2]["created_at"]))
        _,_,f=entries[0]; r=f["result"]
        try:
            history=r["games"]
            if isinstance(history,dict): history=(get("source",history["source_ref"]) or {})["data"]
            if isinstance(history,str): history=json.loads(history)
            pace=float(r["components"][0]["Pace factor"])
            seed=int.from_bytes(hashlib.sha256(repr((day,group)).encode()).digest()[:8],"big")
            box,minutes,n=simulate(history,stamp(f["created_at"]),f["season"],pace,seed)
        except (ValueError,TypeError,KeyError,IndexError) as e:
            skipped.extend(dict(player=s[2],stat=s[4],line=s[-1],reason="Missing or invalid frozen simulation inputs") for s,_,_ in entries)
            continue
        for sig,key,frozen in entries:
            c=cards[sig]; result=frozen["result"]
            if stamp(c["Start (UTC)"])<=pd.Timestamp.now(tz="UTC"):
                skipped.append(dict(player=sig[2],stat=sig[4],line=sig[-1],reason="Game started during run")); continue
            try: p=probabilities(score(box,c),float(c["Line"]))
            except (KeyError,ValueError): 
                skipped.append(dict(player=sig[2],stat=sig[4],line=sig[-1],reason="Unsupported stat")); continue
            side=result.get("direction")
            sim=p.get("conditional_"+str(side).lower())
            analytical=display_probability(result)
            output.append(dict(forecast_id=key,player=sig[2],game=sig[0],start=sig[1],stat=c["Stat"],line=sig[-1],direction=side,simulated_probability=sim,analytical_raw=raw_probability(result),analytical_calibrated=analytical,delta=sim-analytical if sim is not None and analytical is not None else None,history_games=n,pace_factor=pace,mean_minutes=float(minutes.mean()),mean_box_score={s:float(v.mean()) for s,v in box.items()},**p))
    if not output: raise SystemExit("No eligible simulations; existing results preserved.")
    generated=datetime.now(timezone.utc).isoformat()
    report=dict(version=VERSION,day=day,generated_at=generated,board_scan=str(scan),runs=RUNS,board_lines=len(cards),simulated_lines=len(output),players=len({(x["game"],x["player"]) for x in output}),skipped=skipped,results=output,method="Recency-weighted empirical minutes and rate profiles; conditional Poisson counts; frozen pace; no cross-player joint simulation")
    payload=json.dumps(report,allow_nan=False)
    query("""INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload,updated=excluded.updated""",("monte_carlo_results","game_sim:"+day,payload,generated))
    print(json.dumps({k:v for k,v in report.items() if k not in ("results","skipped")},indent=2))
    print("Skipped lines:",len(skipped))

if __name__=="__main__": main()
