"""Read-only system audit. No application imports, writes, or paid providers."""
import csv
import json
import os
import urllib.request
from collections import Counter
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

OUT = Path("system_health_audit")
NOW = datetime.now(timezone.utc)
DAY = NOW.astimezone(ZoneInfo("America/Los_Angeles")).date()
FIRST = DAY - timedelta(days=6)

def stamp(value):
    try:
        t = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        return t if t.tzinfo else None
    except (ValueError, TypeError):
        return None

def query(namespace, last):
    sql = "SELECT key,payload FROM sports_records WHERE namespace=? AND key>? ORDER BY key LIMIT 100"
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    body = {"requests":[{"type":"execute","stmt":{"sql":sql,"args":[{"type":"text","value":v} for v in (namespace,last)]}},{"type":"close"}]}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers={"Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=60) as response:
        result=json.load(response)["results"][0]
    if result["type"]!="ok":
        raise RuntimeError("SELECT failed")
    return [[v.get("value") for v in row] for row in result["response"]["result"]["rows"]]

def records(ns):
    data={}; last=""
    while True:
        rows=query(ns,last)
        if not rows: return data
        for key,payload in rows: data[key]=json.loads(payload)
        last=rows[-1][0]

def csvout(name,rows,fields):
    with (OUT/name).open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=fields,extrasaction="ignore")
        w.writeheader();w.writerows(rows)

def in_window(t):
    return t is not None and FIRST <= t.astimezone(ZoneInfo("America/Los_Angeles")).date() <= DAY

def event_status(event):
    if not event or not str(event).isdigit(): return "missing_event_id"
    try:
        url="https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event="+str(event)
        with urllib.request.urlopen(url,timeout=15) as response: body=json.load(response)
        header=body.get("header",{})
        if str(header.get("id"))!=str(event): return "identity_unverified"
        statuses=[c.get("status",{}).get("type",{}) for c in header.get("competitions",[])]
        if any(s.get("completed") for s in statuses): return "completed"
        return str(statuses[0].get("name","unknown")) if statuses else "unknown"
    except Exception: return "espn_unavailable"

