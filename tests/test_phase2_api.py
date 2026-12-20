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


def frozen_api(monkeypatch):
    from scripts.freeze_v1_contract import FrozenStore, REFERENCE
    import sports_api.main as api_main

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return REFERENCE

    monkeypatch.setattr(api_main, 'datetime', Clock)
    monkeypatch.setenv('API_SECRET', 'frozen')
    store = FrozenStore()
    return store, TestClient(create_app(store), headers={'Authorization': 'Bearer frozen'})


def test_frozen_contract_routes_and_schemas(monkeypatch):
    import json
    from jsonschema import Draft202012Validator
    from scripts.freeze_v1_contract import FIXTURES, SCHEMAS, build_goldens

    _, client = frozen_api(monkeypatch)
    goldens = json.loads((FIXTURES / 'goldens.json').read_text())
    assert build_goldens() == goldens
    paths = {
        'combos.research': '/v1/combos/research',
        'results.chart': '/v1/results/chart',
        'results.summary': '/v1/results/summary',
    }
    actual = {key: client.get(path).json()['data'] for key, path in paths.items()}
    board = client.get('/v1/plays?include=result').json()['data']
    actual.update({'plays.board': board['board'], 'plays.card': board['cards']})
    combos = client.get('/v1/combos?include=hit_rates_by_size').json()['data']
    for name in ('suggestions', 'goblin', 'played'):
        actual[f'combos.{name}'] = combos[name]
    actual['combos.leg'] = [leg for name in ('suggestions', 'goblin', 'played')
                            for combo in combos[name] for leg in combo['legs']]
    actual['results.row'] = client.get('/v1/results?fmt=obj').json()['data']
    for name, value in actual.items():
        assert value == goldens[name], name
        schema = json.loads((SCHEMAS / f'{name}.schema.json').read_text())
        Draft202012Validator.check_schema(schema)
        validator = Draft202012Validator(schema)
        for instance in value if isinstance(value, list) else [value]:
            validator.validate(instance)


def test_plays_filters_cursor_and_previous_complete_board(monkeypatch):
    store, client = frozen_api(monkeypatch)
    first = client.get('/v1/plays?limit=1')
    assert first.status_code == 200
    assert first.json()['meta']['preparation_complete']
    next_cursor = first.json()['page']['next']
    assert next_cursor
    second = client.get(f'/v1/plays?limit=1&cursor={next_cursor}')
    assert second.status_code == 200
    assert first.json()['data']['cards'] != second.json()['data']['cards']
    assert 'result' not in first.json()['data']['cards'][0]
    pts = client.get('/v1/plays?stat=pts&cols=stat').json()['data']['cards']
    assert pts == [{'stat': 'PTS'}]
    pra = client.get('/v1/plays?stat=pra&cols=stat').json()['data']['cards']
    assert pra == [{'stat': 'PTS + REB + AST'}]
    fantasy = client.get('/v1/plays?stat=fantasy&line_type=Goblin').json()['data']['cards']
    assert len(fantasy) == 2
    assert all(card['stat'] == 'Fantasy Score' for card in fantasy)
    assert client.get('/v1/plays?stat=bad').status_code == 400
    store.records['board_run']['2026-12-19']['import_complete'] = False
    previous = client.get('/v1/plays?limit=1')
    assert previous.status_code == 200
    assert previous.json()['meta']['preparation_complete'] is False
    assert previous.json()['data'] == first.json()['data']
    assert client.get('/v1/combos').json()['error']['code'] == 'no_snapshot'


def test_settings_panels_and_tools_remain_read_only(monkeypatch):
    store, client = frozen_api(monkeypatch)
    import copy

    original = copy.deepcopy(store.records)
    config = client.get('/v1/settings').json()['data']
    monkeypatch.setenv('TURSO_READ_ONLY_TOKEN', 'test-token-unused-by-frozen-store')
    assert client.get('/v1/settings').json()['data'] == config
    assert client.get('/v1/meta').json()['data']['versions']['config'] == config['versions']['config']
    panels = client.get('/v1/settings/panels').json()['data']
    assert len(panels) == 10
    for panel in panels:
        response = client.get(f"/v1/settings/panels/{panel['id']}")
        assert response.status_code == 200, (panel, response.text)
    assert client.get('/v1/settings/panels/nope').status_code == 404
    for _ in range(10):
        result = client.post('/v1/settings/tools/grading-audits', json={'input': {'scope': 'standard'}})
        assert result.status_code == 200
        assert result.headers['Cache-Control'] == 'no-store'
    limited = client.post('/v1/settings/tools/grading-audits', json={'input': {}})
    assert limited.status_code == 429
    assert limited.headers['Retry-After']
    assert client.post('/v1/settings/tools/manual-import', json={'input': {}}).status_code == 404
    assert store.records == original
