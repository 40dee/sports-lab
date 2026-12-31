import json
import logging
import os
from pathlib import Path
import resource
import sqlite3
import subprocess
import sys
from datetime import date, timedelta
from threading import Event
from time import monotonic

import pytest

pytest.importorskip("fastapi")
pytest.importorskip("httpx")

from fastapi.testclient import TestClient

from sports_api import results_cache
from sports_api.main import create_app, digest, json_safe
from sports_api.results import build_results
from sports_api.results_cache import ResultsCache
from sports_api.store import TursoReader, UpstreamTimeout, UpstreamUnavailable


DAY = '2026-12-30'


class SQLiteReader(TursoReader):
    def __init__(self, path):
        self.path = path
        self.data_pages = 0
        self.block = None
        self.expire = False
        self.slow = 0

    def _select(self, sql, args=(), *, timeout=5, operation=None, session=None, deadline=None):
        if deadline is not None:
            assert 0 < timeout <= 10
            assert timeout <= max(0, deadline - monotonic()) + .015
        if operation == 'Results data page':
            self.data_pages += 1
            if self.block:
                entered, release = self.block
                entered.set()
                assert release.wait(5)
            if self.expire:
                raise UpstreamTimeout('simulated transport deadline')
            if self.slow:
                self.slow -= 1
                raise UpstreamTimeout('simulated slow page')
        with sqlite3.connect(self.path) as db:
            return db.execute(sql, args).fetchall()

    def write(self, namespace, key, payload, updated):
        with sqlite3.connect(self.path) as db:
            if payload is None:
                db.execute('DELETE FROM sports_records WHERE namespace=? AND key=?', (namespace, key))
            else:
                db.execute('INSERT OR REPLACE INTO sports_records VALUES (?,?,?,?)',
                           (namespace, key, json.dumps(payload), updated))


def fixture(path, count=3):
    with sqlite3.connect(path) as db:
        db.execute('CREATE TABLE sports_records(namespace TEXT, key TEXT, payload TEXT, updated TEXT, '
                   'PRIMARY KEY(namespace, key))')
        for i in range(count):
            day = date.fromisoformat(DAY) - timedelta(days=i % 10 if count > 10 else 0)
            game = i // 2 if count > 10 else i
            forecast = {
                'card': {'Fixture ID': str(game), 'Player': f'Player {game}', 'Game': 'Home vs Away',
                         'Stat': 'Points', 'Platform': 'prizepicks', 'Period': 'result',
                         'Line': 20.5, 'Line Type': 'Standard', 'Start (UTC)': f'{day}T22:00:00Z',
                         'Available Sides': ['MORE', 'LESS']},
                'created_at': f'{day}T19:00:00Z', 'event_id': str(i),
                'snapshot': {'unused': 'x' * 24_000},
                'result': {'direction': 'MORE', 'projection': 21.5, 'selection_allowed': True,
                           'estimated_hit_probability': .60, 'market': {'books': [{'name': 'book'}]},
                           'analytical_forecast': {'projection': 20.9}, 'unused': 'x' * 4_000},
            }
            db.execute('INSERT INTO sports_records VALUES (?,?,?,?)',
                       ('forecast', f'{i:06}', json.dumps(forecast), f'forecast-{i:06}'))
            if i:
                grade = {'status': 'FINAL', 'outcome': 'WIN' if i % 2 else 'LOSS',
                         'actual': 24 if i % 2 else 19, 'unused': 'x' * 4_000}
                db.execute('INSERT INTO sports_records VALUES (?,?,?,?)',
                           ('grade', f'{i:06}', json.dumps(grade), f'grade-{i:06}'))
    return SQLiteReader(path)


def client(store):
    return TestClient(create_app(store), headers={'Authorization': 'Bearer results-test'})


def loaded(api, url):
    """Request, wait for the background job, then request the saved result."""
    api.get(url)
    api.app.state.results_cache.join(10)
    response = api.get(url)
    api.app.state.results_cache.join(10)
    return response


