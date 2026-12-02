"""Read-only recovery eligibility audit; never reconstruct predictions."""
import json
import math
from collections import Counter
from datetime import datetime
import audit_export

def timestamp(value):
    try:
        t=datetime.fromisoformat(str(value).replace("Z","+00:00"))
        return t if t.tzinfo else None
    except (ValueError,TypeError):
        return None

def number(value):
    try:
        return not isinstance(value,bool) and math.isfinite(float(value))
    except (ValueError,TypeError):
        return False

def main():
    audit_export.SQL="""SELECT a.key,p.payload,s.payload
    FROM sports_records a
    JOIN sports_records p ON p.namespace='paper_forecast' AND p.key=a.key
    LEFT JOIN sports_records f ON f.namespace='forecast' AND f.key=a.key
    LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=a.key
    LEFT JOIN sports_records s ON s.namespace='paper_settlement' AND s.key=a.key
    WHERE a.namespace='audit_error' AND f.key IS NULL AND g.key IS NULL
    AND COALESCE(json_extract(a.payload,'$.resolved'),0)=0"""
    report=[]
    for key,raw,settlement in audit_export.read_rows():
        p=json.loads(raw)
        f=p.get("frozen") or p
        c=f.get("card") or {}
        r=f.get("result") or {}
        created=timestamp(f.get("created_at"))
        start=timestamp(c.get("Start (UTC)"))
        prob=r.get("estimated_hit_probability")
        checks={
            "original_id":f.get("id")==key,
            "original_timestamp":created is not None and bool(c) and bool(r),
            "event_id":bool(f.get("event_id")),
            "player_id":bool(r.get("player_id")),
            "market_and_line":bool(c.get("Stat")) and number(c.get("Line")),
            "direction":r.get("direction") in ("MORE","LESS","PASS"),
            "probability":number(prob) and 0<=float(prob)<=1,
            "projection":number(r.get("projection")),
            "pregame":bool(created and start and created<start),
            "settlement_clear":settlement is None,
        }
        report.append({"forecast_id":key,"checks":checks,"payload_keys":sorted(p),
                       "candidate_for_manual_review":all(checks.values())})
    failures=Counter(k for row in report for k,v in row["checks"].items() if not v)
    summary={"investigated":len(report),"all_structural_checks_pass":sum(r["candidate_for_manual_review"] for r in report),
             "safe_to_auto_migrate":0,"failed_checks":dict(failures)}
    with open("paper_recovery_validation.json","w") as out:
        json.dump({"summary":summary,"records":report},out,indent=2)
    print("RECOVERY_VALIDATION",json.dumps(summary,sort_keys=True))
if __name__=="__main__":
    main()
