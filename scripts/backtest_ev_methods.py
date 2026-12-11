"""Read-only matched-cohort EV research; no provider calls or production writes."""
from audit_ev_thresholds import *
from line_edges import stamp
from market_compare import sharp_weighted_market, matchup_key
from scipy.stats import poisson
from scipy.optimize import brentq
from team_normalization import normalize_team
from result_scopes import normalized
from statistics import mean
import random

def finite(x):
    try:
        x=float(x)
        return x if math.isfinite(x) else None
    except (ValueError,TypeError):return None

def conditional(mu,line):
    k=math.floor(line)
    push=float(poisson.pmf(k,mu)) if line==k else 0.
    win=float(poisson.sf(k,mu))
    loss=float(poisson.cdf(k-1 if line==k else k,mu))
    return win/(win+loss) if win+loss>0 else None,push

def shifted(p,source,target):
    if not 0<p<1 or min(source,target)<0:return None
    try:
        mu=brentq(lambda m:conditional(m,source)[0]-p,1e-8,500)
        return conditional(mu,target)
    except (ValueError,TypeError,ZeroDivisionError):return None

def pin(m):
    if not isinstance(m,dict) or m.get("match_method")!="teams-time-player-stat-period-line":return None
    return next((b for b in m.get("books") or [m] if isinstance(b,dict) and b.get("book")=="pinnacle" and valid_pair(b)),None)

def pregame(b,cutoff):
    o,c=stamp(b.get("observed_at")),stamp(b.get("captured_at"))
    return bool(o and c and max(o,c)<=cutoff and -5<=(c-o).total_seconds()<=1800)

def metrics(rows,method):
    vals=[(r[method],r["actual"],r["line"],r["offered"]) for r in rows if r["actual"]!=r["line"]]
    candidates=[]; hits=[]; errors=[]; bins=defaultdict(list)
    for p,a,l,offered in vals:
        y=int(a>l)
        errors.append((p-y)**2)
        bins[min(9,int(p*10))].append((p,y))
        side=max(offered,key=lambda s:p if s=="MORE" else 1-p)
        confidence=p if side=="MORE" else 1-p
        hit=int((side=="MORE")==bool(y))
        hits.append(hit)
        if confidence>=.54:candidates.append(hit)
    n=len(vals)
    return dict(sample_size=n,hit_rate=mean(hits) if n else None,brier=mean(errors) if n else None,
        calibration_error=sum(len(v)*abs(mean(x[0] for x in v)-mean(x[1] for x in v)) for v in bins.values())/n if n else None,
        candidates_54=len(candidates),candidate_hit_rate=mean(candidates) if candidates else None,
        pushes=sum(r["actual"]==r["line"] for r in rows),
        candidates_54_including_pushes=sum(max(r[method] if s=="MORE" else 1-r[method] for s in r["offered"])>=.54 for r in rows))

def report(label,rows,methods):
    print("COHORT",label,len(rows),flush=True)
    for m in methods:print("METRICS",json.dumps(dict(cohort=label,method=m,**metrics(rows,m))),flush=True)
    for stat in sorted({r["stat"] for r in rows}):
        for m in methods:print("BY_STAT",json.dumps(dict(cohort=label,stat=stat,method=m,**metrics([r for r in rows if r["stat"]==stat],m))),flush=True)
    # Paired event-cluster bootstrap for Brier differences.
    groups=defaultdict(list)
    for r in rows:
        if r["actual"]!=r["line"]:groups[r["event"]].append(r)
    rng=random.Random(42); keys=list(groups)
    if len(keys)<2:return
    for i,a in enumerate(methods):
        for b in methods[i+1:]:
            sums=[(sum((r[a]-int(r["actual"]>r["line"]))**2-(r[b]-int(r["actual"]>r["line"]))**2 for r in groups[k]),len(groups[k])) for k in keys]
            draws=[]
            for _ in range(1000):
                sample=rng.choices(sums,k=len(sums));draws.append(sum(x[0] for x in sample)/sum(x[1] for x in sample))
            draws.sort()
            print("PAIRED_BRIER_CI",json.dumps(dict(cohort=label,a=a,b=b,events=len(keys),difference=sum(x[0] for x in sums)/sum(x[1] for x in sums),ci95=[draws[25],draws[974]])),flush=True)

