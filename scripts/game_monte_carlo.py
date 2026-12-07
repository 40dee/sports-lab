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
        print("No current-day saved board; no simulation written."); return
    cards={}
    for c in board.get("v4_rows",[]):
        start=stamp(c.get("Start (UTC)"))
        if str(c.get("Platform")).lower()=="prizepicks" and c.get("Decoded") and pd.notna(start) and start>current and start.tz_convert("America/Los_Angeles").date().isoformat()==day:
            cards[signature(c)]=c
    if not cards: print("No upcoming saved PrizePicks lines."); return
    forecasts={}; last=""
    while True:
        rows=query("""SELECT key,payload FROM sports_records WHERE namespace='forecast' AND updated >= ? AND key>? AND datetime(json_extract(payload, '$.card."Start (UTC)"')) > datetime('now') AND substr(json_extract(payload,'$.card."Start (UTC)"'),1,10) IN (?,?) ORDER BY key LIMIT 100""",((pd.Timestamp.now(tz='UTC')-pd.Timedelta(days=2)).isoformat(),last,day,(pd.Timestamp(day)+pd.Timedelta(days=1)).date().isoformat()))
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
        entries = [
            entry for entry in entries
            if get("monte_carlo_results", VERSION+":"+entry[1]) is None
        ]
        if not entries:
            continue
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
    # Freeze each forecast independently, never replace earlier research.
    saved=0
    for row in output:
        generated=datetime.now(timezone.utc).isoformat()
        if stamp(row["start"])<=stamp(generated):
            continue
        record=dict(row,version=VERSION,day=day,generated_at=generated,runs=RUNS,board_scan=str(scan))
        payload=json.dumps(record,allow_nan=False)
        if stamp(row["start"])<=pd.Timestamp.now(tz="UTC"):
            continue
        query("INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?) ON CONFLICT(namespace,key) DO NOTHING",("monte_carlo_results",VERSION+":"+row["forecast_id"],payload,generated))
        saved+=1
    print(json.dumps(dict(version=VERSION,day=day,runs=RUNS,board_lines=len(cards),eligible=len(output),pregame_write_attempts=saved,skipped=len(skipped))))


# Market-specific marginal research; not a joint box-score model.
def columns(card):
    v=card.get("Stat Key")
    if isinstance(v,str): v=v.split("+")
    if not isinstance(v,(list,tuple)) or not v or any(x not in STATS for x in v):
        return ()
    return tuple(v)

def fantasy(card):
    return FANTASY if "fantasy" in str(card.get("Stat","")).lower() else {}

def pinnacle_anchor(card,rows):
    from market_compare import compare_no_vig
    from line_edges import candidate_pairs
    import re
    def clean(v): return re.sub(r"[^a-z0-9]","",str(v).lower())
    if fantasy(card) or not columns(card): return None
    compare=lambda c,rs:compare_no_vig(c,rs,clean,clean,columns,fantasy)
    pairs=candidate_pairs(card,rows,compare)
    choices=[(line,b) for line,books in pairs for b in books if b["book"]=="pinnacle" and 0<float(b["more"])<1]
    return min(choices,key=lambda x:abs(x[0]-float(card["Line"]))) if choices else None

def market_distribution(history,cutoff,season,cols,pace,book_line,book_p,pp_line,seed,runs=RUNS):
    from scipy.stats import poisson, nbinom
    from scipy.optimize import brentq
    h=pd.DataFrame(history)
    h["GAME_DATE"]=pd.to_datetime(h["GAME_DATE"],utc=True,errors="coerce")
    h=h[(h.GAME_DATE<cutoff)&(h.SEASON==season)].sort_values("GAME_DATE",ascending=False).drop_duplicates("GAME_ID").head(15)
    h=h[["MIN",*cols]].apply(pd.to_numeric,errors="coerce").dropna()
    h=h[(h.MIN>0)&(h.MIN<=70)&(h[list(cols)]>=0).all(axis=1)]
    if len(h)<5 or not .9<=pace<=1.1: raise ValueError("Insufficient history or pace")
    w=.90**np.arange(len(h));w/=w.sum()
    m=np.minimum(48,h.MIN.to_numpy(float))
    y=h[list(cols)].sum(axis=1).to_numpy(float)
    if not np.all(y==np.floor(y)): raise ValueError("Noninteger counts")
    exposure=m/np.dot(w,m)
    hist_mean=float(np.dot(w,y))
    hist_var=float(np.dot(w,(y-hist_mean)**2))
    # Estimate residual dispersion after accounting for the minutes mixture.
    expected=hist_mean*exposure
    alpha=max(0.,float(np.dot(w,(y-expected)**2-expected))/max(1e-9,float(np.dot(w,expected**2))))
    alpha=min(alpha,2.)
    def tails(mu,line,historical):
        lam=np.maximum(1e-12,mu*exposure) if historical else np.array([max(1e-12,mu)])
        weights=w if historical else np.array([1.])
        dist=nbinom(1/alpha,1/(1+alpha*lam)) if historical and alpha>1e-8 else poisson(lam)
        more=float(np.dot(weights,dist.sf(np.floor(line))))
        less=float(np.dot(weights,dist.cdf(np.ceil(line)-1)))
        return more,less
    def fit(historical):
        def objective(mu):
            a,b=tails(mu,book_line,historical)
            return a/max(a+b,1e-15)-book_p
        return float(brentq(objective,1e-8,max(500.,book_line*30+100)))
    mu=fit(True); baseline_mu=fit(False)
    rng=np.random.default_rng(seed)
    mins=rng.choice(m,size=runs,p=w)
    lam=mu*mins/np.dot(w,m)
    values=rng.negative_binomial(1/alpha,1/(1+alpha*lam)) if alpha>1e-8 else rng.poisson(lam)
    p=probabilities(values,pp_line)
    a,b=tails(mu,pp_line,True); base_a,base_b=tails(baseline_mu,pp_line,False)
    anchor_a,anchor_b=tails(mu,book_line,True)
    model=a/(a+b); baseline=base_a/(base_a+base_b)
    # Exact tails avoid mistaking simulation noise for a variance difference.
    delta=model-baseline
    n=p["more"]+p["less"]
    se=(model*(1-model)/n)**.5 if n else 1.
    return dict(**p,implied_mean=mu,poisson_reference_mean=baseline_mu,anchor_fit=anchor_a/(anchor_a+anchor_b),
        historical_mean=hist_mean,historical_sd=hist_var**.5,dispersion=alpha,history_games=len(h),
        mean_minutes=float(mins.mean()),pace_factor=pace,pace_absorbed_by_market_anchor=True,
        exact_model_more=model,poisson_reference_more=baseline,variance_delta=delta,simulation_se=se,
        variance_edge_candidate=abs(delta)>=.08 and abs(delta)>1.96*se and pp_line!=book_line,
        variance_edge_side="MORE" if delta>0 else "LESS",positive_ev_verified=False)

