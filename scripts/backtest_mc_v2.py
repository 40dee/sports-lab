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
from market_compare import compare_no_vig, fuzzy_name_match, normalize_player_name
from line_edges import stamp
import re
import unicodedata

def norm(s):
    return re.sub(r"[^a-z0-9]","",unicodedata.normalize("NFKD", str(s)).encode("ASCII", "ignore").decode("utf-8").lower())

STAT_KEY_MAP={"points":"PTS","rebounds":"REB","assists":"AST","steals":"STL","blocks":"BLK","turnovers":"TOV","three_point_fg":"3PM","fg3m":"3PM","3pt":"3PM"}
def cols(c):
    v=c.get("Stat Key")
    return tuple(STAT_KEY_MAP.get(str(s).lower(),str(s).upper()) for s in (v.split("+") if isinstance(v,str) else v or []))

def full_name(s):
    return normalize_player_name(s, strip_suffix=False)

def base_name(s):
    return normalize_player_name(s)

def teams(s):
    return tuple(sorted(norm(t) for t in str(s).split(" vs ")))

def game_match(card,q):
    start=stamp(card["Start (UTC)"]); other=stamp(q["Start (UTC)"])
    return bool(start and other and len(teams(card["Game"]))==2 and teams(card["Game"])==teams(q["Game"]) and abs((other-start).total_seconds())<=900)

def fresh_quote(q,cutoff,start):
    captured=stamp(q["Provider fetched at"]); observed=stamp(q["Odds checked (UTC)"])
    return bool(captured and observed and max(observed,captured)<=cutoff<start and 0<=(cutoff-captured).total_seconds()<=1800 and -5<=(captured-observed).total_seconds()<=1800 and "_alternate" not in q["Market ID"])

def identity_rows(card,rows,forecast_names):
    player = card["Player"]
    base = base_name(player)
    # Keep conflicting suffix spellings visible to the ambiguity check.
    same = [row for row in rows
            if base_name(row["Player"]) == base or fuzzy_name_match(player, row["Player"])]
    game = [row for row in same if game_match(card, row)]
    names = {full_name(row["Player"]) for row in game}
    own = full_name(player)
    if len(names) > 1 or len({full_name(name) for name in forecast_names.get(base, ())}) > 1:
        raise ValueError("ambiguous player identity")
    if game:
        quote_name = game[0]["Player"]
        if not fuzzy_name_match(player, quote_name):
            raise ValueError("conflicting player suffix")
        if names != {own} and any(
            full_name(other) != own and fuzzy_name_match(other, quote_name)
            for group in forecast_names.values() for other in group
        ):
            raise ValueError("ambiguous player identity")
    return same, game

def anchors(card, quotes, cutoff, funnel=None, forecast_names=None):
    funnel=funnel if funnel is not None else Counter()
    start=stamp(card["Start (UTC)"])
    pin=[q for q in quotes if q["Platform"]=="pinnacle"]
    same,game=identity_rows(card,pin,forecast_names or {})
    if not same:raise ValueError("missing player match")
    funnel["player_match"]+=1
    if not game:raise ValueError("missing game match")
    funnel["game_match"]+=1
    rows=[q for q in game if fresh_quote(q,cutoff,start)]
    if not rows:raise ValueError("missing timestamp eligible quotes")
    funnel["timestamp"]+=1
    out={}
    for stat in ("PTS","REB","AST"):
        candidates=[]
        for line in sorted({q["Line"] for q in rows if cols(q)==(stat,)}):
            c=dict(card,Line=line,**{"Stat Key":[stat]})
            p=compare_no_vig(c,rows,base_name,norm,cols,lambda c:{})
            if p and p.get("book")=="pinnacle":
                candidates.append((line,p["more"]))
        if len(candidates)!=1:
            raise ValueError("missing or ambiguous "+stat+" anchor")
        out[stat]=candidates[0]
        funnel[stat+"_anchor"]+=1
    return out

def history_count(h,cutoff):
    from scripts.monte_carlo_v2 import STATS
    h=pd.DataFrame(h)
    h["GAME_DATE"]=pd.to_datetime(h["GAME_DATE"],utc=True,errors="coerce")
    h=h[h.GAME_DATE<pd.Timestamp(cutoff).normalize()].sort_values("GAME_DATE",ascending=False).drop_duplicates("GAME_ID")
    h=h[["MIN",*STATS]].apply(pd.to_numeric,errors="coerce").dropna()
    return len(h[(h.MIN>0)&(h.MIN<=70)&(h[STATS]>=0).all(axis=1)])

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
    same=[q for q in pin if fuzzy_name_match(card["Player"], q["Player"])]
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