def main():
    e=load_helpers();counts=Counter();records=[];cursor=""
    while True:
        page=query("""SELECT f.key,json_object('id',json_extract(f.payload,'$.id'),'event_id',json_extract(f.payload,'$.event_id'),'created_at',json_extract(f.payload,'$.created_at'),'card',json_extract(f.payload,'$.card'),'result',json_object('market',json_extract(f.payload,'$.result.market'),'direction',json_extract(f.payload,'$.result.direction'),'selection_allowed',json_extract(f.payload,'$.result.selection_allowed'))),g.payload FROM sports_records f LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=f.key WHERE f.namespace='forecast' AND f.key>? ORDER BY f.key LIMIT 100""",(cursor,))
        if not page:break
        for key,f,g in page:
            cursor=key;records.append((key,json.loads(f),json.loads(g) if g else {}))
    # Freeze earliest eligible forecast per event/player/stat/period/line before grading.
    kept={}
    for key,f,g in sorted(records,key=lambda x:(stamp(x[1].get("created_at")) or datetime.max.replace(tzinfo=timezone.utc),x[0])):
        c=f.get("card") or {};r=f.get("result") or {}
        created,start=stamp(f.get("created_at")),stamp(c.get("Start (UTC)"))
        cols=tuple(sorted(e["market_columns"](c) or []));line=finite(c.get("Line"))
        if str(c.get("Platform","")).lower()!="prizepicks" or str(c.get("Line Type","")).lower() not in ("standard","regular") or not created or not start or created>=start or not f.get("event_id") or not cols or line is None or r.get("selection_allowed") is False:continue
        if not c.get("Player") or not e["pick_offered_sides"](c):continue
        sig=(f["event_id"],normalized(c["Player"]),cols,str(c.get("Period") or "fullgame").lower(),line,tuple(sorted((e["fantasy_weights"](c) or {}).items())))
        kept.setdefault(sig,(f,g,created,cols,line))
    # Read archived decoded quote evidence once per slate, not live APIs.
    class ReadStore:
        def query(self,sql,args,read=True):return query(sql,args)
    raw=query("SELECT payload FROM sports_records WHERE namespace='source' AND key LIKE ?",("the_odds_api_game_v2:%",))
    from sportsbook_capture import capture_quotes
    from odds_fallback import MARKETS
    games=defaultdict(list)
    for (payload,) in raw:
        record=json.loads(payload);t=stamp(record.get("fetched_at"));event=record.get("event") or {}
        if not t or not all(event.get(k) for k in ("id","home_team","away_team","commence_time")):continue
        for q in capture_quotes(event,t.isoformat(),t,MARKETS):
            games[matchup_key(q.get("Game"),normalize_team)].append(q)
    exact=[];triple=[];moved_only=[]
    for f,g,cutoff,cols,line in kept.values():
        c=f["card"];r=f["result"];counts["eligible_frozen"]+=1
        actual=finite(g.get("actual"))
        if g.get("status")!="FINAL" or g.get("outcome") not in ("WIN","LOSS","TIE") or actual is None:
            counts["unsettled_or_excluded"]+=1;continue
        offered=e["pick_offered_sides"](c)
        row=dict(event=f["event_id"],stat=c.get("Stat","Unknown"),line=line,actual=actual,offered=offered)
        m=r.get("market") or {};p=pin(m)
        if p and pregame(p,cutoff) and all(pregame(b,cutoff) and valid_pair(b) for b in m.get("books") or [m]):
            consensus=sharp_weighted_market(m)
            if valid_pair(consensus):
                row.update(A=float(p["more"]),B=float(consensus["more"]));exact.append(row)
        # Poisson is a research assumption for nonnegative integer count stats only.
        if e["fantasy_weights"](c) or not set(cols)<=set(("PTS","REB","AST","FG3M","STL","BLK","TOV")) or actual<0 or actual!=round(actual):
            counts["non_count_stat"]+=1;continue
        pool=games[matchup_key(c.get("Game"),normalize_team)]+(c.get("Sportsbook Quotes") or [])
        pool=[q for q in pool if str(q.get("Platform","")).lower()=="pinnacle" and pregame(dict(observed_at=q.get("Odds checked (UTC)"),captured_at=q.get("Provider fetched at")),cutoff)]
        options=[]
        for neighbor in sorted({v for q in pool if (v:=finite(q.get("Line"))) is not None and 0<abs(v-line)<=1}):
            market=e["engine_no_vig"](dict(c,Line=neighbor,**{"Sportsbook Quotes":[]}),pool+[c])
            b=pin(market)
            if b and pregame(b,cutoff):
                options.append((abs(neighbor-line),-stamp(b["captured_at"]).timestamp(),neighbor,b))
        if not options:counts["no_verified_neighbor"]+=1;continue
        _,_,neighbor,b=min(options,key=lambda x:x[:3])
        estimate=shifted(float(b["more"]),neighbor,line)
        if estimate is None:counts["poisson_fit_failed"]+=1;continue
        row.update(C=estimate[0],push_probability=estimate[1])
        if "A" in row:triple.append(row)
        else:moved_only.append(row)
    print("SCOPE",json.dumps(dict(counts=counts,raw_forecasts=len(records),archived_source_records=len(raw),note="Strict observed and captured timestamps at or before frozen creation; retained archives only; line-level dedup; Poisson assumption not validated; nonpush conditional scoring.")))
    report("exact_pair",exact,["A","B"])
    report("identical_three_way",triple,["A","B","C"])
    report("moved_without_verified_exact",moved_only,["C"])
    if not triple:print("LIMITATION No verified three-way cohort; no three-method winner can be declared.")
if __name__=="__main__":
    main()
