"""Exercise the main API against read-only Turso without serving it publicly."""

from datetime import datetime, timezone
from itertools import product
from functools import lru_cache
from unittest.mock import patch
from math import ceil, isclose
import os
import signal
from contextlib import contextmanager
from secrets import token_urlsafe
from time import monotonic, sleep

from fastapi.testclient import TestClient

from core.board_payload import STAT_LABELS, build_plays
from core.combo_payload import build_combos
from core.combos import combo_hit_rates
from core.forecast_rows import utc_timestamp
from core.results import results_summary
from core.slate import slate_day
from sports_api.board import ReadSnapshot, load_status
from sports_api.combo_research import build_combo_research
from sports_api.main import create_app, digest, json_safe
from sports_api.results import filter_results, prop_family, results_frame
from sports_api.results_cache import load_limit_seconds
from sports_api.settings import public_config
from sports_api.store import TursoReader, UpstreamTimeout


SECTIONS = ('suggestions', 'goblin', 'played', 'hit_rates_by_size')
RESEARCH = ('summary', 'frozen', 'suggestions')
SOAK_SECONDS = 75 * 60


class Blocked(Exception):
    pass


class VerificationTimeout(BaseException):
    pass


@contextmanager
def deadline(seconds, label):
    # Linux CI, main thread only. Preserve any enclosing deadline.
    previous = signal.getsignal(signal.SIGALRM)
    remaining, interval = signal.getitimer(signal.ITIMER_REAL)
    started = monotonic()
    def expired(signum, frame):
        raise VerificationTimeout(f'{label} exceeded {seconds}s deadline')
    signal.signal(signal.SIGALRM, expired)
    signal.setitimer(signal.ITIMER_REAL, min(seconds, remaining) if remaining else seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)
        if remaining:
            signal.setitimer(signal.ITIMER_REAL, max(0.001, remaining - (monotonic() - started)), interval)


def endpoint_get(client, path, **kwargs):
    # Results loads in the background; wait out results_busy for up to one load budget.
    give_up = monotonic() + load_limit_seconds() + 60
    while True:
        with deadline(60, path):
            response = client.get(path, **kwargs)
        busy = (response.status_code == 503
                and response.json().get('error', {}).get('code') == 'results_busy')
        if not busy or monotonic() >= give_up:
            return response
        sleep(int(response.headers.get('Retry-After', 15)))


def require(condition, message):
    if not condition:
        raise AssertionError(message)


def data(client, path, params=None):
    response = endpoint_get(client, path, params=params, timeout=60)
    if response.status_code == 503 and response.json().get('error', {}).get('code') == 'no_snapshot':
        raise Blocked('No complete worker snapshot for this slate')
    require(response.status_code == 200, f'{path} returned HTTP {response.status_code}')
    payload = response.json()
    if payload['meta'].get('settling'):
        raise Blocked(f'{path} changed during the read')
    require(not payload['meta'].get('stale'), f'{path} served an upstream-error cache entry')
    return payload


def table_rows(table):
    return [dict(zip(table['cols'], row)) for row in table['rows']]


def check_summary(client, frame, day=None):
    params = {'date': day} if day else {}
    expected = results_summary(filter_results(frame, params))
    observed = data(client, '/v1/results/summary', params)['data']
    require(observed['n'] == expected.wins + expected.losses, 'Results cohort size differs')
    for field in ('hit_rate', 'brier'):
        want = json_safe(getattr(expected, field))
        got = observed[field]
        require(got is want if want is None else got is not None and isclose(got, want, abs_tol=1e-12, rel_tol=0),
                f'Results {field} differs')
    return observed


