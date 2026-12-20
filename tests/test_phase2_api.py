from datetime import datetime, timedelta, timezone
import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from sports_api.main import create_app
from sports_api.store import UpstreamUnavailable


class SavedStore:
    def __init__(self):
        self.records = {'forecast': {}, 'grade': {}}
        self.revision = 0
        self.offline = False
        self.health_checks = 0
        for i in range(32):
            key = str(i)
            start = datetime(2026, 12, 19, 1, tzinfo=timezone.utc) + timedelta(minutes=i)
            self.records['forecast'][key] = {
                'event_id': key,
                'created_at': (start - timedelta(hours=1)).isoformat(),
                'card': {'Fixture ID': key, 'Player': 'Test Player', 'Game': 'A vs B',
                         'Stat': 'Points', 'Platform': 'prizepicks', 'Period': 'result',
                         'Line': 20.5, 'Line Type': 'Standard', 'Start (UTC)': start.isoformat()},
                'result': {'direction': 'MORE', 'projection': 22.125,
                           'estimated_hit_probability': .75},
            }
            if i < 30:
                self.records['grade'][key] = {'actual': 25 if i % 2 else 15, 'status': 'FINAL',
                                              'outcome': 'WIN' if i % 2 else 'LOSS'}

    def items(self, namespace):
        return self.records[namespace].items()

    def versions(self, *namespaces):
        if self.offline:
            raise UpstreamUnavailable
        return (self.revision,)

    def ping(self):
        self.health_checks += 1
        if self.offline:
            raise UpstreamUnavailable


def api(monkeypatch):
    monkeypatch.setenv('API_SECRET', 'current')
    monkeypatch.setenv('API_SECRET_PREV', 'previous')
    store = SavedStore()
    client = TestClient(create_app(store), headers={'Authorization': 'Bearer current'})
    return store, client


def test_auth_health_and_deferred_routes(monkeypatch):
    store, client = api(monkeypatch)
    denied = client.get('/v1/results', headers={'Authorization': ''})
    assert denied.status_code == 401
    assert denied.json()['error']['code'] == 'unauthorized'
    assert denied.json()['error']['request_id'] == denied.headers['X-Request-Id']
    assert client.get('/v1/results', headers={'Authorization': 'Bearer previous'}).status_code == 200
    store.offline = True
    assert client.get('/healthz', headers={'Authorization': ''}).status_code == 200
    assert client.get('/healthz?strict=1').status_code == 503
    assert store.health_checks == 1
    assert client.get('/v1/plays/example').json()['error']['code'] == 'not_found'
    assert client.post('/v1/settings/tools/manual-import').status_code == 404


def test_results_pin_etags_and_fallback(monkeypatch):
    store, client = api(monkeypatch)
    import sports_api.main as api_main

    tick = 100
    monkeypatch.setattr(api_main, 'monotonic', lambda: tick)
    first = client.get('/v1/results')
    pin = first.json()['page']['pin']
    first_payload = first.json()
    assert first_payload['page']['total'] == 32
    assert len(first_payload['data']['rows']) == 25
    second_payload = client.get(f'/v1/results?page=2&pin={pin}&fmt=obj').json()
    assert second_payload['page']['pin'] == pin
    assert len(second_payload['data']) == 7
    id_index = first_payload['data']['cols'].index('ID')
    ids = {row[id_index] for row in first_payload['data']['rows']}
    assert not ids.intersection(row['ID'] for row in second_payload['data'])
    etag = first.headers['ETag']
    assert client.get('/v1/results', headers={'If-None-Match': etag}).status_code == 304
    tick += 31
    store.records['grade']['31'] = {'outcome': 'WIN', 'status': 'FINAL', 'actual': 25}
    store.revision += 1
    conflict = client.get(f'/v1/results?page=2&pin={pin}')
    assert conflict.status_code == 409
    assert conflict.json()['error']['details']['pin'] != pin
    tick += 31
    store.offline = True
    stale = client.get('/v1/results')
    assert stale.json()['meta']['stale']
    assert stale.headers['X-Stale'] == '1'
    assert stale.headers['Cache-Control'] == 'no-store'


def test_results_summary_and_chart_filters(monkeypatch):
    _, client = api(monkeypatch)
    summary = client.get('/v1/results/summary?date=2026-12-18')
    assert summary.json()['data'] == {'n': 30, 'hit_rate': .5, 'brier': pytest.approx(.26, abs=1e-12)}
    assert client.get('/v1/results/summary?result=WIN').status_code == 400
    chart = client.get('/v1/results/chart?result=WIN&player=Test%20Player&prop=PTS&fmt=obj')
    rows = chart.json()['data']
    assert len(rows) == 18
    assert {row['Outcome'] for row in rows} == {'WIN'}
    assert {row['Value'] for row in rows if row['Series'] == 'Projection'} == {22.125}
    assert client.get('/v1/results?page_size=101').status_code == 400


def test_meta_uses_pacific_key_and_verified_schedule(monkeypatch):
    store, client = api(monkeypatch)
    import sports_api.main as api_main

    reference = datetime(2026, 12, 20, 7, 59, tzinfo=timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return reference

    def records(keys):
        assert ('automation', '2026-12-19') in keys
        return {
            ('board_run', '2026-12-19'): {
                'stage': 'finished', 'import_complete': True,
                'started_at': '2026-12-20T05:00:00Z', 'finished_at': '2026-12-20T06:44:00Z',
            },
            ('preparation', 'last'): {'state': 'complete', 'run_at': '2026-12-20T06:00:00Z'},
            ('nba_schedule_status', '2026-12-19'): {
                'day': '2026-12-19', 'games_total': 0, 'verified': True,
            },
        }

    monkeypatch.setattr(api_main, 'datetime', Clock)
    monkeypatch.setattr(store, 'records', records, raising=False)
    body = client.get('/v1/meta').json()['data']
    assert body['snap_age_seconds'] == 4500
    assert body['is_stale'] is False
    assert body['empty_slate'] is True
    assert body['preparation_complete'] is True
    reference += timedelta(seconds=1)
    assert client.get('/v1/meta').json()['data']['is_stale'] is True


def test_research_aggregates_full_cohort_and_caps_history(monkeypatch):
    store, client = api(monkeypatch)
    keys = [str(index) for index in range(102)]
    store.records.update({
        'combo': {key: {
            'id': key, 'size': 2, 'day': '2026-12-19', 'created_at': f'2026-12-19/{int(key):03}',
            'legs': [{'forecast_id': 'missing-one', 'event_id': 1},
                     {'forecast_id': 'missing-two', 'event_id': 2}],
        } for key in keys},
        'combo_grade': {key: {'state': 'ALL_HIT' if key == '0' else 'MISSED'} for key in keys},
        'combo_cohort': {'2026-12-19': {'policies': {'balanced-v1': keys}}},
    })
    response = client.get('/v1/combos/research')
    data = response.json()['data']
    assert 'page' not in response.json()
    assert data['summary']['by_size_and_policy'][0]['All-hit rate'] == pytest.approx(1 / 102)
    assert len(data['frozen']) == len(data['suggestions']) == 100
    assert data['suggestions'][0]['combo_id'] == '101'
    assert 'cohort' not in data
    assert len(client.get('/v1/combos/research?include=cohort').json()['data']['cohort']) == 102