def main():
    OUT.mkdir(exist_ok=True)
    names=["forecast","grade","audit_error","grade_run","combo","combo_grade","shadow_hybrid","shadow_hybrid_skips","shadow_candidates","shadow_mc_v2_forecasts","shadow_mc_v2_grades","daily_board_capture","automation","monte_carlo_results"]
    db={n:records(n) for n in names}
    f,g,e=db["forecast"],db["grade"],db["audit_error"]
    events={}; rows=[]; histories=Counter()
    for key,v in f.items():
        c=v.get("card") or {}; r=v.get("result") or {}; start=stamp(c.get("Start (UTC)"))
        if not in_window(start or stamp(v.get("created_at"))): continue
        grade=g.get(key) or {}; error=e.get(key) or {}; event=str(v.get("event_id") or "")
        outcome=grade.get("outcome"); direction=r.get("direction")
        if outcome: state="settled" if outcome in ("WIN","LOSS","TIE","DNP") else "excluded_or_other_grade"
        elif direction=="PASS": state="pass_ungraded"
        elif not start: state="invalid_start"
        elif start>NOW: state="future"
        else:
            if event not in events: events[event]=event_status(event)
            state="stuck_completed" if events[event]=="completed" else "pending_status_unverified_or_not_final"
        if str(c.get("Platform","")).lower()=="prizepicks" and str(c.get("Stat","")).lower() in ("assists","ast"):
            h=r.get("games"); histories[type(h).__name__]+=1
        rows.append(dict(forecast_id=key,player=c.get("Player"),market=c.get("Stat"),platform=c.get("Platform"),start=c.get("Start (UTC)"),event_id=event,direction=direction,state=state,outcome=outcome,event_status=events.get(event),error_category=error.get("category"),error_reason=error.get("reason"),attempts=error.get("attempts"),permanent=error.get("deferred_permanently"),error_resolved=error.get("resolved")))
    fields=["forecast_id","player","market","platform","start","event_id","direction","state","outcome","event_status","error_category","error_reason","attempts","permanent","error_resolved"]
    csvout("forecasts.csv",rows,fields)
    csvout("stuck_records.csv",[r for r in rows if r["state"]=="stuck_completed"],fields)
    combos=[]
    for key,c in db["combo"].items():
        legs=[l.get("forecast_id") for l in c.get("legs",[])]
        outcomes=[(g.get(k) or {}).get("outcome","PENDING") for k in legs]
        expected="INVALID_EMPTY" if not legs else "PENDING" if any(x not in ("WIN","LOSS","TIE","DNP") for x in outcomes) else "VOID_REVIEW" if any(x in ("TIE","DNP") for x in outcomes) else "MISSED" if "LOSS" in outcomes else "ALL_HIT"
        actual=(db["combo_grade"].get(key) or {}).get("state","MISSING")
        combos.append(dict(combo_id=key,day=c.get("day"),size=len(legs),expected=expected,actual=actual,match=expected==actual,orphan_legs=sum(k not in f for k in legs),leg_outcomes=json.dumps(outcomes)))
    csvout("combos.csv",combos,["combo_id","day","size","expected","actual","match","orphan_legs","leg_outcomes"])
    skips=[dict(key=k,**{x:v.get(x) for x in ("version","stage","reason","status","first_seen","last_seen","reasons")}) for k,v in db["shadow_hybrid_skips"].items()]
    csvout("ghost_skips.csv",skips,["key","version","stage","reason","status","first_seen","last_seen","reasons"])
    shadow=[]
    for key,v in db["shadow_mc_v2_forecasts"].items():
        fid=v.get("forecast_id"); t=stamp(v.get("calculated_at")); start=stamp(v.get("start"))
        shadow.append(dict(key=key,forecast_id=fid,engine=v.get("engine_id"),day=v.get("day"),forecast_exists=fid in f,outcome=(g.get(fid) or {}).get("outcome","PENDING"),pregame=bool(t and start and t<start),counterpart_exists=("V2-B:" if v.get("engine_id")=="V2-A" else "V2-A:")+str(fid) in db["shadow_mc_v2_forecasts"]))
    csvout("mc_v2.csv",shadow,["key","forecast_id","engine","day","forecast_exists","outcome","pregame","counterpart_exists"])
    ledger=[dict(day=k,state=v.get("state"),started_at=v.get("started_at"),closed_at=v.get("closed_at"),trigger=v.get("trigger","not_recorded"),daily_mode=(db["automation"].get(k) or {}).get("daily_mode")) for k,v in db["daily_board_capture"].items() if FIRST.isoformat()<=k<=DAY.isoformat()]
    csvout("capture_ledger.csv",ledger,["day","state","started_at","closed_at","trigger","daily_mode"])
    report=dict(as_of=NOW.isoformat(),first_day=FIRST.isoformat(),last_day=DAY.isoformat(),namespace_counts={k:len(v) for k,v in db.items()},forecast_states=dict(Counter(r["state"] for r in rows)),outcomes=dict(Counter(r["outcome"] or "NONE" for r in rows)),stuck_error_categories=dict(Counter(r["error_category"] or "unclassified" for r in rows if r["state"]=="stuck_completed")),stuck_error_reasons=dict(Counter(r["error_reason"] or "none" for r in rows if r["state"]=="stuck_completed")),orphan_grades=sum(k not in f for k in g),orphan_audit_errors=sum(k not in f for k in e),combo_states=dict(Counter(r["actual"] for r in combos)),combo_mismatches=sum(not r["match"] for r in combos),ghost_exclusions=dict(Counter(str(r["version"])+":"+str(r["stage"])+":"+str(r["status"])+":"+str(r["reason"]) for r in skips)),ast_history_types=dict(histories),mc_v2_outcomes=dict(Counter(str(r["engine"])+":"+str(r["outcome"]) for r in shadow)),mc_v2_orphans=sum(not r["forecast_exists"] for r in shadow),mc_v2_unpaired=sum(not r["counterpart_exists"] for r in shadow),mc_v2_nonpregame=sum(not r["pregame"] for r in shadow),event_status_counts=dict(Counter(events.values())),capture_ledger=ledger,limitations=["Raw forecast records, not dashboard deduplicated cohorts.","Sequential SELECTs are not a transactional snapshot.","Free ESPN event summaries used only to verify completion; no player DNP inferred from absence.","Ledger trigger not recorded unless explicitly present; GitHub history required for manual/automatic attribution.","Ghost history types are raw AST records, not proof of candidate-level rejection.","MC V2 grades are joined from grade; separate namespace may be empty."])
    (OUT/"summary.json").write_text(json.dumps(report,indent=2))
    print(json.dumps(report,indent=2))

if __name__=="__main__":
    main()