@pytest.fixture(autouse=True)
def secret(monkeypatch):
    monkeypatch.setenv('API_SECRET', 'results-test')


def assert_busy(response):
    assert response.status_code == 503
    assert response.headers['Retry-After'] == '15'
    assert response.json()['error']['code'] == 'results_busy'


def test_first_load_is_busy_at_once_and_shared(tmp_path):
    store = fixture(tmp_path / 'busy.db')
    entered, release = Event(), Event()
    store.block = (entered, release)
    api = client(store)
    try:
        started = monotonic()
        assert_busy(api.get(f'/v1/results?date={DAY}'))
        assert entered.wait(5)
        assert_busy(api.get(f'/v1/results/summary?date={DAY}'))
        assert_busy(api.get('/v1/results?date=2026-12-29'))
        assert monotonic() - started < 4  # The load is still blocked.
    finally:
        release.set()
    api.app.state.results_cache.join(10)
    assert api.get(f'/v1/results?date={DAY}').status_code == 200
    assert api.get(f'/v1/results/summary?date={DAY}').status_code == 200
    assert store.data_pages == 1


def test_saved_results_served_while_refresh_runs(tmp_path, monkeypatch):
    store = fixture(tmp_path / 'refresh.db')
    api = client(store)
    url = f'/v1/results?date={DAY}&fmt=obj'
    saved = loaded(api, url).json()
    store.write('grade', '000000', {'status': 'FINAL', 'outcome': 'WIN', 'actual': 24}, 'new')
    entered, release = Event(), Event()
    store.block = (entered, release)
    monkeypatch.setattr(results_cache, 'REFRESH_SECONDS', 0)
    try:
        assert api.get(url).json()['data'] == saved['data']
        assert entered.wait(5)
        during = api.get(url).json()
        assert during['data'] == saved['data'] and during['meta']['settling'] is True
    finally:
        release.set()
    api.app.state.results_cache.join(10)
    assert api.get(url).json()['data'] != saved['data']


def test_slow_page_is_retried_once(tmp_path):
    store = fixture(tmp_path / 'retry.db')
    store.slow = 1
    assert loaded(client(store), '/v1/results').status_code == 200
    assert store.data_pages == 2


def test_second_slow_attempt_fails_then_can_be_retried(tmp_path):
    store = fixture(tmp_path / 'slow.db')
    store.slow = 2
    api = client(store)
    response = loaded(api, '/v1/results')
    assert response.status_code == 504
    assert response.json()['error']['code'] == 'timeout'
    assert store.data_pages == 2
    api.app.state.results_cache._failures.clear()
    assert loaded(api, '/v1/results').status_code == 200


def test_load_limit_logs_pages_completed(tmp_path, monkeypatch, caplog):
    store = fixture(tmp_path / 'limit.db', 201)
    monkeypatch.setenv('RESULTS_LOAD_LIMIT_SECONDS', '5')
    clock = [monotonic()]
    monkeypatch.setattr(results_cache, 'monotonic', lambda: clock[0])
    original = results_cache.parse_page

    def reduce_page(page):
        reduced = original(page)
        clock[0] += 10
        return reduced

    monkeypatch.setattr(results_cache, 'parse_page', reduce_page)
    api = client(store)
    with caplog.at_level(logging.INFO, logger='uvicorn.error'):
        assert_busy(api.get('/v1/results'))
        api.app.state.results_cache.join(10)
    assert 'results_load_limit' in caplog.text
    assert 'data_pages_completed=1 revision_pages_completed=0' in caplog.text
    assert api.get('/v1/results').status_code == 504


@pytest.mark.parametrize('value, expected', (
    ('', 300), ('120', 120), ('0', 300), ('-1', 300), ('inf', 300), ('soon', 300)))
def test_load_limit_is_configurable(monkeypatch, value, expected):
    monkeypatch.setenv('RESULTS_LOAD_LIMIT_SECONDS', value)
    assert ResultsCache().load_limit == expected


