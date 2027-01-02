"""Phase 2 read-only HTTP API. The Streamlit process is never imported."""

import asyncio
from collections import deque
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from hmac import compare_digest
import json
import logging
from math import ceil
import os
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

import pandas as pd

from fastapi import FastAPI, Request
from starlette.concurrency import run_in_threadpool
from starlette.exceptions import HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response

from core.slate import slate_day
from core.board_payload import BoardChanged, build_plays
from core.combo_payload import build_combos
from core.step_timer import StepTimer
from sports_api.board import ReadSnapshot, combo_params, load_status, plays_params, read_params
from sports_api.combo_research import RESEARCH_NAMESPACES, RESEARCH_SECTIONS, build_combo_research
from sports_api.meta import with_ages
from sports_api.results import OUTCOMES, filter_results, game_date, table
from core.forecast_rows import utc_timestamp
from core.results import results_comparison_rows
from sports_api.results_view import build_summary, digest, json_safe, log_key, log_revision, records, remember
from sports_api.results_cache import (
    BUSY_RETRY_SECONDS, RESULTS_TIMEOUT, ResultsBusy, ResultsCache, check_deadline, memory_mib,
    monotonic as results_clock,
)
from sports_api.plays_prepared import Preparing, PreparedPlays
from sports_api.single_build import SingleBuild
from sports_api.settings import PANELS, PANEL_BY_ID, TOOLS, panel_data, settings_shell, public_config
from sports_api.store import TursoReader, UpstreamTimeout, UpstreamUnavailable



LOG = logging.getLogger('uvicorn.error')
PRIVATE = 'private, max-age=0, must-revalidate'
CHART_FIELDS = ('date', 'result', 'player', 'prop', 'fmt')
# What the Plays page asks for when no filter is chosen.
DEFAULT_PLAYS = {'view': 'model', 'line_type': 'Standard', 'dir': 'All', 'group_alt': False,
                 'stat': (), 'sharp': ('All',), 'q': ''}
PLAYS_NAMESPACES = ('board', 'forecast', 'health', 'coverage', 'injury_news', 'odds_refresh',
                    'monte_carlo_results', 'calculation_status', 'source')
PREPARING_RETRY_SECONDS = 20


def authorized(header):
    candidate = header.removeprefix('Bearer ').encode() if header.startswith('Bearer ') else b''
    current = os.getenv('API_SECRET', '').encode()
    previous = os.getenv('API_SECRET_PREV', '').encode()
    current_match = compare_digest(candidate, current) and bool(current)
    previous_match = compare_digest(candidate, previous) and bool(previous)
    return current_match | previous_match


class APIError(Exception):
    def __init__(self, status, code, message, details=None, headers=None):
        self.status = status
        self.code = code
        self.message = message
        self.details = details or {}
        self.headers = headers or {}


@dataclass
class CachedResult:
    versions: tuple
    body: dict
    rev: str
    checked: float


def bad_param(param):
    return APIError(400, 'bad_param', f'Invalid {param}.', {'param': param})


def positive_int(value, name, maximum=None):
    if not re.fullmatch(r'[1-9][0-9]{0,15}', value):
        raise bad_param(name)
    number = int(value)
    if maximum is not None and number > maximum:
        raise bad_param(name)
    return number


def result_params(query, kind):
    allowed = {
        'summary': ('date',),
        'chart': CHART_FIELDS,
        'log': (*CHART_FIELDS, 'page', 'page_size', 'pin'),
    }[kind]
    params = {}
    for name, value in query.multi_items():
        if name not in allowed or name in params or not value:
            raise bad_param(name)
        params[name] = value
    if 'date' in params:
        try:
            if params['date'] != game_date(params['date']):
                raise ValueError
        except ValueError:
            raise bad_param('date') from None
    if 'result' in params and params['result'] not in OUTCOMES:
        raise bad_param('result')
    if kind != 'summary':
        params.setdefault('fmt', 'col')
        if params['fmt'] not in ('col', 'obj'):
            raise bad_param('fmt')
    return params


