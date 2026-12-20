"""Phase 2 read-only HTTP API. The Streamlit process is never imported."""

from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha1
from hmac import compare_digest
import json
import logging
from math import ceil, isfinite
import os
import re
from threading import Lock
from time import monotonic
from uuid import uuid4

from fastapi import FastAPI, Request
from starlette.exceptions import HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, Response

from core.slate import slate_day
from sports_api.combo_research import RESEARCH_NAMESPACES, RESEARCH_SECTIONS, build_combo_research
from sports_api.meta import status_keys, with_ages, worker_status
from sports_api.results import OUTCOMES, build_results, game_date, table
from sports_api.store import TursoReader, UpstreamTimeout, UpstreamUnavailable



LOG = logging.getLogger('uvicorn.error')
PRIVATE = 'private, max-age=0, must-revalidate'
CHART_FIELDS = ('date', 'result', 'player', 'prop', 'fmt')


def json_safe(value):
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [json_safe(item) for item in value]
    if isinstance(value, float) and not isfinite(value):
        return None
    return value


def digest(value):
    encoded = json.dumps(json_safe(value), sort_keys=True, separators=(',', ':'), allow_nan=False)
    return sha1(encoded.encode()).hexdigest()[:12]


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


def success(request, data, rev, params, page=None, *, stale=False, settling=False):
    etag = f'W/"{rev}:{digest([request.url.path, params])}"'
    headers = {'Cache-Control': 'no-store' if stale or settling else PRIVATE}
    request.state.rev = rev
    request.state.params_hash = digest(params)
    if stale:
        headers['X-Stale'] = '1'
    if not stale and not settling:
        headers['ETag'] = etag
        supplied = request.headers.get('If-None-Match', '')
        if any(tag.strip().removeprefix('W/') in (etag.removeprefix('W/'), '*')
               for tag in supplied.split(',')):
            return Response(status_code=304, headers=headers)
    envelope = {'meta': {'schema': 1, 'rev': rev, 'request_id': request.state.id,
                         'stale': stale, 'settling': settling}, 'data': data}
    if page is not None:
        envelope['page'] = page
    return JSONResponse(json_safe(envelope), headers=headers)


def create_app(store=None):
    app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)
    app.add_middleware(GZipMiddleware, minimum_size=0)
    data_cache = {}
    cache_lock = Lock()
    health = {}
    status_cache = {}
    health_lock = Lock()

    def reader():
        if store is not None:
            return store
        try:
            return TursoReader(os.getenv('TURSO_DATABASE_URL', ''), os.getenv('TURSO_READ_ONLY_TOKEN', ''))
        except ValueError:
            raise UpstreamUnavailable from None

    def failure(request, error):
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
                records = reader().records(status_keys(day))
                body = worker_status(records, day, digest)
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

    def cached_response(request, key, namespaces, build):
        def lookup():
            with cache_lock:
                return data_cache.get(key)

        entry = lookup()
        stale = settling = False
        try:
            if entry is None or monotonic() - entry.checked >= 30:
                db = reader()
                before = db.versions(*namespaces)
                if entry is not None and before == entry.versions:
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
        # Formatting changes neither the filtered cohort nor its pagination pin.
        canonical = dict(params)
        fmt = canonical.pop('fmt', None)
        if kind == 'chart':
            canonical['fmt'] = 'col'
        entry, stale, settling = cached_response(
            request, ('results', kind, digest(canonical)), ('forecast', 'grade'),
            lambda db: build_results(db, kind, canonical))
        body = entry.body
        pagination = None
        if kind == 'log':
            if pin is not None and pin != entry.rev:
                raise APIError(409, 'snap_changed', 'New data is available.', {'pin': entry.rev})
            total = len(body['rows'])
            pages = ceil(total / size)
            if page > max(1, pages):
                raise bad_param('page')
            pagination = {'page': page, 'page_size': size, 'total': total,
                          'pages': pages, 'pin': entry.rev}
            body = table(body['cols'], body['rows'][(page - 1) * size:page * size], fmt)
            params.update(page=page, page_size=size)
        if kind == 'chart' and fmt == 'obj':
            body = [dict(zip(body['cols'], row)) for row in body['rows']]
        return success(request, body, entry.rev, params, pagination, stale=stale, settling=settling)

    @app.get('/v1/results')
    def results_log(request: Request):
        return results(request, 'log')

    @app.get('/v1/results/chart')
    def results_chart(request: Request):
        return results(request, 'chart')

    @app.get('/v1/results/summary')
    def results_summary(request: Request):
        return results(request, 'summary')

    return app


app = create_app()
