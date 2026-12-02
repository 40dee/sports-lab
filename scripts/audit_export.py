"""Export unresolved audit records without importing app or writing to Turso."""
import argparse
import csv
import json
import os
from urllib.parse import urlparse
import requests

SQL = """SELECT a.key,a.payload,f.payload,g.payload
FROM sports_records a
LEFT JOIN sports_records f ON f.namespace='forecast' AND f.key=a.key
LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=a.key
WHERE a.namespace='audit_error' AND COALESCE(json_extract(a.payload,'$.resolved'),0)=0
AND g.key IS NULL ORDER BY a.key"""

def read_rows():
    url = os.environ.get("TURSO_DATABASE_URL") or os.environ.get("TURSO_URL") or os.environ.get("DATABASE_URL","")
    token = os.environ.get("TURSO_AUTH_TOKEN") or os.environ.get("TURSO_TOKEN")
    parsed = urlparse(url.replace("libsql://","https://",1))
    if parsed.scheme != "https" or not parsed.hostname or not parsed.hostname.endswith(".turso.io") or parsed.username or parsed.password or parsed.query or not token:
        raise SystemExit("Set Turso URL and auth token environment variables.")
    response = requests.post("https://"+parsed.netloc+"/v2/pipeline",
        headers={"Authorization":"Bearer "+token},
        json={"requests":[{"type":"execute","stmt":{"sql":SQL,"want_rows":True}},{"type":"close"}]},
        timeout=60, allow_redirects=False)
    if response.status_code != 200:
        raise SystemExit("Turso request failed: HTTP "+str(response.status_code))
    item = response.json()["results"][0]
    if item.get("type") != "ok":
        raise SystemExit("Turso rejected SELECT.")
    return [[cell.get("value") for cell in row] for row in item["response"]["result"]["rows"]]

def export(path):
    fields = ["forecast_id","direction","player_id","event_id","player","team","market",
              "category","reason","first_seen","last_attempt","attempts","retry_after",
              "deferred_permanently","forecast_found","game_start","forecast_created",
              "historical_roster_evidence","final_boxscore_evidence","recoverability"]
    rows = read_rows()
    with open(path,"w",newline="",encoding="utf-8") as out:
        writer = csv.DictWriter(out,fieldnames=fields)
        writer.writeheader()
        for key,a,f,g in rows:
            a=json.loads(a); f=json.loads(f) if f else {}
            result=f.get("result") or {}; card=f.get("card") or {}; snap=f.get("snapshot") or {}
            writer.writerow(dict(forecast_id=key,direction=result.get("direction"),
                player_id=result.get("player_id"),event_id=f.get("event_id") or a.get("event_id"),
                player=card.get("Player") or a.get("player"),team=result.get("team") or card.get("Team"),
                market=card.get("Stat") or a.get("market"),category=a.get("category") or a.get("type"),
                reason=a.get("reason"),first_seen=a.get("first_seen"),last_attempt=a.get("last_attempt"),
                attempts=a.get("attempts"),retry_after=a.get("retry_after"),
                deferred_permanently=a.get("deferred_permanently"),forecast_found=bool(f),
                game_start=card.get("Start (UTC)"),forecast_created=f.get("created_at"),
                historical_roster_evidence=json.dumps({"roster":snap.get("roster"),"roster_fetched_at":snap.get("roster_fetched_at"),"verified_game_roster":snap.get("verified_game_roster")}),
                final_boxscore_evidence="not queried",recoverability="requires review"))
    print("Exported",len(rows),"unresolved records to",path)

if __name__ == "__main__":
    parser=argparse.ArgumentParser()
    parser.add_argument("--output",default="grading_recovery_audit.csv")
    export(parser.parse_args().output)