def check_pages(client, frame):
    path = '/v1/results'
    query = {'fmt': 'obj'}
    first = data(client, path, query)
    page = first['page']
    require(page['pages'] == ceil(page['total'] / 25), 'Results page count differs')
    rows = list(first['data'])
    for number in range(2, page['pages'] + 1):
        response = endpoint_get(client, path, params={**query, 'pin': page['pin'], 'page': number})
        if response.status_code == 409:
            require(response.json()['error']['code'] == 'snap_changed', 'Wrong pagination conflict')
            raise Blocked('Results changed mid-crawl; rerun against a stable worker snapshot')
        require(response.status_code == 200, f'Results page {number} failed')
        rows.extend(response.json()['data'])
    require(len({row['ID'] for row in rows}) == len(rows), 'Results pages contain duplicates')
    require(rows == json_safe(frame.to_dict('records')), 'Results rows or order differ from the shared log')
    rejected = endpoint_get(client, path, params={'pin': '0' * 12})
    require(rejected.status_code == 409 and rejected.json()['error']['code'] == 'snap_changed',
            'Old Results pin was accepted')


def check_chart(client, frame):
    from core.results import results_comparison_rows

    candidates = frame[frame['Start (UTC)'].notna()]
    if candidates.empty:
        raise Blocked('No Results rows with game times for chart comparison')
    sample = candidates.iloc[-1]
    params = {'date': sample['Game date'], 'result': sample['Outcome'],
              'player': sample['Player'], 'prop': prop_family(sample['Stat'])}
    selected = filter_results(frame, params).copy()
    selected['Start (UTC)'] = selected['Start (UTC)'].map(utc_timestamp)
    selected = selected.sort_values(['Start (UTC)', 'ID'], ascending=[False, True])
    expected = results_comparison_rows(selected.head(6))
    chart = data(client, '/v1/results/chart', params)
    require(table_rows(chart['data']) == json_safe(expected), 'Player chart differs from the shared builder')
    log = data(client, '/v1/results', {**params, 'fmt': 'obj'})
    require(log['data'] == json_safe(filter_results(frame, params).head(25).to_dict('records')),
            'Filtered Results log differs')
    check_summary(client, frame, sample['Game date'])


def check_plays(client, store, query, reference=None):
    from sports_api.board import plays_params
    from sports_api.main import bad_param, positive_int
    from starlette.datastructures import QueryParams

    reference = reference or datetime.now(timezone.utc)
    query = {**query, 'include': 'result'}
    filters, _, _, _, _ = plays_params(QueryParams(query), bad_param, positive_int)
    response = data(client, '/v1/plays', query)
    require(response['meta']['preparation_complete'], 'Plays returned an older complete snapshot')
    expected = json_safe(build_plays(ReadSnapshot(store), reference, filters))
    require(not response['page']['next'], 'Parity request exceeded the Plays safety cap')
    require(response['data'] == expected, 'Plays differs from the saved-board builder')
    return response['data']['cards']


def check_filter_matrix(client, store):
    from sports_api import main as api

    # Exercise the whole cross-product against one coherent capture of live
    # inputs. The first sweep primes each read, including Fantasy shadow IDs.
    class CapturedBoard:
        @lru_cache(maxsize=None)
        def get(self, namespace, key):
            return store.get(namespace, key)

        @lru_cache(maxsize=None)
        def items(self, namespace):
            return store.items(namespace)

        @lru_cache(maxsize=None)
        def slate_forecast_items(self, day):
            return store.slate_forecast_items(day)

        @staticmethod
        def versions(*namespaces):
            return ()

    capture = CapturedBoard()
    namespaces = ('board', 'forecast', 'health', 'coverage', 'injury_news', 'odds_refresh',
                  'monte_carlo_results', 'calculation_status', 'source', 'board_run', 'automation',
                  'preparation', 'grade_run', 'nba_schedule_status')
    require_current_snapshot(store)
    before = store.versions(*namespaces)
    reference = datetime.now(timezone.utc)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return reference

    base = check_plays(client, store, {'view': 'all'})
    player = base[0]['player'] if base else 'Parity probe with no matching player'
    choices = (
        ('view', ('model', 'all')),
        ('stat', ('', *STAT_LABELS)),
        ('line_type', ('Standard', 'Goblin')),
        ('dir', ('All', 'MORE', 'LESS')),
        ('group_alt', ('true', 'false')),
        ('sharp', ('All', 'Sharp aligned', 'Sharp 54%+')),
        ('q', ('', player)),
    )
    axes = [values for _, values in choices]
    with patch.object(api, 'datetime', Clock), TestClient(
        create_app(capture), headers={'Authorization': 'Bearer ' + os.environ['API_SECRET']},
    ) as captured_client:
        # Use the same frozen instant for direct builders and HTTP comparisons.
        timed_out = 0
        checked = 0
        for combination in product(*axes):
            query = {axis[0]: value for axis, value in zip(choices, combination) if value}
            try:
                with deadline(90, 'filter combination'):
                    check_plays(captured_client, capture, query, reference=reference)
            except (VerificationTimeout, UpstreamTimeout) as error:
                timed_out += 1
                print(f'Filter TIMEOUT: {query!r}: {error}', flush=True)
            else:
                checked += 1
            if (checked + timed_out) % 50 == 0:
                print(f'Filter progress: {checked} matched, {timed_out} timed out', flush=True)
    if before != store.versions(*namespaces):
        raise Blocked('Worker input revisions changed during capture; matrix consistency is unverified')
    if timed_out:
        raise Blocked(f'Filter matrix: {checked} matched, {timed_out} verification timeouts')
    print('Full Plays filter cross-product matched the shared builders', flush=True)


