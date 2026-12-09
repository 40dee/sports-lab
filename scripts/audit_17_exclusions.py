"""Read-only audit of saved insufficient-evidence grades; no app imports."""
import json
import os
import urllib.request
import urllib.parse
import unicodedata
import re
from collections import Counter

def get_json(url, body=None, headers=None):
    req = urllib.request.Request(url, data=body, headers=headers or {})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)

def query(sql, args):
    assert sql.lstrip().upper().startswith("SELECT ")
    url = os.environ["TURSO_DATABASE_URL"].replace("libsql://", "https://").rstrip("/") + "/v2/pipeline"
    body = {"requests": [{"type":"execute","stmt":{"sql":sql,"args":[{"type":"text","value":str(a)} for a in args]}},{"type":"close"}]}
    result = get_json(url, json.dumps(body).encode(), {"Authorization":"Bearer "+os.environ["TURSO_AUTH_TOKEN"],"Content-Type":"application/json"})["results"][0]
    if result["type"] != "ok":
        raise RuntimeError("Read-only SELECT failed")
    return [[v.get("value") for v in row] for row in result["response"]["result"]["rows"]]

def norm(name):
    s = unicodedata.normalize("NFKD", str(name or "")).encode("ascii","ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", re.sub(r"\b(jr|sr|ii|iii|iv|v)\.?$", "", s).strip())

def inspect(summary, event, player_id, name):
    header = summary.get("header") or {}
    competitions = header.get("competitions") or []
    if str(header.get("id") or "") != event and not any(str(c.get("id")) == event for c in competitions):
        return "Justified Exclusion", "ESPN event identity not verified", []
    if not any(c.get("status",{}).get("type",{}).get("completed") for c in competitions):
        return "Justified Exclusion", "ESPN event not confirmed final", []
    matches = []
    for group in (summary.get("boxscore") or {}).get("players", []):
        for section in group.get("statistics", []):
            for row in section.get("athletes", []):
                athlete = row.get("athlete") or {}
                aid = str(athlete.get("id") or "")
                exact = bool(player_id and aid == player_id)
                name_match = bool(norm(name) and norm(name) == norm(athlete.get("displayName") or athlete.get("fullName")))
                if not (exact or name_match):
                    continue
                values = row.get("stats") or []
                labels = section.get("labels") or []
                stats = dict(zip(labels, values)) if len(labels) == len(values) else {}
                matches.append({"id":aid,"name":athlete.get("displayName"),"exact_id":exact,"name_match":name_match,"team":group.get("team",{}).get("id"),"didNotPlay":row.get("didNotPlay"),"reason":row.get("reason"),"stats":stats})
    exact = [m for m in matches if m["exact_id"]]
    named = [m for m in matches if m["name_match"]]
    # A name-only match is evidence for investigation, not a verified identity.
    selected = exact or (named if len({m["id"] for m in named}) == 1 else [])
    for m in selected:
        minutes = str(m["stats"].get("MIN","")).strip()
        try:
            played = sum(float(v) for v in minutes.split(":")) > 0
        except ValueError:
            played = False
        if played and m["didNotPlay"] is not True:
            if m["exact_id"] and not m["name_match"]:
                return "Justified Exclusion", "Frozen ID played but name differs; identity review required", matches
            if m["exact_id"]:
                return "Grading Bug", "Frozen ID and name match; positive minutes", matches
            return "Grading Bug", "Potential ID mismatch: unique normalized name played; identity requires confirmation", matches
    if exact and all(m["didNotPlay"] is True for m in exact) and any(m["name_match"] for m in exact):
        return "Valid DNP", "ESPN explicitly marks frozen player DNP", matches
    return "Justified Exclusion", "No verified participation or explicit DNP; inspect identity and box score completeness", matches

def main():
    cursor = ""
    records = []
    while True:
        page = query("""SELECT g.key,g.payload,f.payload FROM sports_records g
          LEFT JOIN sports_records f ON f.namespace='forecast' AND f.key=g.key
          WHERE g.namespace='grade' AND g.key>?
          AND UPPER(json_extract(g.payload,'$.outcome'))='EXCLUDED_INSUFFICIENT_EVIDENCE'
          ORDER BY g.key LIMIT 50""", (cursor,))
        if not page:
            break
        for key, grade, forecast in page:
            records.append((key,json.loads(grade),json.loads(forecast) if forecast else {}))
            cursor = key
    print("RAW_EXCLUSION_COUNT",len(records),flush=True)
    print("SCOPE: all saved insufficient-evidence grades; no arbitrary LIMIT 17. Dashboard dedup/date filters may differ.",flush=True)
    cache = {}
    counts = Counter()
    for key, grade, f in records:
        card = f.get("card") or {}
        event = str(grade.get("event_id") or f.get("event_id") or "")
        pid = str((f.get("result") or {}).get("player_id") or "")
        name = card.get("Player")
        if event not in cache:
            try:
                cache[event] = get_json("https://site.api.espn.com/apis/site/v2/sports/basketball/nba/summary?"+urllib.parse.urlencode({"event":event})) if event.isdigit() else None
            except Exception as e:
                cache[event] = {"audit_fetch_error":type(e).__name__}
        summary = cache[event]
        if not summary or "audit_fetch_error" in summary:
            verdict, detail, matches = "Justified Exclusion", "ESPN unavailable or missing event ID; not independently validated", []
        else:
            verdict, detail, matches = inspect(summary,event,pid,name)
        counts[verdict] += 1
        print("AUDIT_ROW",json.dumps({"forecast_id":key,"player":name,"event_id":event,"stat":card.get("Stat"),"line":card.get("Line"),"frozen_player_id":pid,"exclusion_reason":grade.get("note") or grade.get("reason"),"grade":grade,"verdict":verdict,"detail":detail,"espn_matches":matches},ensure_ascii=False),flush=True)
    print("AUDIT_SUMMARY",json.dumps(dict(counts)),flush=True)
    print("EXPECTED_COUNT_MATCH",len(records)==17,flush=True)

if __name__ == "__main__":
    main()
