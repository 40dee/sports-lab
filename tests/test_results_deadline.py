import json
import os
from pathlib import Path
import resource
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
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

    def _select(self, sql, args=(), *, timeout=5, operation=None, session=None, deadline=None):
        if deadline is not None:
            assert 0 < timeout <= 5
            assert timeout <= max(0, deadline - monotonic()) + .015
        if operation == 'Results data page':
            self.data_pages += 1
            if self.block:
                entered, release = self.block
                entered.set()
                assert release.wait(5)
            if self.expire:
                raise UpstreamTimeout('simulated transport deadline')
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


def test_same_date_routes_share_load_and_other_date_gets_retry_after(tmp_path, monkeypatch):
    monkeypatch.setenv('API_SECRET', 'results-test')
    store = fixture(tmp_path / 'single-flight.db')
    entered, release, joined = Event(), Event(), Event()
    store.block = (entered, release)
    real_wait = results_cache.wait

    def observed_wait(*args, **kwargs):
        joined.set()
        return real_wait(*args, **kwargs)

    monkeypatch.setattr(results_cache, 'wait', observed_wait)
    api = client(store)
    with ThreadPoolExecutor(2) as pool:
        try:
            log = pool.submit(api.get, f'/v1/results?date={DAY}')
            assert entered.wait(5)
            summary = pool.submit(api.get, f'/v1/results/summary?date={DAY}')
            assert joined.wait(5)
            busy = api.get('/v1/results?date=2026-12-29')
            assert busy.status_code == 503
            assert busy.headers['Retry-After'] == '5'
            assert busy.json()['error']['code'] == 'results_busy'
        finally:
            release.set()
        assert log.result().status_code == summary.result().status_code == 200
    assert store.data_pages == 1


def test_deadline_and_error_release_lock(tmp_path, monkeypatch):
    monkeypatch.setenv('API_SECRET', 'results-test')
    store = fixture(tmp_path / 'deadline.db')
    api = client(store)
    store.expire = True
    response = api.get('/v1/results')
    assert response.status_code == 504
    assert response.json()['error']['code'] == 'timeout'
    store.expire = False
    assert api.get(f'/v1/results/summary?date={DAY}').status_code == 200
    cache = ResultsCache()
    with pytest.raises(UpstreamUnavailable):
        cache.get(lambda: (_ for _ in ()).throw(UpstreamUnavailable()), None, monotonic() + 2, 'test')
    with pytest.raises(UpstreamTimeout):
        cache.get(lambda: store, None, monotonic() - 1, 'expired')
    assert cache.get(lambda: store, None, monotonic() + 2, 'retry')[1] == 'miss'


@pytest.mark.parametrize('failure', (UpstreamTimeout, UpstreamUnavailable))
def test_saved_results_served_stale_when_turso_fails(tmp_path, monkeypatch, failure):
    monkeypatch.setenv('API_SECRET', 'results-test')
    store = fixture(tmp_path / 'stale.db')
    api = client(store)
    saved = api.get(f'/v1/results?date={DAY}').json()

    def fail(*args, **kwargs):
        raise failure('simulated Turso failure')

    monkeypatch.setattr(store, 'results_pages', fail)
    response = api.get(f'/v1/results?date={DAY}')
    assert response.status_code == 200
    assert response.json()['meta']['stale'] is True
    assert response.json()['data'] == saved['data']
    assert response.json()['page']['pin'] == saved['page']['pin']
    # With nothing saved for a date, the failure still surfaces.
    expected = 504 if failure is UpstreamTimeout else 503
    assert api.get('/v1/results?date=2026-12-29').status_code == expected


def test_join_timeout_does_not_release_leaders_slot(tmp_path):
    store = fixture(tmp_path / 'join-deadline.db')
    cache = ResultsCache()
    entered, release = Event(), Event()
    store.block = (entered, release)
    with ThreadPoolExecutor(1) as pool:
        leader = pool.submit(cache.get, lambda: store, DAY, monotonic() + 5, 'leader')
        try:
            assert entered.wait(2)
            with pytest.raises(UpstreamTimeout):
                cache.get(lambda: store, DAY, monotonic() + .01, 'waiter')
            with pytest.raises(results_cache.ResultsBusy):
                cache.get(lambda: store, None, monotonic() + 2, 'other')
        finally:
            release.set()
        assert leader.result()[1] == 'miss'


def test_deadline_checked_between_pages(tmp_path, monkeypatch):
    store = fixture(tmp_path / 'pages.db', 201)
    clock = [monotonic()]
    deadline = clock[0] + 5
    monkeypatch.setattr(results_cache, 'monotonic', lambda: clock[0])
    original = results_cache.parse_page

    def reduce_page(page):
        reduced = original(page)
        clock[0] = deadline
        return reduced

    monkeypatch.setattr(results_cache, 'parse_page', reduce_page)
    cache = ResultsCache()
    with pytest.raises(UpstreamTimeout):
        cache.get(lambda: store, None, deadline, 'deadline')
    assert store.data_pages == 1
    monkeypatch.setattr(results_cache, 'parse_page', original)
    assert cache.get(lambda: store, DAY, monotonic() + 5, 'retry')[1] == 'miss'


def test_revision_tracks_new_changed_deleted_and_missing_grade(tmp_path, monkeypatch):
    monkeypatch.setenv('API_SECRET', 'results-test')
    store = fixture(tmp_path / 'revisions.db')
    api = client(store)

    def read():
        response = api.get(f'/v1/results?date={DAY}&fmt=obj')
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
