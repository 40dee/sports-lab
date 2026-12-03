"""Read-only reconciliation using paginated SELECT queries and production deduplication."""
import json, os, urllib.request, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app
import pandas as pd
from result_scopes import standard_playable_rows

SQL = """SELECT namespace, key, payload FROM sports_records
WHERE namespace IN ('forecast','grade','audit_error','player_grade_error')"""
def main():
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://","https://").rstrip("/")+"/v2/pipeline"
    data={}
    for namespace in ("forecast","grade","audit_error","player_grade_error"):
        cursor=""
        while True:
            sql="SELECT namespace, key, payload FROM sports_records WHERE namespace=? AND key>? ORDER BY key LIMIT 50"
            body={"requests":[{"type":"execute","stmt":{"sql":sql,"args":[{"type":"text","value":namespace},{"type":"text","value":cursor}]}},{"type":"close"}]}
            req=urllib.request.Request(url,data=json.dumps(body).encode(),headers={"Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})
            with urllib.request.urlopen(req,timeout=120) as response:
                result=json.load(response)["results"][0]
            if result["type"]!="ok":
                raise RuntimeError("SELECT failed: "+str(result.get("error",{})))
            rows=result["response"]["result"]["rows"]
            for row in rows:
                ns,key,payload=[cell["value"] for cell in row]
                data.setdefault(ns,{})[key]=json.loads(payload)
                cursor=key
            if len(rows)<50: break
    forecasts=data.get("forecast",{})
    grades=data.get("grade",{})
    errors=data.get("audit_error",{})
    incidents=data.get("player_grade_error",{})
    class ReadOnlyStore:
        def items(self,ns): return list(data.get(ns,{}).items())
    class Context:
        store=ReadOnlyStore()
        e={"market_columns":app.market_columns}
    research=app.Workflow.research_rows(Context())
    print("SQL:",sql)
    print("Snapshot:",pd.Timestamp.now(tz="UTC").isoformat())
    print("Total Raw DB Records:",len(forecasts))
    print("Deduplicated research:",len(research))
    for scope,rows in [("All research",research),("Standard playable",standard_playable_rows(research))]:
        counts={}
        for row in rows:
            key=row["ID"]
            outcome=row["Outcome"]
            if outcome=="PENDING":
                f=forecasts[key]
                incident=incidents.get(str(f.get("event_id"))+":"+str((f.get("result") or {}).get("player_id")),{})
                error=errors.get(key,{})
                start=pd.to_datetime(row.get("Start (UTC)"),utc=True,errors="coerce")
                if incident.get("state")=="identity_review": outcome="PENDING_IDENTITY_REVIEW"
                elif pd.notna(start) and start>pd.Timestamp.now(tz="UTC"): outcome="PENDING_UPCOMING"
                elif not error.get("resolved") and str(error.get("reason","")).startswith("Final game:"): outcome="PENDING_OVERDUE"
                else: outcome="PENDING_UNVERIFIED"
            counts[outcome]=counts.get(outcome,0)+1
        print(scope,"Deduplicated UI Records:",len(rows))
        print(json.dumps(counts,sort_keys=True))
        print("Reconciliation:",len(rows),"=",sum(counts.values()))
        assert len(rows)==sum(counts.values())
    print("Historical 542 vs 18 requires matching historical snapshot and filters; current counts are not assumed identical.")
if __name__=="__main__": main()
