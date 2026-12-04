"""Read-only candidate preview. Never writes to Turso."""
import csv
import json
import os
import urllib.request
from collections import Counter
from pathlib import Path

SQL = """SELECT f.key,
 json_extract(f.payload,'$.card."Line Type"'),
 json_extract(f.payload,'$.result.direction'),
 json_extract(f.payload,'$.card."Available Sides"'),
 json_extract(f.payload,'$.card.Player'),
 json_extract(f.payload,'$.card.Stat'),
 json_extract(f.payload,'$.card.Line'),
 json_extract(f.payload,'$.created_at'),
 json_extract(f.payload,'$.card."Start (UTC)"'),
 json_extract(f.payload,'$.result.selection_allowed'),
 json_extract(g.payload,'$.status'),
 json_extract(g.payload,'$.outcome'),
 json_extract(g.payload,'$.actual'),
 json_extract(f.payload,'$.result.estimated_hit_probability')
 FROM sports_records f LEFT JOIN sports_records g
 ON g.namespace='grade' AND g.key=f.key
 WHERE f.namespace='forecast'
 AND lower(trim(json_extract(f.payload,'$.card.Platform')))='prizepicks'
 AND (lower(trim(json_extract(f.payload,'$.card."Line Type"')))='demon'
 OR (lower(trim(json_extract(f.payload,'$.card."Line Type"')))='goblin'
 AND upper(trim(json_extract(f.payload,'$.result.direction')))='LESS'))
 ORDER BY f.key"""

def classify(tier, direction, raw):
    if tier.lower().strip() == 'demon':
        return 'CONFIRMED_INVALID', 'EXCLUDED_DEMON', 'Current policy excludes all Demons; not proof of historical impossibility'
    try:
        sides = json.loads(raw) if isinstance(raw, str) else raw
    except (ValueError, TypeError):
        sides = None
    if not isinstance(sides, list) or not sides or any(not isinstance(s, str) or s.strip().upper() not in ('MORE','LESS') for s in sides):
        return 'AMBIGUOUS_METADATA', 'MANUAL_REVIEW', 'Missing or malformed historical offered sides'
    if 'LESS' in {s.strip().upper() for s in sides}:
        return 'CONFIRMED_INVALID', 'EXCLUDED_POLICY_GOBLIN_LESS', 'Historically offered LESS; excluded by current policy only'
    return 'CONFIRMED_INVALID', 'EXCLUDED_PHANTOM_BET', 'Historical offered sides did not include LESS'

def main():
    url = os.environ['TURSO_DATABASE_URL'].replace('libsql://','https://').rstrip('/')+'/v2/pipeline'
    body = {'requests':[{'type':'execute','stmt':{'sql':SQL}},{'type':'close'}]}
    req = urllib.request.Request(url,data=json.dumps(body).encode(),headers={'Authorization':'Bearer '+os.environ['TURSO_AUTH_TOKEN'],'Content-Type':'application/json'})
    with urllib.request.urlopen(req,timeout=90) as response:
        result = json.load(response)['results'][0]
    if result['type'] != 'ok':
        raise RuntimeError(result)
    rows = result['response']['result']['rows']
    path = Path('research_outputs/phantom_bets_preview.csv')
    path.parent.mkdir(parents=True,exist_ok=True)
    counts = Counter()
    settled = Counter()
    with path.open('w',newline='',encoding='utf-8') as out:
        writer = csv.writer(out)
        writer.writerow(['forecast_id','line_type','direction','available_sides','player','stat','line','created_at','start_utc','selection_allowed','grade_status','outcome','actual','estimated_hit_probability','classification','proposed_status','reason'])
        for row in rows:
            values = [v.get('value') for v in row]
            classification,status,reason = classify(values[1],values[2],values[3])
            writer.writerow(values+[classification,status,reason])
            key = (values[1].strip().lower(),classification,status)
            counts[key] += 1
            if values[10]=='FINAL' and values[11] in ('WIN','LOSS'):
                settled[key] += 1
    print('PREVIEW_COUNTS',json.dumps([dict(tier=k[0],classification=k[1],status=k[2],records=v,settled=settled[k]) for k,v in sorted(counts.items())]))
    print('TOTAL_CANDIDATES',len(rows))
    print('DATABASE_WRITES 0')

if __name__ == '__main__':
    main()