class CachedQuoteStore:
    def query(self,sql,args,fetch): return query(sql,args)

def market_main():
    from line_edges import saved_quotes
    current=pd.Timestamp.now(tz="UTC")
    day=current.tz_convert("America/Los_Angeles").date().isoformat()
    board=get("board","board") or {}
    scan=stamp(board.get("v4_scan_at"))
    if pd.isna(scan) or scan.tz_convert("America/Los_Angeles").date().isoformat()!=day:
        raise SystemExit("No current-day saved board")
    rows,_=saved_quotes(CachedQuoteStore(),day)
    cards={}
    for c in board.get("v4_rows",[]):
        start=stamp(c.get("Start (UTC)"))
        if str(c.get("Platform")).lower()=="prizepicks" and c.get("Decoded") and pd.notna(start) and start>current and start.tz_convert("America/Los_Angeles").date().isoformat()==day:
            cards[signature(c)]=c
    forecasts={};last=""
    while True:
        batch=query("""SELECT key,payload FROM sports_records WHERE namespace='forecast' AND updated >= ? AND key>? AND datetime(json_extract(payload, '$.card."Start (UTC)"')) > datetime('now') AND substr(json_extract(payload,'$.card."Start (UTC)"'),1,10) IN (?,?) ORDER BY key LIMIT 100""",((pd.Timestamp.now(tz='UTC')-pd.Timedelta(days=2)).isoformat(),last,day,(pd.Timestamp(day)+pd.Timedelta(days=1)).date().isoformat()))
        if not batch:break
        for key,payload in batch:
            f=json.loads(payload)
            try:sig=signature(f["card"])
            except (KeyError,ValueError,TypeError):continue
            created=stamp(f.get("created_at"))
            if sig in cards and pd.notna(created) and created<min(current,stamp(f["card"]["Start (UTC)"])):
                if sig not in forecasts or created<stamp(forecasts[sig][1]["created_at"]):forecasts[sig]=(key,f)
        last=batch[-1][0]
    output=[];skipped=[];cache={}
    for sig,c in cards.items():
        try:
            if sig not in forecasts:raise ValueError("No exact frozen forecast")
            key,f=forecasts[sig];r=f["result"]
            anchor=pinnacle_anchor(c,rows)
            if not anchor:raise ValueError("No verified Pinnacle two-way anchor")
            line,book=anchor
            history=r["games"]
            if isinstance(history,dict):
                ref=history["source_ref"]
                if ref not in cache:cache[ref]=(get("source",ref) or {})["data"]
                history=cache[ref]
            if isinstance(history,str):history=json.loads(history)
            pace=float(r["components"][0]["Pace factor"])
            seed=int.from_bytes(hashlib.sha256(repr((day,sig)).encode()).digest()[:8],"big")
            p=market_distribution(history,stamp(f["created_at"]),f["season"],columns(c),pace,line,float(book["more"]),float(c["Line"]),seed)
            if stamp(c["Start (UTC)"])<=pd.Timestamp.now(tz="UTC"):raise ValueError("Game started")
            output.append(dict(forecast_id=key,player=sig[2],game=sig[0],start=sig[1],stat=c["Stat"],line=sig[-1],pinnacle_line=line,pinnacle_more=book["more"],pinnacle_quote=book,analytical_calibrated=display_probability(r),analytical_direction=r.get("direction"),**p))
        except (ValueError,KeyError,TypeError,IndexError) as e:
            skipped.append(dict(player=sig[2],stat=sig[4],line=sig[-1],reason=str(e)))
    if not output:raise SystemExit("No eligible Pinnacle-anchored markets; existing results preserved")
    generated=datetime.now(timezone.utc).isoformat()
    report=dict(version="pinnacle-anchored-marginal-v1",day=day,generated_at=generated,board_scan=str(scan),runs=RUNS,board_lines=len(cards),simulated_lines=len(output),skipped=skipped,results=output,edge_candidates=sum(x["variance_edge_candidate"] for x in output))
    query("""INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload,updated=excluded.updated""",("monte_carlo_results","market_game_sim:"+day,json.dumps(report,allow_nan=False),generated))
    print(json.dumps({k:v for k,v in report.items() if k not in ("results","skipped")},indent=2))
    print("Skipped:",len(skipped))

if __name__=="__main__":
    market_main() if "--market" in sys.argv else main()
