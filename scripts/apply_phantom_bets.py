"""Apply only the approved preview IDs; preserve original payload fields and timestamps."""
import csv
import json
import sys
from collections import Counter
from scripts.migrate_grading_v3 import TursoTransaction
from scripts.preview_phantom_bets import classify


def migrate(db, rows):
    expected = {"EXCLUDED_DEMON": 667, "EXCLUDED_PHANTOM_BET": 43}
    manifest = {r["forecast_id"]: r["proposed_status"] for r in rows}
    if len(rows) != 710 or len(manifest) != 710 or Counter(manifest.values()) != expected:
        raise ValueError("Approved manifest mismatch")
    for offset in range(0,len(rows),50):
        batch = rows[offset:offset+50]
        apply_batch(db,batch)
        print("BATCH_VERIFIED",offset+len(batch),flush=True)
    row = read_query(db,"""SELECT count(*) FROM sports_records WHERE namespace='forecast' AND json_extract(payload,'$.exclusion_status') IN ('EXCLUDED_DEMON','EXCLUDED_PHANTOM_BET')""").fetchone()
    if int(row[0]) != 710: raise RuntimeError("Unexpected global exclusion count")
    print("FINAL_VERIFIED",row[0],flush=True)

def apply_batch(db, rows):
    manifest = {r["forecast_id"]:r["proposed_status"] for r in rows}
    data = json.dumps(manifest)
    expected = Counter(manifest.values())
    db.execute("BEGIN IMMEDIATE")
    try:
        # Validate every ID and current eligibility against the approved snapshot.
        snapshot = db.execute("""SELECT json_group_array(json_array(f.key,
            json_extract(f.payload,'$.card."Line Type"'),
            json_extract(f.payload,'$.result.direction'),
            json_extract(f.payload,'$.card."Available Sides"'),
            json_extract(f.payload,'$.exclusion_status'),
            json_extract(f.payload,'$.card.Platform')))
            FROM sports_records f JOIN json_each(?) j ON j.key=f.key
            WHERE f.namespace='forecast'""",(data,)).fetchone()
        current = {r[0]:r[1:] for r in json.loads(snapshot[0])}
        for r in rows:
            k = r["forecast_id"]
            row = current.get(k)
            if not row or str(row[4]).lower() != 'prizepicks' or row[0].strip().lower() != r['line_type'].strip().lower() or row[1] != r['direction'] or classify(*row[:3])[1] != manifest[k] or row[3] not in (None,manifest[k]):
                raise ValueError("Candidate changed: "+k)
        # Existing grade rows retain outcome, actual, timestamps and all metadata.
        db.execute("""UPDATE sports_records SET payload=json_set(payload,
            '$.original_grade_status',json_extract(payload,'$.status'),
            '$.status',(SELECT value FROM json_each(?) WHERE key=sports_records.key))
            WHERE namespace='grade' AND key IN (SELECT key FROM json_each(?))
            AND coalesce(json_extract(payload,'$.status'),'') NOT IN ('EXCLUDED_DEMON','EXCLUDED_PHANTOM_BET')""",(data,data))
        # A grade sentinel also protects against the currently deployed worker,
        # which skips every ID with an existing grade, even before hotfix deployment.
        db.execute("""INSERT INTO sports_records(namespace,key,payload,updated)
            SELECT 'grade',j.key,json_object('status',j.value,'exclusion_migration','phantom-bets-v1'),datetime('now')
            FROM json_each(?) j WHERE NOT EXISTS
            (SELECT 1 FROM sports_records g WHERE g.namespace='grade' AND g.key=j.key)""",(data,))
        db.execute("""UPDATE sports_records SET payload=json_set(payload,'$.exclusion_status',
            (SELECT value FROM json_each(?) WHERE key=sports_records.key))
            WHERE namespace='forecast' AND key IN (SELECT key FROM json_each(?))
            AND json_extract(payload,'$.exclusion_status') IS NULL""",(data,data))
        verify(db,data,expected)
        db.commit()
        if isinstance(db,TursoTransaction): db.baton=None
    except BaseException:
        try: db.rollback()
        except Exception: pass
        raise
    verify(db,data,expected,postcommit=True)

def read_query(db,sql,params=()):
    if not isinstance(db,TursoTransaction):
        return db.execute(sql,params)
    import requests
    args=[{"type":"text","value":str(v)} for v in params]
    response=requests.post(db.url,headers={"Authorization":"Bearer "+db.token},json={"requests":[{"type":"execute","stmt":{"sql":sql,"args":args,"want_rows":True}},{"type":"close"}]},timeout=60)
    response.raise_for_status()
    item=response.json()["results"][0]
    if item["type"]!="ok": raise RuntimeError("Readback failed")
    rows=item["response"]["result"]["rows"]
    class Cursor:
        def fetchone(self): return tuple(c.get("value") for c in rows[0]) if rows else None
    return Cursor()

def verify(db,data,expected,postcommit=False):
    for status,count in expected.items():
        execute = (lambda sql,params: read_query(db,sql,params)) if postcommit else db.execute
        row=execute("""SELECT count(*) FROM sports_records f
            WHERE f.namespace='forecast' AND f.key IN (SELECT key FROM json_each(?) WHERE value=?)
            AND json_extract(f.payload,'$.exclusion_status')=(SELECT json_extract(g.payload,'$.status') FROM sports_records g WHERE g.namespace='grade' AND g.key=f.key)
            AND json_extract(f.payload,'$.exclusion_status') IN ('EXCLUDED_DEMON','EXCLUDED_PHANTOM_BET')""",(data,status)).fetchone()
        if int(row[0])!=count: raise RuntimeError("Exclusion verification failed")
        print("VERIFIED",status,count,flush=True)

if __name__ == '__main__':
    if len(sys.argv)!=3 or sys.argv[2]!='APPLY_APPROVED_710':
        raise SystemExit("Explicit approval required")
    with open(sys.argv[1],newline='',encoding='utf-8') as f:
        migrate(TursoTransaction(),list(csv.DictReader(f)))