def success(request, data, rev, params, page=None, *, stale=False, settling=False, extra_meta=None):
    etag = f'W/"{rev}:{digest([request.url.path, params])}"'
    headers = {'Cache-Control': 'no-store' if stale or settling else PRIVATE}
    request.state.rev = rev
    request.state.params_hash = digest(params)
    if stale:
        headers['X-Stale'] = '1'
    if not stale and not settling:
        headers['ETag'] = etag
        supplied = request.headers.get('If-None-Match', '')
        if request.method == 'GET' and any(tag.strip().removeprefix('W/') in (etag.removeprefix('W/'), '*')
               for tag in supplied.split(',')):
            return Response(status_code=304, headers=headers)
    envelope = {'meta': {'schema': 1, 'rev': rev, 'request_id': request.state.id,
                         'stale': stale, 'settling': settling}, 'data': data}
    if extra_meta:
        envelope['meta'].update(extra_meta)
    if page is not None:
        envelope['page'] = page
    return JSONResponse(json_safe(envelope), headers=headers)


def create_app(store=None, *, prepare_plays=False):
    @asynccontextmanager
    async def lifespan(_):
        if prepared is not None:
            prepared.refresh()
        yield

    prepared = None
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None, lifespan=lifespan)
    app.add_middleware(GZipMiddleware, minimum_size=0)
    data_cache = {}
    results_cache = ResultsCache()
    app.state.results_cache = results_cache
    cache_lock = Lock()
    combo_build_lock = Lock()
    plays_builds = SingleBuild()
    tool_calls = deque()
    tool_lock = Lock()
    health = {}
    status_cache = {}
    completed = {}
    health_lock = Lock()

    def reader():
        if store is not None:
            return store
        try:
            return TursoReader(os.getenv('TURSO_DATABASE_URL', ''), os.getenv('TURSO_READ_ONLY_TOKEN', ''))
        except ValueError:
            raise UpstreamUnavailable from None

    def failure(request, error):
        request.state.error_code = error.code
        return JSONResponse(
            {'error': {'code': error.code, 'message': error.message,
                       'details': error.details, 'request_id': request.state.id}},
            status_code=error.status, headers={'Cache-Control': 'no-store', **error.headers},
        )

    @app.middleware('http')
    async def request_context(request, call_next):
        supplied = request.headers.get('X-Request-Id', '')
        request.state.id = supplied if re.fullmatch(r'[A-Za-z0-9_-]{1,80}', supplied) else 'r_' + uuid4().hex
        start = monotonic()
        is_results = request.url.path in ('/v1/results', '/v1/results/summary', '/v1/results/chart')
        if is_results:
            request.state.results_deadline = results_clock() + RESULTS_TIMEOUT
            LOG.info('results_start request_id=%s endpoint=%s rss_mib=%.1f',
                     request.state.id, request.url.path, memory_mib())
        try:
            if not (request.url.path == '/healthz' and request.method == 'GET') and not authorized(request.headers.get('Authorization', '')):
                response = failure(request, APIError(401, 'unauthorized', 'Bearer authentication required.',
                                    headers={'WWW-Authenticate': 'Bearer'}))
            else:
                response = await call_next(request)
        except Exception:
            LOG.exception('API request failed %s', request.state.id)
            response = failure(request, APIError(500, 'internal', 'Internal server error.'))
        response.headers['X-Request-Id'] = request.state.id
        LOG.info('%s', json.dumps({
            'request_id': request.state.id,
            'endpoint': request.url.path,
            'params_hash': getattr(request.state, 'params_hash', None),
            'duration_ms': round((monotonic() - start) * 1000),
            'cache': getattr(request.state, 'cache', None),
            'rev': getattr(request.state, 'rev', None),
            'status': response.status_code,
            **({'rss_mib': memory_mib()} if is_results else {}),
            **({'view': request.state.view} if getattr(request.state, 'view', None) else {}),
            **({'error_code': getattr(request.state, 'error_code', None)}
               if response.status_code in (503, 504) else {}),
        }))
        return response

    @app.exception_handler(APIError)
    async def api_error(request, error):
        return failure(request, error)

    @app.exception_handler(UpstreamUnavailable)
    async def unavailable(request, error):
        return failure(request, APIError(503, 'upstream_unavailable', 'Turso is unavailable.',
                                         headers={'Retry-After': '15'}))

    @app.exception_handler(UpstreamTimeout)
    async def timeout(request, error):
        LOG.warning('Turso timeout on %s: %s', request.url.path, error)
        return failure(request, APIError(504, 'timeout', 'Turso read timed out.'))

    @app.exception_handler(HTTPException)
    async def missing(request, error):
        return failure(request, APIError(error.status_code, 'not_found', 'Route not found.'))

    @app.get('/healthz')
    def healthz(request: Request):
        with health_lock:
            if not health or monotonic() - health['checked'] >= 15:
                try:
                    reader().ping()
                    status = 'ok'
                except (UpstreamUnavailable, UpstreamTimeout):
                    status = 'degraded'
                health.update(checked=monotonic(), status=status,
                              ts=datetime.now(timezone.utc).isoformat())
            body = {'status': health['status'], 'turso': health['status'], 'ts': health['ts']}
        status_code = 503 if body['status'] == 'degraded' and request.query_params.get('strict') == '1' else 200
        return JSONResponse(body, status_code=status_code, headers={'Cache-Control': 'no-store'})

    @app.get('/v1/meta')
    def meta(request: Request):
        if request.query_params:
            raise bad_param(next(iter(request.query_params)))
        reference = datetime.now(timezone.utc)
        day = slate_day(reference)
        cached = status_cache.get(day)
        stale = False
        if cached is None or monotonic() - cached[0] >= 30:
            try:
                body = load_status(reader(), day, digest)
                cached = (monotonic(), body)
                status_cache.clear()
                status_cache[day] = cached
                request.state.cache = 'miss'
            except (UpstreamUnavailable, UpstreamTimeout):
                if cached is None:
                    raise
                stale = True
                request.state.cache = 'stale'
        else:
            request.state.cache = 'hit'
        data = with_ages(cached[1], reference)
        # The stale badge changes at the age boundary even without a worker update.
        rev = digest([cached[1], data['is_stale']])
        return success(request, data, rev, {}, stale=stale)

    def board_response(key, reference, namespaces, build):
        day = slate_day(reference)
        with cache_lock:
            saved = completed.get(key)
        for _ in range(2):
            try:
                db = reader()
                status = load_status(db, day, digest)
                if not (status['import_complete'] and status['preparation_complete']):
                    if saved is not None:
                        return saved, False, False, False
                    raise APIError(503, 'no_snapshot', 'No complete board snapshot is available.')
                stamp = getattr(db, 'change_stamp', None) or db.versions
                before = stamp(*namespaces)
                payload = json_safe(build(ReadSnapshot(db)))
                after = stamp(*namespaces)
                confirmed = load_status(db, day, digest)
                if not (confirmed['import_complete'] and confirmed['preparation_complete']):
                    if saved is not None:
                        return saved, False, False, False
                    raise APIError(503, 'no_snapshot', 'No complete board snapshot is available.')
            except BoardChanged:
                if saved is None:
                    raise UpstreamUnavailable from None
                return saved, False, True, False
            except (UpstreamUnavailable, UpstreamTimeout):
                if saved is None:
                    raise
                return saved, False, True, False
            if before == after and status['snap'] == confirmed['snap']:
                with cache_lock:
                    if len(completed) >= 64:
                        completed.pop(next(iter(completed)))
                    completed[key] = payload
                return payload, True, False, False
        return payload, True, False, True

    def plays_build(key, reference, filters, unverified=None):
        def build(db):
            # Share the heavy-work lock with Combos so the two never build together.
            with combo_build_lock:
                return build_plays(db, reference, filters, unverified)
        return board_response(key, reference, PLAYS_NAMESPACES, build)

    def prepare_default_plays():
        key = ('plays', digest(DEFAULT_PLAYS))
        unverified = set()
        result, _ = plays_builds.run(('prepare',) + key, lambda: plays_build(
            key, datetime.now(timezone.utc), DEFAULT_PLAYS, unverified))
        return (*result, unverified)

    if prepare_plays:
        prepared = PreparedPlays(prepare_default_plays)
        app.state.prepared_plays = prepared

    @app.get('/v1/plays')
    def plays(request: Request):
        filters, include, columns, limit, cursor = plays_params(request.query_params, bad_param, positive_int)
        reference = datetime.now(timezone.utc)
        timer = StepTimer('plays_request')
        key = ('plays', digest(filters))
        # Covers any wait for another build, then the status and change checks around this one.
        with timer.step('board_response'):
            if prepared is not None and filters == DEFAULT_PLAYS:
                try:
                    payload, ready, stale, settling = prepared.get(reference)
                except Preparing:
                    raise APIError(503, 'plays_preparing', 'Plays is being prepared. Try again shortly.',
                                   headers={'Retry-After': str(PREPARING_RETRY_SECONDS)}) from None
                request.state.cache = 'prepared'
            else:
                # Two Plays builds at once exceed the memory limit.
                (payload, ready, stale, settling), shared = plays_builds.run(
                    key, lambda: plays_build(key, reference, filters))
                if shared:
                    request.state.cache = 'shared'
        with timer.step('revision'):
            rev = digest([payload, ready])
        offset = 0
        if cursor:
            pin, separator, index = cursor.partition('.')
            if not separator or pin != rev:
                raise bad_param('cursor')
            offset = positive_int(index, 'cursor')
            if offset >= len(payload['cards']):
                raise bad_param('cursor')
        cards = payload['cards'][offset:offset + limit]
        if columns:
            cards = [{key: card[key] for key in columns} for card in cards]
        else:
            cards = [{key: value for key, value in card.items()
                      if key != 'result' or key in include} for card in cards]
        page = {'next': f'{rev}.{offset + limit}' if offset + limit < len(payload['cards']) else None}
        params = {**filters, 'limit': limit, 'cursor': cursor, 'include': include, 'cols': columns}
        with timer.step('serialize'):
            return success(request, {'board': payload['board'], 'cards': cards}, rev, params, page,
                           stale=stale, settling=settling, extra_meta={'preparation_complete': ready})

    @app.get('/v1/combos')
    def combos(request: Request):
        sections, columns = combo_params(request.query_params, bad_param)
        reference = datetime.now(timezone.utc)
        # One build at a time: page reloads must not stack copies of the same read in memory.
        with combo_build_lock:
            started = monotonic()
            LOG.info('combos_start request_id=%s rss_mib=%.1f', request.state.id, memory_mib())
            payload, ready, stale, settling = board_response(
                ('combos', sections), reference,
                ('combo_suggestions', 'combo', 'combo_grade', 'combo_played', 'combo_actual',
                 'goblin_combo', 'forecast', 'grade', 'injury_news', 'board', 'board_run', 'coverage',
                 'health', 'odds_refresh'),
                lambda db: build_combos(db, reference, sections),
            )
            LOG.info('combos_done request_id=%s elapsed_s=%.1f rss_mib=%.1f',
                     request.state.id, monotonic() - started, memory_mib())
        if columns:
            payload = {key: [{field: combo[field] for field in columns if field in combo} for combo in records]
                       if key in ('suggestions', 'goblin', 'played') else records
                       for key, records in payload.items()}
        return success(request, payload, digest([payload, ready]), {'include': sections, 'cols': columns},
                       stale=stale, settling=settling, extra_meta={'preparation_complete': ready})

    def cached_response(request, key, namespaces, build, *, clock_sensitive=False):
        def lookup():
            with cache_lock:
                return data_cache.get(key)

        entry = lookup()
        stale = settling = False
        try:
            if clock_sensitive or entry is None or monotonic() - entry.checked >= 30:
                db = reader()
                before = db.versions(*namespaces)
                if not clock_sensitive and entry is not None and before == entry.versions:
                    entry.checked = monotonic()
                else:
                    request.state.cache = 'miss'
                    for _ in range(2):
                        body = json_safe(build(db))
                        after = db.versions(*namespaces)
                        settling = before != after
                        entry = CachedResult(after, body, digest(body), monotonic())
                        if not settling:
                            with cache_lock:
                                if len(data_cache) >= 64:
                                    data_cache.pop(next(iter(data_cache)))
                                data_cache[key] = entry
                            break
                        before = after
        except (UpstreamUnavailable, UpstreamTimeout):
            entry = lookup()
            if entry is None:
                raise
            stale = True
        if not getattr(request.state, 'cache', None):
            request.state.cache = 'hit' if not stale else 'stale'
        return entry, stale, settling

    @app.get('/v1/combos/research')
    def combo_research(request: Request):
        query = request.query_params
        for name, value in query.multi_items():
            if name != 'include' or query.getlist(name) != [value]:
                raise bad_param(name)
        includes = set(query['include'].split(',')) if 'include' in query else set(RESEARCH_SECTIONS[:3])
        if not includes.issubset(RESEARCH_SECTIONS):
            raise bad_param('include')
        sections = tuple(section for section in RESEARCH_SECTIONS if section in includes)
        params = {'include': sections}
        entry, stale, settling = cached_response(
            request, ('combo_research', sections), RESEARCH_NAMESPACES,
            lambda db: build_combo_research(db, sections))
        return success(request, entry.body, entry.rev, params, stale=stale, settling=settling)

    def results(request, kind):
        params = result_params(request.query_params, kind)
        page = size = pin = None
        if kind == 'log':
            page = positive_int(params.pop('page', '1'), 'page')
            size = positive_int(params.pop('page_size', '25'), 'page_size', 100)
            pin = params.pop('pin', None)
            if pin is not None and not re.fullmatch(r'[0-9a-f]{12}', pin):
                raise bad_param('pin')
        deadline = request.state.results_deadline
        try:
            snapshot, state = results_cache.get(reader, params.get('date'), request.state.id)
        except ResultsBusy:
            raise APIError(503, 'results_busy', 'Results are loading. Try again shortly.',
                           headers={'Retry-After': str(BUSY_RETRY_SECONDS)}) from None
        request.state.cache = state
        frame = snapshot.frame if kind == 'summary' else filter_results(snapshot.frame, params)
        fmt = params.get('fmt', 'col')
        pagination = None
        if kind == 'log':
            cols = list(frame.columns)
            total = len(frame)
            pages = ceil(total / size)
            check = lambda: check_deadline(deadline)
            # Every filter is part of the key; page and page size do not change the revision.
            rev, reused = remember(snapshot, log_key(params),
                                   lambda: log_revision(frame, check))
            request.state.view = 'reused' if reused else 'built'
            if pin is not None and pin != rev:
                raise APIError(409, 'snap_changed', 'New data is available.', {'pin': rev})
            if page > max(1, pages):
                raise bad_param('page')
            pagination = {'page': page, 'page_size': size, 'total': total,
                          'pages': pages, 'pin': rev}
            start = (page - 1) * size
            visible = list(records(frame.iloc[start:start + size], check))
            body = table(cols, visible, fmt)
            params.update(page=page, page_size=size)
        elif kind == 'summary':
            (body, rev), reused = remember(snapshot, ('summary',), lambda: build_summary(frame))
            request.state.view = 'reused' if reused else 'built'
        else:
            ordered = frame.assign(_start=frame['Start (UTC)'].map(utc_timestamp))
            ordered = ordered.sort_values(['_start', 'ID'], ascending=[False, True])
            ordered['Start (UTC)'] = ordered.pop('_start')
            bars = results_comparison_rows(ordered.head(6))
            cols = ('Pick', 'Series', 'Value', 'Outcome', 'Direction')
            rev = digest(table(cols, bars, 'col'))
            body = table(cols, bars, fmt)
        check_deadline(deadline)
        return success(request, body, rev, params, pagination,
                       stale=state == 'stale', settling=state == 'settling')

    @app.get('/v1/results')
    def results_log(request: Request):
        return results(request, 'log')

    @app.get('/v1/results/chart')
    def results_chart(request: Request):
        return results(request, 'chart')

    @app.get('/v1/results/summary')
    def results_summary(request: Request):
        return results(request, 'summary')

    def panel_filters(values, panel_id):
        allowed = {'grading-audits': {'date', 'scope'}, 'builder-tools': {'basis'}}.get(panel_id, set())
        for key, value in values.items():
            if key not in allowed or not isinstance(value, str):
                raise bad_param(key)
            if key == 'date':
                try:
                    if value != game_date(value):
                        raise ValueError
                except ValueError:
                    raise bad_param(key) from None
            elif value not in {'scope': ('all', 'standard'), 'basis': ('research', 'verified')}[key]:
                raise bad_param(key)
        return values

    def shape_panel(result):
        if not isinstance(result, list):
            return result
        cols = list(dict.fromkeys(key for row in result for key in row))
        return table(cols, [{key: row.get(key) for key in cols} for row in result], 'col')

    @app.get('/v1/settings')
    def settings(request: Request):
        read_params(request.query_params, (), bad_param)
        reference = datetime.now(timezone.utc)
        day = slate_day(reference)
        entry, stale, settling = cached_response(
            request, ('settings', day, digest(public_config()), os.getenv('HF_COMMIT_SHA')),
            ('board_run', 'automation', 'coverage', 'preparation', 'grade_run', 'nba_schedule_status'),
            lambda db: settings_shell(load_status(db, day, digest)),
        )
        return success(request, entry.body, entry.rev, {}, stale=stale, settling=settling)

    @app.get('/v1/settings/panels')
    def panels(request: Request):
        read_params(request.query_params, (), bad_param)
        data = [{'id': panel.id, 'title': panel.title, 'kind': panel.kind} for panel in PANELS]
        return success(request, data, digest(data), {})

    @app.get('/v1/settings/panels/{panel_id}')
    def panel(request: Request, panel_id: str):
        if panel_id not in PANEL_BY_ID:
            raise APIError(404, 'not_found', 'Panel not found.')
        filters = panel_filters(read_params(request.query_params, request.query_params.keys(), bad_param), panel_id)
        reference = datetime.now(timezone.utc)
        namespaces = PANEL_BY_ID[panel_id].namespaces
        entry, stale, settling = cached_response(
            request, ('panel', panel_id, slate_day(reference), digest(filters), digest(public_config())),
            namespaces, lambda db: shape_panel(panel_data(ReadSnapshot(db), panel_id, reference, filters)),
            clock_sensitive=panel_id in ('moved-line-ev', 'moved-line-performance', 'grading-audits'),
        )
        return success(request, entry.body, entry.rev, filters, stale=stale, settling=settling)

    @app.post('/v1/settings/tools/{tool_id}')
    async def run_tool(request: Request, tool_id: str):
        if tool_id not in TOOLS:
            raise APIError(404, 'not_found', 'Tool not found.')
        read_params(request.query_params, (), bad_param)
        raw = bytearray()
        async for chunk in request.stream():
            raw.extend(chunk)
            if len(raw) > 16384:
                raise bad_param('input')
        try:
            body = json.loads(raw)
            inputs = body['input']
            if not isinstance(inputs, dict) or set(body) != {'input'}:
                raise ValueError
        except (KeyError, ValueError, TypeError):
            raise bad_param('input') from None
        filters = panel_filters(inputs, tool_id)
        with tool_lock:
            current = monotonic()
            while tool_calls and current - tool_calls[0] >= 60:
                tool_calls.popleft()
            if len(tool_calls) >= 10:
                retry = ceil(60 - (current - tool_calls[0]))
                raise APIError(429, 'rate_limited', 'Too many tool requests.',
                               headers={'Retry-After': str(retry)})
            tool_calls.append(current)
        reference = datetime.now(timezone.utc)

        def compute():
            result = panel_data(ReadSnapshot(reader()), tool_id, reference, filters)
            return json_safe(shape_panel(result))

        try:
            data = await asyncio.wait_for(run_in_threadpool(compute), timeout=8)
        except asyncio.TimeoutError:
            raise APIError(504, 'timeout', 'Tool run timed out.') from None
        response = success(request, data, digest(data), filters)
        response.headers['Cache-Control'] = 'no-store'
        return response

    return app


app = create_app(prepare_plays=True)
