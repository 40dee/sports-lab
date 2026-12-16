from datetime import datetime, timedelta, timezone
import sqlite3

from scripts import board_snapshot_60m as study


def test_study_budget_is_atomic_and_total(monkeypatch):
    db = sqlite3.connect(":memory:")
    db.execute("CREATE TABLE sports_records(namespace,key,payload,updated,PRIMARY KEY(namespace,key))")
    monkeypatch.setattr(study, "query", lambda sql, args, fetch: db.execute(sql, args).fetchall())
    assert not study.reserve(10, study.BOARD_MARKETS)
    assert all(study.reserve(10, ("player_points",)) for _ in range(10))
    assert not study.reserve(10, ("player_points",))
    assert db.execute("SELECT namespace,payload FROM sports_records").fetchall() == [
        ("board_snapshot_60m", "10")]


def test_game_time_uses_tipoff_and_requires_unique_team_match():
    clock = datetime(2026, 12, 16, 23, tzinfo=timezone.utc)
    start = (clock + timedelta(minutes=65)).isoformat()
    scoreboard = {"events": [{"id": "espn1", "date": start, "competitions": [
        {"competitors": [{"team": {"abbreviation": "DEN"}}, {"team": {"abbreviation": "POR"}}]}]}]}
    event = {"id": "provider1", "home_team": "Denver Nuggets", "away_team": "Portland Trail Blazers",
             "commence_time": start}
    due = study.games_due(scoreboard, [event], clock)
    assert due[0][2] == clock + timedelta(minutes=5)
    assert due[0][3] == event
    assert study.games_due(scoreboard, [event, event], clock)[0][3] is None


def test_two_sided_pin_and_pp_line_movement():
    def quotes(pp, pin):
        return [{"player_key": "example player", "stat": "points",
                 "prizepicks": [{"line": pp, "tier": "Standard", "sides": ["MORE", "LESS"]}],
                 "pinnacle": [{"line": pin, "side": side} for side in ("MORE", "LESS")]}]

    before, after = quotes(17.5, 18.5), quotes(17.5, 19.5)
    assert study.movement(before, after, "pinnacle") == {"matched": 1, "moved": 1, "baseline_only": 0, "snapshot_only": 0}
    assert study.movement(before, after, "prizepicks") == {"matched": 2, "moved": 0, "baseline_only": 0, "snapshot_only": 0}


def test_injury_post_keeps_publication_and_first_seen_distinct():
    decision = datetime(2026, 12, 16, 23, tzinfo=timezone.utc)
    start = decision + timedelta(minutes=60)
    published = (decision - timedelta(minutes=11)).isoformat()
    seen = (decision - timedelta(minutes=1)).isoformat()
    rows = study.annotate([{"player": "Example Player"}], start, decision,
                          [{"text": "Example Player ruled out", "timestamp": published,
                            "first_seen_at": seen, "first_observed_at": seen}])
    assert rows[0]["bluesky_status"] == "OUT"
    assert rows[0]["bluesky_first_seen_at"] == seen
    assert rows[0]["bluesky_injury_posts"][0]["timestamp"] == published


def test_one_slate_pilot_only_reaches_points_capture(monkeypatch):
    clock = datetime(2026, 12, 16, 23, tzinfo=timezone.utc)
    monkeypatch.setattr(study, "now", lambda: clock)
    monkeypatch.setattr(study, "archive_news", lambda: None)
    monkeypatch.setattr(study, "read", lambda *a: 0)
    monkeypatch.setenv("THE_ODDS_API_KEY", "test-key")
    monkeypatch.setattr(study, "request_json", lambda url, **params: {
        "events": [{"date": (clock + timedelta(hours=1)).isoformat()}]})
    monkeypatch.setattr(study, "games_due", lambda *a: ["one"])
    calls = []
    monkeypatch.setattr(study, "capture_game", lambda *a: calls.append(a))
    study.collect()
    assert calls == [("one", "test-key", 10, ("player_points",))]
    clock += timedelta(days=1)
    study.collect()
    assert len(calls) == 1
