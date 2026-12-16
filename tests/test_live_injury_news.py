from datetime import datetime, timezone
from pathlib import Path

from injury_news import live_status_for, news_warning, read_live_posts, read_posts, status_for
from test_combo_regression import Memory


def test_live_feed_uses_latest_status_for_current_pacific_slate():
    now = datetime(2026, 12, 15, 23, tzinfo=timezone.utc)
    start = "2026-12-16T03:00:00Z"
    earlier = {"timestamp": "2026-12-15T07:30:00Z", "text": "Jalen Brunson (ankle) ruled out."}
    questionable = {"timestamp": "2026-12-15T19:00:00Z", "text": "Jalen Brunson is listed as questionable."}
    doubtful = {"timestamp": "2026-12-15T21:00:00Z", "text": "Jalen Brunson (ankle) doubtful."}
    out = {"timestamp": "2026-12-15T22:00:00Z", "text": "Jalen Brunson (ankle) ruled out tonight."}
    available = {"timestamp": "2026-12-15T22:30:00Z", "text": "Jalen Brunson available to play."}
    assert live_status_for([earlier], "Jalen Brunson", start, now) is None
    assert live_status_for([questionable], "Jalen Brunson", start, now) == "QUESTIONABLE"
    assert live_status_for([questionable, doubtful], "Jalen Brunson", start, now) == "DOUBTFUL"
    assert live_status_for([out, doubtful], "Jalen Brunson", start, now) == "OUT"
    assert live_status_for([out, available], "Jalen Brunson", start, now) == "OTHER"
    cleared = dict(out, text="Jalen Brunson is out of concussion protocol.")
    assert live_status_for([cleared], "Jalen Brunson", start, now) is None
    assert live_status_for([out], "Jalen Brunson", "2026-12-15T22:59:00Z", now) is None
    assert status_for([doubtful], "Jalen Brunson", start, now) == "OTHER"
    assert news_warning("QUESTIONABLE") == "Bluesky injury news: Questionable"
    assert news_warning("DOUBTFUL") == "Bluesky injury news: Doubtful"


def test_live_news_snapshot_is_independent_of_projection_inputs():
    store = Memory()
    store.put("injury_news", "latest", {"posts": ["previous projection input"]})
    store.put("injury_news", "live", {"posts": ["new live eligibility input"]})
    assert read_posts(store) == ["previous projection input"]
    assert read_live_posts(store) == ["new live eligibility input"]


def test_streamlit_refreshes_cached_predeployment_injury_module(monkeypatch):
    import injury_news
    from streamlit.testing.v1 import AppTest

    helpers = ("card_news_key", "live_status_for", "news_warning", "read_live_posts", "LIVE_SNAPSHOT_KEY")
    for name in helpers:
        monkeypatch.delattr(injury_news, name)

    app_path = Path(__file__).resolve().parents[1] / "app.py"
    dashboard = AppTest.from_file(str(app_path), default_timeout=60).run()
    assert not dashboard.exception
    assert injury_news.card_news_key({"Player": "Test Player"}) == ("Test Player", "")
    assert all(hasattr(injury_news, name) for name in helpers)
