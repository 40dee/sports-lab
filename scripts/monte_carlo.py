"""Offline model-implied bankroll simulation; no sports provider calls."""
import json
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from probability_calibration import calibrated_probability
import math
import os
import random
import statistics
import urllib.request
from datetime import datetime, timezone

RUNS, PICKS, START, STAKE, SEED = 10000, 50, 1000, 10, 42

def simulate(probabilities, runs=RUNS, seed=SEED):
    if len(probabilities) < PICKS:
        raise ValueError("At least 50 eligible settled picks required")
    if any(not math.isfinite(p) or not 0 <= p <= 1 for p in probabilities):
        raise ValueError("Invalid probability")
    rng = random.Random(seed)
    finals, drawdowns = [], []
    ruined = 0
    for _ in range(runs):
        balance = peak = START
        drawdown = 0
        for p in rng.sample(probabilities, PICKS):
            balance += STAKE * 100 / 110 if rng.random() < p else -STAKE
            peak = max(peak, balance)
            drawdown = max(drawdown, peak - balance)
            if balance <= 0:
                ruined += 1
                break
        finals.append(balance)
        drawdowns.append(drawdown)
    return dict(median_final_bankroll=round(statistics.median(finals), 2),
                p05_final_bankroll=round(statistics.quantiles(finals,n=100,method="inclusive")[4],2),
                probability_of_ruin=ruined/runs,
                median_max_drawdown=round(statistics.median(drawdowns),2))

def query(sql, args=()):
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://","https://").rstrip("/")+"/v2/pipeline"
    stmt = {"sql":sql,"args":[{"type":"text","value":str(a)} for a in args]}
    body = {"requests":[{"type":"execute","stmt":stmt},{"type":"close"}]}
    req = urllib.request.Request(url,data=json.dumps(body).encode(),headers={
        "Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=60) as response:
        result=json.load(response)["results"][0]
    if result["type"]!="ok":
        raise RuntimeError("Turso statement failed")
    return [[v.get("value") for v in row] for row in result["response"]["result"]["rows"]]

def main():
    # Join on the immutable forecast key; paginate to limit response size.
    probabilities=[]
    baseline=[]
    legacy_fallback=0
    actual_wins=0
    skipped=0
    last=""
    while True:
        rows=query("""SELECT g.key,json_extract(g.payload,'$.outcome'),
          json_extract(f.payload,'$.result.estimated_hit_probability'),
          json_extract(f.payload,'$.result.direction'),
          json_extract(f.payload,'$.result.raw_p_more'),
          json_extract(f.payload,'$.result.raw_p_less'),
          json_extract(f.payload,'$.result.calibrated_probability'),
          json_extract(f.payload,'$.result.legacy_estimated_hit_probability')
          FROM sports_records g LEFT JOIN sports_records f
          ON f.namespace='forecast' AND f.key=g.key
          WHERE g.namespace='grade' AND g.key>?
          AND json_extract(g.payload,'$.outcome') IN ('WIN','LOSS')
          ORDER BY g.key LIMIT 1000""",(last,))
        if not rows: break
        for key,outcome,raw,direction,more,less,saved_cal,legacy in rows:
            try:
                p=float(raw)
                if direction not in ('MORE','LESS') or not math.isfinite(p) or not 0<=p<=1:
                    raise ValueError()
            except (TypeError,ValueError):
                skipped+=1
                continue
            original = more if direction == 'MORE' else less
            if original is None:
                original=p
                legacy_fallback+=1
            calibrated=calibrated_probability(original)
            if calibrated is None:
                skipped+=1
                continue
            if saved_cal is not None and not math.isclose(float(saved_cal),calibrated,abs_tol=1e-9):
                raise ValueError('Stored calibration mismatch')
            baseline.append(float(legacy) if legacy is not None else p)
            probabilities.append(calibrated)
            actual_wins+=outcome=='WIN'
        last=rows[-1][0]
    result=simulate(probabilities)
    result['before_calibration']=simulate(baseline)
    result['before_mean_probability']=statistics.mean(baseline)
    result['legacy_raw_fallback_count']=legacy_fallback
    result['calibration_version']='raw-times-0.90-cap-0.60-v1'
    result.update(runs=RUNS,picks_per_run=PICKS,starting_bankroll=START,stake=STAKE,
                  american_odds=-110,seed=SEED,eligible_picks=len(probabilities),
                  skipped_picks=skipped,actual_hit_rate=actual_wins/len(probabilities),
                  mean_model_probability=statistics.mean(probabilities),
                  generated_at=datetime.now(timezone.utc).isoformat(),
                  method="independent Bernoulli; uniform sample without replacement per run")
    query("""INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?)
          ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload,updated=excluded.updated""",
          ("monte_carlo_results","latest",json.dumps(result),result["generated_at"]))
    print(json.dumps(result,indent=2))

if __name__=="__main__":
    main()
