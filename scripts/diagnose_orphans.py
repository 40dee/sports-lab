"""Read-only exact-key reconciliation; absence is not proof of deletion."""
import json
import audit_export

def main():
    audit_export.SQL = """WITH missing AS (
      SELECT a.key FROM sports_records a
      LEFT JOIN sports_records f ON f.namespace='forecast' AND f.key=a.key
      LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=a.key
      WHERE a.namespace='audit_error' AND f.key IS NULL AND g.key IS NULL
      AND COALESCE(json_extract(a.payload,'$.resolved'),0)=0)
      SELECT m.key, r.namespace, r.key FROM missing m
      LEFT JOIN sports_records r ON r.key=m.key AND r.namespace NOT IN ('audit_error','grade')
      ORDER BY m.key,r.namespace"""
    rows = audit_export.read_rows()
    matches = {}
    for key, namespace, other_key in rows:
        matches.setdefault(key, [])
        if namespace:
            matches[key].append(namespace)
    audit_export.SQL = "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
    tables = audit_export.read_rows()
    audit_export.SQL = "SELECT namespace,count(*) FROM sports_records GROUP BY namespace ORDER BY namespace"
    namespaces = audit_export.read_rows()
    with open("orphan_diagnostic.json","w") as out:
        json.dump({"matches":matches,"tables":tables,"namespaces":namespaces},out,indent=2)
    print("ORPHAN_SUMMARY",json.dumps({"investigated":len(matches),
        "alternative_exact_key":sum(bool(v) for v in matches.values()),
        "no_alternative_exact_key":sum(not v for v in matches.values()),
        "confirmed_deleted":0,"tables":tables,"namespaces":namespaces}))
if __name__ == "__main__":
    main()
