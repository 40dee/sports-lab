"""Targeted SELECT-only investigation; never settle or modify forecasts."""
import csv,json,os,urllib.request
from pathlib import Path
from datetime import datetime,timezone
IDS = """0e7a672346654db8d161a21dbc617b4e6d4d25fa99eb718b103da0b2f6718610
1b700410fa32d2680822cd959d40569e210fc3b2e75a49c775c142f91ef90d5c
5e0e6dce264ddf9be314a286217aa5ae51eb4cdbd77b111e68ca1dbb717c63b1
9a426acef2de62268d1f6b52b0c73a33031f9783c5107e6954d9582d67374027
dfe2988d433eb3fd3332ea9ca5a71338d61277101326ca05b99dd353f9ea1911
fd1e01ce5d61023fb52e48b970193c14a6d61a27013e03852634f75dfb713234
1e3f86ef9f09d77a54c36256d24a3682ac8c87e8a415d0bcbe04cf09d9ddc145
2ba47ada9b58c4d0eb572b6a9c7073b277134809dc6e92b41dad9d7539156921
7673bec760d66759aa3c6c26293b0d6f86a1dfd6617d0437c464838a999944aa
7a992033612eb2d00e93e6442b958c06fb27b681626f0fdf2ac306ba3906428a
8bdfa54eba9c1032acb0ddb787b344e3b499c8a38d477db19f8d5871aa2c726c
926b71638d1df9f17a7064879c51a48b5117738984eef200b50ee0e1d8987567
ae53073b95feea766ca2c5ac75013aa138045ef5b37855068bb6e720f8aa248a
6adfc700c525e27ce017883a9f2439c1e24968039ab4a372de57677d41be2c9b
a12fbbb5dc4aecaa8959641e0a8285fe1fcead7d7e98ac54ac1f4f9e68fadc67
bced1147be1cc0988d7c4a2345a524446a095eb7fbb12f1ef9a2faf6f277c811
c30a123a0b8c9e1dc0539a4484ca9dbff6b1e298fbfbc87bb14a0fa311da6c6b
d7ce1e5574ef1722b9900205a41cec8d055146f38134ce6a03bc6c72366a409b""".split()

def get(ns,key):
    sql="SELECT payload FROM sports_records WHERE namespace=? AND key=?"
    url=os.environ["TURSO_DATABASE_URL"].replace("libsql://","https://").rstrip("/")+"/v2/pipeline"
    body={"requests":[{"type":"execute","stmt":{"sql":sql,"args":[{"type":"text","value":v} for v in (ns,key)]}},{"type":"close"}]}
    req=urllib.request.Request(url,data=json.dumps(body).encode(),headers={"Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})
    with urllib.request.urlopen(req,timeout=60) as response: result=json.load(response)["results"][0]
    if result["type"]!="ok": raise RuntimeError("SELECT failed")
    rows=result["response"]["result"]["rows"]
    return json.loads(rows[0][0]["value"]) if rows else {}

def main():
    rows=[]; summaries={}
    for fid in IDS:
        f=get("forecast",fid); c=f.get("card") or {}; r=f.get("result") or {}
        event=str(f.get("event_id") or ""); pid=str(r.get("player_id") or "")
        grade=get("grade",fid); error=get("audit_error",fid); check=get("grade_run","pending:"+fid)
        incident=get("player_grade_error",event+":"+pid) if event and pid else {}
        if event.isdigit() and event not in summaries:
            try:
                with urllib.request.urlopen("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?event="+event,timeout=20) as response: summaries[event]=json.load(response)
            except Exception: summaries[event]={}
        s=summaries.get(event,{})
        final=str(s.get("header",{}).get("id"))==event and any(x.get("status",{}).get("type",{}).get("completed") for x in s.get("header",{}).get("competitions",[]))
        matches=[{"labels":sec.get("labels"),"stats":a.get("stats"),"didNotPlay":a.get("didNotPlay")} for g in s.get("boxscore",{}).get("players",[]) for sec in g.get("statistics",[]) for a in sec.get("athletes",[]) if pid and str(a.get("athlete",{}).get("id"))==pid]
        if not f: status="forecast_missing"
        elif grade: status="graded:"+str(grade.get("outcome"))
        elif error.get("legacy_retired"): status="legacy_retired"
        elif error.get("deferred_permanently"): status="permanently_deferred"
        elif incident.get("state")=="identity_review": status="identity_review"
        elif not final: status="event_final_unverified"
        elif not matches: status="final_exact_player_absent_unverified"
        elif all(m.get("didNotPlay") is True for m in matches): status="explicit_DNP_evidence_unsettled"
        else: status="final_player_row_available_unsettled"
        row=dict(forecast_id=fid,player_name=c.get("Player"),stat_type=c.get("Stat"),line=c.get("Line"),game_id=event,current_status=status,player_id=pid,final=final,grade=grade.get("outcome"),error_reason=error.get("reason"),retry_after=error.get("retry_after"),incident_reason=incident.get("reason"),last_check=check.get("reason"),boxscore_evidence=json.dumps(matches),as_of=datetime.now(timezone.utc).isoformat())
        rows.append(row); print(json.dumps(row),flush=True)
    out=Path("research_outputs");out.mkdir(exist_ok=True)
    with (out/"overdue_18.csv").open("w",newline="") as f:
        w=csv.DictWriter(f,fieldnames=list(rows[0]));w.writeheader();w.writerows(rows)
if __name__=="__main__": main()
