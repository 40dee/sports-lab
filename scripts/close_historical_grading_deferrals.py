"""Close the five reviewed historical grading deferrals in Turso."""
import argparse
import json
from datetime import datetime, timedelta, timezone

from result_scopes import timestamp
from scripts.migrate_grading_v3 import TursoTransaction

INCIDENT = "401909324:3064440"
OUTCOME = "EXCLUDED_INSUFFICIENT_EVIDENCE"
RULING = "historical_identity_insufficient_evidence"
DEMON_ID = "004e115db974d6ae6a141b1306e644d41750e3546e007d04a44784000a53041c"
FORECAST_IDS = (
    DEMON_ID,
    "2a3b8683925e0094e3163ae533621402414e722b0d36fb74179298b2ad86b745",
    "a425cff63418365efcd77947948c0a309dc557d6e030726cc22387c3c0fbde51",
    "dbdd2986f7a3e1a09b9251b50cba08a41f69349fb5c413892a18cfb698998b30",
    "ea8e1971aaa7b4e851d868001ad001400fa4c1bddc4c6e52aa08f697af77c898",
)


def close_deferrals(db, apply=False, verify=False):
    current = datetime.now(timezone.utc)
    stamp = current.isoformat()
    reads = """
        SELECT f.payload, a.payload, g.payload
        FROM sports_records f
        JOIN sports_records a ON a.namespace='audit_error' AND a.key=f.key
        LEFT JOIN sports_records g ON g.namespace='grade' AND g.key=f.key
        WHERE f.namespace='forecast' AND f.key=?
    """
    writes = """
        INSERT INTO sports_records(namespace,key,payload,updated) VALUES(?,?,?,?)
        ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload, updated=excluded.updated
    """
    db.execute("BEGIN IMMEDIATE" if apply else "BEGIN")
    try:
        incident_row = db.execute(
            "SELECT payload FROM sports_records WHERE namespace='player_grade_error' AND key=?",
            (INCIDENT,),
        ).fetchone()
        incident = json.loads(incident_row[0]) if incident_row else {}
        if sorted(incident.get("forecast_ids", [])) != sorted(FORECAST_IDS):
            raise ValueError("The historical incident membership changed")

        report = []
        for key in FORECAST_IDS:
            row = db.execute(reads, (key,)).fetchone()
            if row is None:
                raise ValueError(f"Missing forecast or audit record: {key}")
            forecast, audit, grade = (json.loads(value) if value else None for value in row)
            card = forecast["card"]
            start = timestamp(card["Start (UTC)"])
            if (forecast.get("id") != key or str(forecast.get("event_id")) != "401909324"
                    or str(forecast.get("result", {}).get("player_id")) != "3064440"
                    or card.get("Player") != "Zach LaVine" or not start
                    or current - start <= timedelta(hours=48)
                    or audit.get("incident_key") != INCIDENT
                    or audit.get("deferred_permanently") is not True):
                raise ValueError(f"Deferred grade precondition changed: {key}")

            grade_done = (
                grade is not None and grade.get("status") == "EXCLUDED"
                and grade.get("outcome") == OUTCOME and grade.get("actual") is None
                and grade.get("deferred_permanently") is True
            )
            audit_done = (
                audit.get("resolution") == RULING and audit.get("outcome") == OUTCOME
                and audit.get("resolved") is True and audit.get("retry_after") is None
            )
            if key == DEMON_ID and grade_done and grade.get("exclusion_status") != "EXCLUDED_DEMON":
                raise ValueError(f"Missing historical Demon exclusion: {key}")
            if grade_done and audit_done:
                report.append({"id": key, "stat": card["Stat"], "line": card["Line"], "state": "verified"})
                continue
            if verify:
                raise ValueError(f"Exclusion did not persist: {key}")
            if grade is not None and not grade_done:
                if key != DEMON_ID or grade != {"status": "EXCLUDED_DEMON", "exclusion_migration": "phantom-bets-v1"}:
                    raise ValueError(f"Unexpected existing grade: {key}")

            if key == DEMON_ID and grade is None:
                raise ValueError(f"Missing historical Demon grade: {key}")
            previous = grade or {}
            if key == DEMON_ID:
                previous = dict(previous, exclusion_status="EXCLUDED_DEMON")
            updated_grade = dict(previous, status="EXCLUDED", outcome=OUTCOME, actual=None,
                                 graded_at=stamp, event_id="401909324", deferred_permanently=True,
                                 note="Historical identity or appearance could not be verified.")
            updated_audit = dict(audit, outcome=OUTCOME, deferred_permanently=True,
                                 retry_after=None, resolved=True, resolution=RULING, cleanup_at=stamp)
            if apply:
                db.execute(writes, ("grade", key, json.dumps(updated_grade), stamp))
                db.execute(writes, ("audit_error", key, json.dumps(updated_audit), stamp))
            report.append({"id": key, "stat": card["Stat"], "line": card["Line"],
                           "state": "updated" if apply else "eligible"})

        if apply:
            db.commit()
        else:
            db.rollback()
        return report
    except BaseException:
        try:
            db.rollback()
        except Exception:
            pass
        raise


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    report = close_deferrals(TursoTransaction(), apply=args.apply)
    print("DEFERRED_GRADING_RESULT", json.dumps(report), flush=True)
    if args.apply:
        checked = close_deferrals(TursoTransaction(), verify=True)
        print("DEFERRED_GRADING_VERIFIED", json.dumps(checked), flush=True)


if __name__ == "__main__":
    main()