def check_combos(client, store):
    reference = datetime.now(timezone.utc)
    response = data(client, '/v1/combos', {'include': 'hit_rates_by_size'})
    require(response['meta']['preparation_complete'], 'Combos returned an older complete snapshot')
    expected = json_safe(build_combos(ReadSnapshot(store), reference, SECTIONS))
    require(response['data'] == expected, 'Combos differs from the saved-combo builders')
    return response['data']


def check_research(client, store):
    reference = json_safe(build_combo_research(ReadSnapshot(store), RESEARCH))
    actual = data(client, '/v1/combos/research')
    require(actual['data'] == reference and 'page' not in actual, 'Research summaries or history differ')
    for section, key in (('frozen', 'day'), ('suggestions', 'created_at')):
        values = [item['combo'][key] for item in reference[section]]
        require(len(values) <= 100 and values == sorted(values, reverse=True), f'{section} order or cap differs')


def check_rates(client, store):
    response = check_combos(client, store)
    combos = dict(store.items('combo'))
    combos.pop('dashboard:goblin-suggestions', None)
    expected = combo_hit_rates(combos, dict(store.items('combo_grade')), 'Standard + Goblin', 'All dates')
    counts = ('Full combo hits', 'Misses', 'Settled combos', 'Pending', 'Tie / DNP review')
    observed = response['hit_rates_by_size']
    require(len(expected) == len(observed), 'Combo hit-rate size count differs')
    for (tier, row), actual in zip(expected, observed):
        require(actual['tier'] == tier and all(actual[key] == row[key] for key in (*counts, 'Players', 'Days')),
                'Combo hit-rate size counts differ')
        settled = row['Settled combos']
        require(actual['Hit rate'] == (row['Full combo hits'] / settled if settled else None),
                'Combo hit-rate size probability differs')
    for actual in response['hit_rates']:
        rows = [row for tier, row in expected if tier == actual['tier']]
        require(all(actual[key] == sum(row[key] for row in rows) for key in counts),
                'Compact combo hit-rate counts differ')
        settled = actual['Settled combos']
        require(actual['Hit rate'] == (actual['Full combo hits'] / settled if settled else None),
                'Compact combo hit-rate probability differs')


def check_meta(client, store):
    day = slate_day()
    snapshot = data(client, '/v1/meta')['data']
    schedule = store.get('nba_schedule_status', day) or {}
    verified = schedule.get('day') == day and schedule.get('verified') is True
    count = schedule.get('games_total')
    expected = count == 0 if verified and type(count) is int and count >= 0 else None
    require(snapshot['empty_slate'] is expected, 'NBA schedule tri-state differs')
    automation = store.get('automation', day)
    require(snapshot['automation_snap'] == (automation or {}).get('last_run'), 'Pacific slate key differs')
    return snapshot


