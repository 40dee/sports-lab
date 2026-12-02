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

def main():
    p=argparse.ArgumentParser()
    p.add_argument("manifest")
    p.add_argument("--apply",action="store_true")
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
    if not args.apply:
        return
    if args.confirm != "APPLY_GRADING_V3:"+digest:
        raise SystemExit("Explicit manifest confirmation required")
    # Production execution is intentionally locked until database-side
    # transactional preconditions and compact-forecast validation are reviewed.
    raise SystemExit("Apply locked: production transaction implementation requires review.")

if __name__=="__main__":
    main()
