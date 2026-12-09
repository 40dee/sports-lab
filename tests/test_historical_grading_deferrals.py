import json
import sqlite3

import pytest

from research.proven_edges_filter import is_excluded_record
from scripts.close_historical_grading_deferrals import (
    DEMON_ID, FORECAST_IDS, INCIDENT, OUTCOME, close_deferrals,
)


@pytest.fixture
def records():
    with sqlite3.connect(":memory:") as db:
        db.execute("""CREATE TABLE sports_records (
            namespace TEXT, key TEXT, payload TEXT, updated TEXT,
            PRIMARY KEY(namespace, key)
        )""")

        def put(namespace, key, data):
            db.execute("INSERT INTO sports_records VALUES (?, ?, ?, '')",
                       (namespace, key, json.dumps(data)))

        put("player_grade_error", INCIDENT, {"forecast_ids": list(FORECAST_IDS)})
        for key in FORECAST_IDS:
            put("forecast", key, {
                "id": key, "event_id": "401909324", "result": {"player_id": "3064440"},
                "card": {"Player": "Zach LaVine", "Stat": "Fantasy Score", "Line": 28.5,
                         "Start (UTC)": "2026-11-26T03:10:00Z"},
            })
            put("audit_error", key, {"incident_key": INCIDENT, "deferred_permanently": True})
        put("grade", DEMON_ID, {"status": "EXCLUDED_DEMON", "exclusion_migration": "phantom-bets-v1"})
        put("grade", "other", {"status": "FINAL", "outcome": "WIN"})
        db.commit()
        yield db


def snapshot(db):
    return {(namespace, key): json.loads(payload) for namespace, key, payload in db.execute(
        "SELECT namespace, key, payload FROM sports_records"
    )}


def test_closes_only_reviewed_records_and_preserves_the_demon_exclusion(records):
    before = snapshot(records)
    assert all(row["state"] == "eligible" for row in close_deferrals(records))
    assert snapshot(records) == before
    assert all(row["state"] == "updated" for row in close_deferrals(records, apply=True))
    after = snapshot(records)
    for key in FORECAST_IDS:
        assert after["grade", key]["outcome"] == OUTCOME
        assert after["grade", key]["deferred_permanently"] is True
        assert after["audit_error", key]["deferred_permanently"] is True
        assert after["audit_error", key]["retry_after"] is None
        assert after["forecast", key] == before["forecast", key]
    assert after["grade", DEMON_ID]["exclusion_migration"] == "phantom-bets-v1"
    assert is_excluded_record(after["grade", DEMON_ID])
    assert after["grade", "other"] == before["grade", "other"]
    assert all(row["state"] == "verified" for row in close_deferrals(records, verify=True))
    assert all(row["state"] == "verified" for row in close_deferrals(records, apply=True))
    assert snapshot(records) == after


def test_conflicting_grade_aborts_every_update(records):
    records.execute("INSERT INTO sports_records VALUES ('grade', ?, ?, '')",
                    (FORECAST_IDS[-1], json.dumps({"status": "FINAL", "outcome": "WIN"})))
    records.commit()
    before = snapshot(records)
    with pytest.raises(ValueError, match="Unexpected existing grade"):
        close_deferrals(records, apply=True)
    assert snapshot(records) == before
