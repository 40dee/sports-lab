"""Prepare historical V3 migration. No writes without explicit apply and manifest digest."""
import argparse
import csv
import hashlib
import json
import os
import re
from datetime import datetime, timezone
from urllib.parse import urlparse
import requests

import sqlite3

INCIDENT="401909324:3064440"
TAG="grading-v3-historical"

def migrate(db, groups, apply=False):
    """DB-API transaction; caller supplies isolated SQLite or reviewed remote adapter."""
    db.execute("BEGIN IMMEDIATE")
    stamp=datetime.now(timezone.utc).isoformat()
    def get(ns,k):
        row=db.execute("SELECT payload FROM sports_records WHERE namespace=? AND key=?",(ns,k)).fetchone()
        return json.loads(row[0]) if row else None
    def put(ns,k,value):
        db.execute("INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload,updated=excluded.updated",(ns,k,json.dumps(value),stamp))
    counts={"legacy":0,"pass":0,"review":0}
    try:
        for group,keys in groups.items():
            for k in keys:
                a=get("audit_error",k)
                f=get("forecast",k)
                g=get("grade",k)
                if a is None:
                    raise ValueError("Missing audit ID: "+k)
                if group=="legacy":
                    if f is not None or g is not None or get("paper_forecast",k) is None or not a.get("deferred_permanently"):
                        raise ValueError("Legacy precondition failed: "+k)
                    if not a.get("legacy_retired"):
                        put("audit_error",k,dict(a,legacy_retired=True,resolved=True,migration=TAG,resolved_at=stamp))
                        counts[group]+=1
                else:
                    if not f or f.get("id")!=k:
                        raise ValueError("Frozen identity mismatch: "+k)
                    direction=f.get("result",{}).get("direction")
                    if group=="pass":
                        if direction!="PASS" or (g is not None and (g.get("status"),g.get("outcome"))!=("EXCLUDED","PASS")):
                            raise ValueError("PASS precondition failed: "+k)
                        if g is None:
                            put("grade",k,dict(status="EXCLUDED",outcome="PASS",actual=None,graded_at=stamp,event_id=str(f["event_id"]),note="Intentional model PASS.",migration=TAG))
                            counts[group]+=1
                        if not a.get("resolved"):
                            put("audit_error",k,dict(a,resolved=True,resolved_at=stamp,migration=TAG))
                    elif group=="review":
                        if g is not None or direction not in ("MORE","LESS") or str(f.get("event_id"))!="401909324" or str(f.get("result",{}).get("player_id")) not in ("3064440","3064440.0"):
                            raise ValueError("Identity review precondition failed: "+k)
                        if a.get("incident_key")!=INCIDENT:
                            put("audit_error",k,dict(a,incident_key=INCIDENT,deferred_permanently=True,resolved=True,migration=TAG,resolved_at=stamp))
                            counts[group]+=1
        if groups["review"]:
            old=get("player_grade_error",INCIDENT) or {}
            if old and old.get("state")!="identity_review":
                raise ValueError("Conflicting existing incident")
            ids=sorted(set(old.get("forecast_ids",[]))|set(groups["review"]))
            if ids!=old.get("forecast_ids") or not old:
                put("player_grade_error",INCIDENT,dict(old,event_id="401909324",player_id="3064440",state="identity_review",reason="historical_appearance_unverified",forecast_ids=ids,affected_count=len(ids),first_seen=old.get("first_seen",stamp),last_seen=stamp))
        if apply: db.commit()
        else: db.rollback()
        return counts
    except BaseException:
        db.rollback()
        raise

def main():
    p=argparse.ArgumentParser()
    p.add_argument("manifest")
    p.add_argument("--apply",action="store_true")
    p.add_argument("--fixture-db",help="Local isolated SQLite fixture only")
    p.add_argument("--confirm",default="")
    args=p.parse_args()
    raw=open(args.manifest,"rb").read()
    digest=hashlib.sha256(raw).hexdigest()
    rows=list(csv.DictReader(raw.decode("utf-8-sig").splitlines()))
    groups={"legacy":[],"pass":[],"review":[]}
    seen=set()
    for r in rows:
        k=r["forecast_id"]
        if not re.fullmatch(r"[0-9a-f]{64}",k) or k in seen:
            raise SystemExit("Invalid or duplicate forecast ID")
        seen.add(k)
        if r["forecast_found"]=="False" and r["deferred_permanently"]=="True":
            groups["legacy"].append(k)
        elif r["forecast_found"]=="True" and r["direction"]=="PASS":
            groups["pass"].append(k)
        elif r["event_id"]=="401909324" and r["player_id"] in ("3064440","3064440.0") and r["direction"] in ("MORE","LESS"):
            groups["review"].append(k)
        else:
            raise SystemExit("Unexpected manifest row")
    if [len(groups[k]) for k in ("legacy","pass","review")] != [279,113,5]:
        raise SystemExit("Unexpected cohort counts")
    print(json.dumps({"manifest_sha256":digest,"counts":{k:len(v) for k,v in groups.items()},"apply":args.apply}))
    if args.apply and args.confirm != "APPLY_GRADING_V3:"+digest:
        raise SystemExit("Explicit manifest confirmation required")
    if not args.fixture_db:
        raise SystemExit("Production adapter locked pending review; provide isolated fixture database.")
    with sqlite3.connect(args.fixture_db) as db:
        print(json.dumps(migrate(db,groups,args.apply)))

if __name__=="__main__":
    main()