@pytest.mark.parametrize('failure', (UpstreamTimeout, UpstreamUnavailable))
def test_saved_results_served_stale_when_turso_fails(tmp_path, monkeypatch, failure):
    store = fixture(tmp_path / 'stale.db')
    api = client(store)
    url = f'/v1/results?date={DAY}'
    saved = loaded(api, url).json()

    def fail(*args, **kwargs):
        raise failure('simulated Turso failure')

    monkeypatch.setattr(store, 'results_pages', fail)
    monkeypatch.setattr(results_cache, 'REFRESH_SECONDS', 0)
    api.get(url)
    api.app.state.results_cache.join(10)
    response = api.get(url)
    api.app.state.results_cache.join(10)
    assert response.status_code == 200
    assert response.json()['meta']['stale'] is True
    assert response.json()['data'] == saved['data']
    assert response.json()['page']['pin'] == saved['page']['pin']


def test_revision_tracks_new_changed_deleted_and_missing_grade(tmp_path, monkeypatch):
    monkeypatch.setattr(results_cache, 'REFRESH_SECONDS', 0)
    store = fixture(tmp_path / 'revisions.db')
    api = client(store)

    def read():
        response = loaded(api, f'/v1/results?date={DAY}&fmt=obj')
        assert response.status_code == 200
        return response.json()

    baseline = read()
    assert baseline['data'][0]['Outcome'] == 'PENDING'
    expected = build_results(store, 'log', {'date': DAY})
    assert baseline['data'] == json_safe(expected['rows'])
    assert baseline['page']['pin'] == digest(expected)
    assert read()['page']['pin'] == baseline['page']['pin'] and store.data_pages == 1

    # A newly present grade or change with an old stamp must invalidate the cache.
    for key, changes, stamp in (
        ('000000', {'status': 'FINAL', 'outcome': 'WIN', 'actual': 24}, 'a'),
        ('000001', {'status': 'FINAL', 'outcome': 'LOSS', 'actual': 18}, 'b'),
        ('000000', None, 'c'),
    ):
        old = baseline
        store.write('grade', key, changes, stamp)
        baseline = read()
        assert baseline['page']['pin'] != old['page']['pin']
        assert baseline['data'] == json_safe(build_results(store, 'log', {'date': DAY})['rows'])

    forecast = store.get('forecast', '000001')
    forecast['event_id'] = 'new'
    forecast['card']['Player'] = 'New player'
    store.write('forecast', '999999', forecast, 'a')
    assert read()['page']['total'] == 4
    store.write('forecast', '999999', None, 'b')
    assert read()['page']['total'] == 3
    assert api.get(f'/v1/results/summary?date={DAY}&result=WIN').status_code == 400


def test_memory_on_large_fixture(tmp_path):
    results = []
    for scope in ('date', 'all'):
        run = subprocess.run(
            [sys.executable, __file__, scope, str(tmp_path / f'{scope}.db')],
            check=True, capture_output=True, text=True, timeout=45,
            env=dict(os.environ, PYTHONPATH=str(Path(__file__).resolve().parents[1])),
        )
        measurements = json.loads(run.stdout)
        assert measurements['peak_mib'] < 384
        assert measurements['cold_seconds'] < 45
        results.append(measurements)
    assert [item['rows'] for item in results] == [720, 7200]
    print(json.dumps(results))


if __name__ == '__main__':
    os.environ['API_SECRET'] = 'results-test'
    scope, path = sys.argv[1:]
    store = fixture(path, 7200)
    api = client(store)
    query = f'?date={DAY}' if scope == 'date' else ''
    started = monotonic()
    assert api.get('/v1/results' + query).status_code == 503
    api.app.state.results_cache.join(40)
    response = api.get('/v1/results' + query)
    elapsed = monotonic() - started
    assert response.status_code == 200, response.text
    assert len(response.json()['data']['rows']) == 25
    assert api.get('/v1/results/summary' + query).status_code == 200
    assert store.data_pages == 37  # The summary shares the compact cached snapshot.
    # Linux ru_maxrss can inherit the pytest parent's pre-exec high-water mark.
    status = Path('/proc/self/status')
    if status.exists():
        peak_kib = int(next(line.split()[1] for line in status.read_text().splitlines()
                            if line.startswith('VmHWM:')))
    else:
        peak_kib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    print(json.dumps({'scope': scope, 'cold_seconds': round(elapsed, 3),
                      'peak_mib': round(peak_kib / 1024, 1),
                      'rows': response.json()['page']['total']}))