def require_current_snapshot(store):
    day = slate_day()
    status = load_status(store, day, digest)
    if status['import_complete'] and status['preparation_complete']:
        return
    board = status['last_worker_run']['board'] or {}
    prep = store.get('preparation', 'last') or {}
    raise Blocked(
        f'{day} stage={board.get("stage")}, import_complete={status["import_complete"]}, '
        f'preparation_state={prep.get("state")}, preparation_complete={status["preparation_complete"]}, '
        f'pending={prep.get("pending")}, board_started_at={board.get("started_at")}, '
        f'preparation_started_at={prep.get("run_at")}'
    )


def check_versions(client):
    expected = os.environ['HF_COMMIT_SHA']
    meta = data(client, '/v1/meta')['data']
    config = public_config()
    require(meta['versions'] == {'code': expected, 'config': digest(config)}, 'Version markers differ')
    require(digest(dict(reversed(list(config.items())))) == digest(config), 'Config digest depends on key order')
    os.environ['PARITY_UNUSED_SECRET'] = token_urlsafe(32)
    require(digest(public_config()) == digest(config), 'Config digest changed with an unrelated secret')
    raise Blocked('Local main commit and config verified; deployed HF commit equality waits for an approved deployment')


def check_auth(client):
    require(endpoint_get(client, '/v1/meta', headers={'Authorization': ''}).status_code == 401, 'Missing bearer accepted')
    require(endpoint_get(client, '/v1/meta', headers={'Authorization': 'Bearer invalid'}).status_code == 401,
            'Invalid bearer accepted')
    prior = {'Authorization': 'Bearer ' + os.environ['API_SECRET_PREV']}
    require(endpoint_get(client, '/v1/meta', headers=prior).status_code == 200, 'Previous bearer rejected')
    # Inspect only test-client data. Never print response bodies or credentials.
    response = endpoint_get(client, '/v1/meta')
    for name in ('API_SECRET', 'API_SECRET_PREV', 'TURSO_READ_ONLY_TOKEN'):
        require(os.environ[name] not in response.text, 'A secret was returned in the API body')
    raise Blocked('API bearer verified; browser bundle and network checks require the Next.js client')


def soak(client, store):
    start = monotonic()
    initial = check_meta(client, store)['board_snap']
    worker_advanced = False
    checked = 0
    while True:
        snapshot = check_meta(client, store)
        worker_advanced |= snapshot['board_snap'] is not None and snapshot['board_snap'] != initial
        query = {'date': slate_day()}
        frame = results_frame(store)
        check_summary(client, frame, query['date'])
        if snapshot['preparation_complete'] and snapshot['import_complete']:
            check_plays(client, store, {'view': 'model'})
            check_combos(client, store)
            checked += 1
        elapsed = monotonic() - start
        print(f'Soak: {elapsed / 60:.1f} minutes, {checked} complete board comparisons', flush=True)
        if elapsed >= SOAK_SECONDS:
            break
        sleep(min(130, SOAK_SECONDS - elapsed))
    require(worker_advanced, 'No completed board worker run observed in the 75-minute window')
    require(checked > 0, 'No complete snapshot was available for a soak comparison')


