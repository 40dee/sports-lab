"""The default Plays view is built behind the scenes and served from memory."""
from datetime import datetime, timezone

import pytest

from sports_api.plays_prepared import (
    FRESH_SECONDS, MAX_AGE_SECONDS, Preparing, PreparedPlays, without_started,
)

NOW = datetime(2027, 1, 1, 20, tzinfo=timezone.utc)
LATER_GAME = '2027-01-02T03:00:00+00:00'
EARLY_GAME = '2027-01-01T20:30:00+00:00'


def card(player, start):
    return {'player': player, 'card': {'Fixture ID': player, 'Game': 'A vs B', 'Player': player,
                                       'Stat': 'Points', 'Platform': 'prizepicks', 'Period': 'result',
                                       'Line': 20.5, 'Start (UTC)': start}}


def payload():
    return {'board': {'day': '2027-01-01', 'needs_verification': 1},
            'cards': [card('Early', EARLY_GAME), card('Late', LATER_GAME)]}


class Harness:
    def __init__(self, stale=False, failure=None):
        self.time, self.jobs, self.builds = 0, [], 0
        self.stale, self.failure = stale, failure
        self.prepared = PreparedPlays(self.build, spawn=self.jobs.append, clock=lambda: self.time)

    def build(self):
        self.builds += 1
        if self.failure:
            raise self.failure
        return payload(), True, self.stale, False, set()

    def finish(self):
        while self.jobs:
            self.jobs.pop(0)()


def test_first_request_waits_for_one_background_build():
    h = Harness()
    for _ in range(3):
        with pytest.raises(Preparing):
            h.prepared.get(NOW)
    assert len(h.jobs) == 1
    h.finish()
    assert h.prepared.get(NOW) == (payload(), True, False, False)
    assert h.builds == 1 and not h.jobs


def test_an_ageing_copy_is_served_as_updating_while_it_refreshes():
    h = Harness()
    h.prepared.refresh()
    h.finish()
    h.time = FRESH_SECONDS + 1
    assert h.prepared.get(NOW)[2] is True
    assert len(h.jobs) == 1


def test_an_old_or_previous_day_copy_is_not_served():
    h = Harness()
    h.prepared.refresh()
    h.finish()
    with pytest.raises(Preparing):
        h.prepared.get(datetime(2027, 1, 2, 20, tzinfo=timezone.utc))
    h.jobs.clear()
    h.prepared.running = False
    h.time = MAX_AGE_SECONDS + 1
    with pytest.raises(Preparing):
        h.prepared.get(NOW)


def test_started_games_are_never_shown():
    after_tip = datetime(2027, 1, 1, 21, tzinfo=timezone.utc)
    h = Harness()
    h.prepared.refresh()
    h.finish()
    assert [c['player'] for c in h.prepared.get(after_tip)[0]['cards']] == ['Late']
    unverified = {__import__('core.forecast_rows').forecast_rows.identity(card('Early', EARLY_GAME)['card'])}
    assert without_started(payload(), unverified, after_tip)['board']['needs_verification'] == 0
    assert without_started(payload(), set(), after_tip)['board']['needs_verification'] == 1


def test_a_failed_build_is_reported_and_retried():
    h = Harness(failure=RuntimeError('boom'))
    with pytest.raises(Preparing):
        h.prepared.get(NOW)
    h.finish()
    with pytest.raises(RuntimeError):
        h.prepared.get(NOW)
    assert len(h.jobs) == 1


def test_a_fallback_result_is_not_stored_as_new():
    h = Harness(stale=True)
    h.prepared.refresh()
    h.finish()
    assert h.prepared.copy is None


def test_api_prepares_at_startup_and_serves_the_copy(monkeypatch):
    pytest.importorskip('fastapi')
    pytest.importorskip('httpx')
    from time import sleep

    from fastapi.testclient import TestClient

    import sports_api.main as api_main

    class Store:
        def versions(self, *namespaces):
            return (1,)

    builds = []

    def build(*_):
        builds.append(1)
        return {'board': {'day': api_main.slate_day(datetime.now(timezone.utc))}, 'cards': []}

    monkeypatch.setenv('API_SECRET', 'current')
    monkeypatch.setattr(api_main, 'build_plays', build)
    monkeypatch.setattr(api_main, 'load_status', lambda *_: {
        'import_complete': True, 'preparation_complete': True, 'snap': 'one'})
    app = api_main.create_app(Store(), prepare_plays=True)
    with TestClient(app, headers={'Authorization': 'Bearer current'}) as client:
        for _ in range(100):
            if app.state.prepared_plays.copy:
                break
            sleep(.05)
        first, second = client.get('/v1/plays'), client.get('/v1/plays')
    assert [first.status_code, second.status_code] == [200, 200]
    assert builds == [1]