def test_repeat_requests_reuse_built_values_without_changing_them(tmp_path):
    path = tmp_path / 'data.db'
    fixture(path, 30)
    api = client(SQLiteReader(path))
    for url in ('/v1/results/summary', '/v1/results?fmt=obj&page_size=10',
                '/v1/results?fmt=obj&page_size=10&page=2', f'/v1/results?date={DAY}'):
        first, again = loaded(api, url), loaded(api, url)
        assert first.status_code == again.status_code == 200
        for part in ('data', 'page'):
            assert first.json().get(part) == again.json().get(part)
        assert first.headers['ETag'] == again.headers['ETag']


def test_first_request_after_load_reuses_values_built_in_background(tmp_path, caplog):
    path = tmp_path / 'data.db'
    fixture(path, 30)
    api = client(SQLiteReader(path))
    with caplog.at_level(logging.INFO, logger='uvicorn.error'):
        assert loaded(api, '/v1/results/summary').status_code == 200
        assert loaded(api, '/v1/results?fmt=obj').status_code == 200
    views = [json.loads(r.getMessage()) for r in caplog.records if r.getMessage().startswith('{')]
    used = [v['view'] for v in views if 'view' in v]
    assert used and set(used) == {'reused'}
    assert 'results_precompute_done' in caplog.text


def test_precompute_failure_still_saves_results(tmp_path, monkeypatch, caplog):
    path = tmp_path / 'data.db'
    fixture(path, 30)
    api = client(SQLiteReader(path))

    def fail(*args):
        raise ValueError

    monkeypatch.setattr(results_cache, 'precompute', fail)
    with caplog.at_level(logging.INFO, logger='uvicorn.error'):
        assert loaded(api, '/v1/results/summary').status_code == 200
    assert 'results_precompute_failed' in caplog.text


def test_single_date_uses_loaded_results_and_matches_the_full_builder(tmp_path):
    path = tmp_path / 'data.db'
    fixture(path, 30)
    store = SQLiteReader(path)
    api = client(store)
    assert loaded(api, '/v1/results/summary').status_code == 200
    pages = store.data_pages
    response = api.get(f'/v1/results?date={DAY}&fmt=obj&page_size=100')
    assert response.status_code == 200
    assert store.data_pages == pages
    expected = json_safe(build_results(store, 'log', {'date': DAY, 'fmt': 'obj'})['rows'])
    assert response.json()['data'] == expected[:100]


def test_dashboard_and_newest_order(tmp_path):
    path = tmp_path / 'data.db'
    fixture(path, 30)
    api = client(SQLiteReader(path))
    board = loaded(api, '/v1/results/dashboard').json()['data']
    one = loaded(api, f'/v1/results/dashboard?date={DAY}').json()['data']
    assert board['dates'] == one['dates'] and len(board['dates']) > 1
    assert [d['date'] for d in one['daily']] == [DAY]
    newest = loaded(api, '/v1/results?fmt=obj&sort=newest&page_size=100').json()
    starts = [r['Start (UTC)'] for r in newest['data']]
    assert starts == sorted(starts, reverse=True)
    default = loaded(api, '/v1/results?fmt=obj&page_size=100').json()
    assert sorted(r['ID'] for r in default['data']) == sorted(r['ID'] for r in newest['data'])
    assert default['page']['pin'] != newest['page']['pin']
    assert api.get('/v1/results?sort=oldest').status_code == 400