def independent_pick(p_inherited, side, y):
    # Continuous V2 scores have no push mass. Preselect B, not the better backtest winner.
    more=p_inherited if side=="MORE" else 1-p_inherited
    pick="MORE" if more>1-more else "LESS"
    return pick, more if pick=="MORE" else 1-more, int(y if pick==side else 1-y)

def main():
    import os, zipfile, io
    from pathlib import Path
    from scripts.history_refetch_probe import history_functions
    with zipfile.ZipFile(os.environ['PHASE_B_ZIP']) as z:
        cohort=pd.read_csv(io.BytesIO(z.read('phase_b_mini_forecasts.csv')),dtype={'forecast_id':str,'player_id':str})
    cohort=cohort[cohort.eligible.astype(str).str.lower()=='true'].set_index('forecast_id',verify_integrity=True)
    assert len(cohort)==83
    with zipfile.ZipFile(os.environ['PHASE_A_ZIP']) as z:
        phase_a={r['forecast_id']:r for r in json.loads(z.read('history_refetch_probe_46978799064.json'))['per_forecast']}
    env=history_functions()
    # Research-only, fresh ESPN responses; no SQLite or persistent cache.
    import requests
    responses={}
    def direct_fetch(url,params,*args,**kwargs):
        if not url.startswith("https://site.web.api.espn.com/apis/common/v3/sports/basketball/nba/athletes/") or not url.endswith("/gamelog"):
            raise RuntimeError("Unexpected provider request")
        key=(url,tuple(sorted(params.items())))
        if key not in responses:
            response=requests.get(url,params=params,timeout=25)
            response.raise_for_status()
            responses[key]=response.json()
        return responses[key]
    env["saved_fetch"]=direct_fetch
    print("MC_V2_HISTORY_SOURCE ESPN direct; process-local response cache; SQLite bypassed",flush=True)
    original_query=query
    def read_only(sql,args):
        assert sql.lstrip().upper().startswith('SELECT ')
        return original_query(sql,args)
    global_query_guard=read_only
    quotes=[]
    last=""
    while True:
        batch=read_only("SELECT key,payload FROM sports_records WHERE namespace='source' AND key LIKE 'the_odds_api_game_v2:%' AND key>? ORDER BY key LIMIT 20",(last,))
        if not batch:break
        for key,payload in batch:
            r=json.loads(payload); t=stamp(r.get("fetched_at")); e=r.get("event") or {}
            if t and all(e.get(k) for k in ("id","home_team","away_team","commence_time")):
                quotes.extend(capture_quotes(e,t.isoformat(),t,MARKETS))
        last=batch[-1][0]
    rows=[]; eligible=[]; funnel=Counter({k:0 for k in ("player_match","game_match","timestamp","PTS_anchor","REB_anchor","AST_anchor","history_15","history_30")}); skipped=Counter(); last=""; total=0; diagnosed=0
    identities={}
    for game, start, name in read_only("SELECT DISTINCT json_extract(payload,'$.card.Game'),json_extract(payload,'$.card.Start (UTC)'),json_extract(payload,'$.card.Player') FROM sports_records WHERE namespace='forecast'",()):
        identities.setdefault((teams(game),start),{}).setdefault(base_name(name),set()).add(name)
    while True:
        batch=read_only("""SELECT f.key,f.payload,g.payload,m.payload FROM sports_records f
        JOIN sports_records g ON g.namespace='grade' AND g.key=f.key
        JOIN sports_records m ON m.namespace='monte_carlo_results' AND m.key='player-game-mc-v1:'||f.key
        LEFT JOIN sports_records a ON a.namespace='audit_error' AND a.key=f.key
        WHERE f.namespace='forecast' AND f.key>? AND lower(json_extract(f.payload,'$.card.Stat')) LIKE '%fantasy%'
        AND json_extract(g.payload,'$.outcome') IN ('WIN','LOSS')
        AND COALESCE(json_extract(a.payload,'$.legacy_retired'),0)=0 ORDER BY f.key LIMIT 30""",(last,))
        if not batch:break
        for key,fp,gp,mp in batch:
            if key not in cohort.index:continue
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
                rec=phase_a[key]; row=cohort.loc[key]
                assert rec["status"]=="ok" and str(rec["player_id"])==str(row.player_id)
                if c["Player"].strip().casefold()!=rec["player_name"].strip().casefold() or pd.Timestamp(cutoff)!=pd.Timestamp(rec["forecast_creation_timestamp"]):
                    raise ValueError("cohort identity or cutoff changed")
                h=env["fetch_player_history"](rec["player_id"],rec["player_name"],season=rec["forecast_season"])
                if h.attrs.get("history_warnings"):raise ValueError("season warning on refetch")
                if not h.PLAYER_ID.astype(str).eq(str(rec["player_id"])).all():raise ValueError("history identity changed")
                h=h.drop_duplicates(["PLAYER_ID","GAME_ID"])
                h=h[pd.to_datetime(h.GAME_DATE,utc=True,errors="coerce")<pd.Timestamp(cutoff)]
                core=h[["PTS","REB","AST"]].apply(pd.to_numeric,errors="coerce")
                if int(np.isfinite(core).all(axis=1).sum())!=int(row.n_pre_cutoff):raise ValueError("history count changed")
                n=history_count(h,cutoff)
                if n<30:raise ValueError("requires 30 appearances")
                funnel["history_30"]+=1
                eligible.append((key,f,g,m,c,r,cutoff,side,p0,p1,a,h))
            except (ValueError,TypeError,KeyError,IndexError,ZeroDivisionError) as e:
                skipped[str(e) if isinstance(e,ValueError) else type(e).__name__]+=1
                if diagnosed<10:
                    diagnosed+=1
                    diagnostic(f,quotes,diagnosed,str(e))
        last=batch[-1][0]
    print("MC_V2_FUNNEL "+json.dumps(dict(candidate_count=total,**funnel),sort_keys=True),flush=True)
    if len(eligible)==83:
        for key,f,g,m,c,r,cutoff,side,p0,p1,a,h in eligible:
            try:
                v=simulate_synthetic_pinnacle_fantasy(None,cutoff,a,float(c["Line"]),side,int(hashlib.sha256(key.encode()).hexdigest()[:16],16),history_override=h)
                independent_side, independent_p, independent_y=independent_pick(v["B"],side,int(g["outcome"]=="WIN"))
                rows.append(dict(independent_direction=independent_side,independent_y=independent_y,MC_V2_Independent=independent_p,forecast_id=key,created_at=f["created_at"],event_id=f.get("event_id"),player=c["Player"],player_id=str(cohort.loc[key].player_id),line=c["Line"],direction=side,y=int(g["outcome"]=="WIN"),Analytical=p0,MC_V1=p1,MC_V2_A=v["A"],MC_V2_B=v["B"],historical_mean=v["historical_mean"],synthetic_mean=v["synthetic_mean"],blended_mean=v["blended_mean"],variance_A=v["variance_A"],variance_B=v["variance_B"],anchors=json.dumps(a)))
            except (ValueError,TypeError,KeyError,IndexError,ZeroDivisionError) as e:
                skipped["simulation: "+str(e)]+=1
    if len(rows)!=83 or {r['forecast_id'] for r in rows}!=set(cohort.index):
        print('COHORT_FAILURE',json.dumps(dict(matched=len(rows),skipped=dict(skipped))),flush=True)
        raise SystemExit('Exact 83-forecast cohort required')
    models=["Analytical","MC_V1","MC_V2_A","MC_V2_B","MC_V2_Independent"]
    df=pd.DataFrame(rows,columns=["forecast_id","created_at","event_id","player","player_id","line","direction","y","independent_direction","independent_y",*models,"historical_mean","synthetic_mean","blended_mean","variance_A","variance_B","anchors"])
    df.to_csv("mc_v2_matched.csv",index=False)
    metrics=[]; calibration=[]
    for model in models:
        if df.empty:continue
        p=df[model].to_numpy(); y=df.independent_y.to_numpy() if model=="MC_V2_Independent" else df.y.to_numpy(); q=np.clip(p,1e-6,1-1e-6)
        metrics.append(dict(model=model,n=len(y),brier=float(np.mean((p-y)**2)),log_loss=float(-np.mean(y*np.log(q)+(1-y)*np.log1p(-q))),hit_rate=float(y.mean()),mean_probability=float(p.mean()),directional_accuracy=float(np.mean((p>=.5)==y))))
        for i in range(10):
            mask=(p>=i/10)&((p<(i+1)/10) if i<9 else (p<=1))
            if mask.any():calibration.append(dict(model=model,bucket=i,n=int(mask.sum()),mean_probability=float(p[mask].mean()),hit_rate=float(y[mask].mean())))
    pd.DataFrame(metrics,columns=["model","n","brier","log_loss","hit_rate","mean_probability","directional_accuracy"]).to_csv("mc_v2_metrics.csv",index=False)
    pd.DataFrame(calibration,columns=["model","bucket","n","mean_probability","hit_rate"]).to_csv("mc_v2_calibration.csv",index=False)
    report=dict(candidate_count=total,funnel=dict(funnel),eligible_before_simulation=len(eligible),minimum_required=51,matched=len(rows),skipped=dict(skipped),quote_rows=len(quotes),metrics=metrics,method="continuous Gaussian moment approximation; four inherited directions plus independent V2-B direction; no push mass in V2")
    with open("mc_v2_report.json","w") as out:json.dump(report,out,indent=2)
    rng=np.random.default_rng(20261202)
    groups=[np.flatnonzero(df.player_id.to_numpy()==pid) for pid in sorted(df.player_id.unique())]
    draws=[np.concatenate([groups[i] for i in rng.integers(0,len(groups),len(groups))]) for _ in range(10000)]
    output={"sample_size":len(df),"unique_players":len(groups),"mode":"R","history_provenance":"retrospective ESPN refetch; exact cutoff and existing conservative UTC-date gate","bootstrap_method":"paired player-cluster percentile bootstrap, 10000 draws; negative delta favors V2","engines":{},"method":report["method"]}
    for model in models:
        p=df[model].to_numpy(); y=df.independent_y.to_numpy() if model=="MC_V2_Independent" else df.y.to_numpy()
        loss=(p-y)**2
        base=next(m for m in metrics if m["model"]==model)
        buckets={}
        for label,mask in [("<50%",p<.5),("50-65%",(p>=.5)&(p<.65)),("65%+",p>=.65)]:
            buckets[label]={"n":int(mask.sum()),"brier_score":float(loss[mask].mean()) if mask.any() else None}
        entry=dict(sample_size=len(y),brier_score=base["brier"],log_loss=base["log_loss"],hit_rate=base["hit_rate"],directional_accuracy=base["directional_accuracy"],brier_by_confidence=buckets,calibration_curve=[dict(bucket=i,n=next((x["n"] for x in calibration if x["model"]==model and x["bucket"]==i),0),mean_probability=next((x["mean_probability"] for x in calibration if x["model"]==model and x["bucket"]==i),None),hit_rate=next((x["hit_rate"] for x in calibration if x["model"]==model and x["bucket"]==i),None)) for i in range(10)])
        if model in ("MC_V2_A","MC_V2_B","MC_V2_Independent"):
            delta=loss-(df.Analytical.to_numpy()-df.y.to_numpy())**2
            ci=np.percentile([delta[idx].mean() for idx in draws],[2.5,97.5])
            entry["bootstrap_ci_brier_delta"]={"delta":float(delta.mean()),"lower":float(ci[0]),"upper":float(ci[1])}
        output["engines"][model]=entry
    out=Path("research_outputs");out.mkdir(exist_ok=True)
    (out/"five_engine_results.json").write_text(json.dumps(output,indent=2,allow_nan=False))
    print("FIVE_ENGINE_RESULTS",json.dumps(output,allow_nan=False),flush=True)
    print(json.dumps(report,indent=2))

if __name__=="__main__":
    import unittest
    from scripts import test_mc_v2_matching
    result=unittest.TextTestRunner(verbosity=2).run(unittest.defaultTestLoader.loadTestsFromModule(test_mc_v2_matching))
    if not result.wasSuccessful():raise SystemExit(1)
    assert independent_pick(.2,"MORE",0)==("LESS",.8,1)
    assert independent_pick(.8,"LESS",1)==("LESS",.8,1)
    assert independent_pick(.5,"MORE",1)==("LESS",.5,0)
    main()