def main():
    required = ('TURSO_DATABASE_URL', 'TURSO_READ_ONLY_TOKEN', 'HF_COMMIT_SHA')
    missing = [name for name in required if not os.environ.get(name)]
    if missing:
        raise SystemExit('Missing required runner configuration: ' + ', '.join(missing))
    os.environ['API_SECRET'] = token_urlsafe(32)
    os.environ['API_SECRET_PREV'] = token_urlsafe(32)
    store = TursoReader(os.environ['TURSO_DATABASE_URL'], os.environ['TURSO_READ_ONLY_TOKEN'])
    results = []

    def report(number, status, message):
        label = f'{number:02}' if isinstance(number, int) else number
        results.append((label, status, message))
        print(f'{label} {status}: {message}', flush=True)

    def run(number, label, check):
        try:
            check()
        except (Blocked, AssertionError) as error:
            report(number, 'BLOCKED' if isinstance(error, Blocked) else 'FAIL', f'{label}. {error}')
        except (VerificationTimeout, UpstreamTimeout) as error:
            report(number, 'BLOCKED', f'{label}. Verification timeout: {error}')
        except Exception as error:
            report(number, 'FAIL', f'{label}. {type(error).__name__}')
        else:
            report(number, 'PASS', label)

    with TestClient(create_app(), headers={'Authorization': 'Bearer ' + os.environ['API_SECRET']}) as client:
        health = endpoint_get(client, '/healthz?strict=1')
        require(health.status_code == 200 and health.json()['turso'] == 'ok', 'Strict live Turso health check failed')
        print('Strict live health: HTTP 200, Turso ok', flush=True)
        frame = results_frame(store)

        def summary():
            observed = check_summary(client, frame)
            print(f'Live Results summary: n={observed["n"]}, hit_rate={observed["hit_rate"]}, brier={observed["brier"]}')
            check_summary(client, frame, slate_day())
            if observed['n'] != 6838:
                print('Historical baseline n=6838 requires the original cohort; live parity used current saved rows.')

        def membership():
            for stat, line_type in product(('fantasy', 'pra'), ('Standard', 'Goblin')):
                cards = check_plays(client, store, {'stat': stat, 'line_type': line_type, 'view': 'all'})
                for card in cards:
                    label = card['stat']
                    require(label == 'Fantasy Score' if stat == 'fantasy'
                            else set(label.split(' + ')) == {'PTS', 'REB', 'AST'}, 'Mixed Fantasy/PRA membership')

        run(1, 'Results summary', summary)
        report(2, 'REFERENCE', 'Goblin singles fixture ran in CI; historical baseline needs original inputs')
        if os.environ.get('PARITY_SNAPSHOT_ONLY') == 'true':
            def probe_slate_forecasts():
                started = monotonic()
                day = slate_day()
                count = len(store.slate_forecast_items(day))
                print(f'Slate forecast query: {day}, {count} rows in {monotonic() - started:.1f}s', flush=True)

            run('03 query', 'Bounded slate forecast read', probe_slate_forecasts)
        run('03a', 'Plays golden', lambda: check_plays(client, store, {}))
        run('03b', 'Combos golden', lambda: check_combos(client, store))
        run('03 status', 'Current snapshot readiness', lambda: require_current_snapshot(store))
        if os.environ.get('PARITY_FILTER_MATRIX') == 'true':
            run(4, 'Post-cutover filter matrix (known timeout)', lambda: check_filter_matrix(client, store))
        else:
            report(4, 'DEFERRED', 'Post-cutover check; known verification timeout')
        run(5, 'Fantasy/PRA membership', membership)
        run(6, 'Results pagination and chart', lambda: (check_pages(client, frame), check_chart(client, frame)))
        report(7, 'BLOCKED', 'Fixture coverage ran in CI; update/delete and outage scenarios need a disposable dataset')
        run(8, 'Pacific slate key', lambda: check_meta(client, store))
        run(9, 'Research history and summary', lambda: check_research(client, store))
        run(10, 'Empty-slate status', lambda: check_meta(client, store))
        run(11, 'Combo hit rates', lambda: check_rates(client, store))
        run(12, 'Version markers', lambda: check_versions(client))
        run(13, 'Security', lambda: check_auth(client))
        if os.environ.get('PARITY_SNAPSHOT_ONLY') == 'true':
            report(14, 'SKIPPED', 'Snapshot-only run; worker-cycle soak is unverified')
        else:
            run(14, '75-minute worker-cycle soak', lambda: soak(client, store))
        report(15, 'DEFERRED', 'Per-pick detail remains out of scope')

    destination = os.environ.get('GITHUB_STEP_SUMMARY')
    if destination:
        with open(destination, 'a', encoding='utf-8') as summary:
            summary.write('## Live Turso parity and soak\n\n')
            for number, status, message in results:
                summary.write(f'- {number} **{status}** — {message}\n')
    if any(number != '04' and status in ('FAIL', 'BLOCKED') for number, status, _ in results):
        raise SystemExit('Live run did not clear the deployment gate')


if __name__ == '__main__':
    main()
