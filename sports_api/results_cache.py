"""Background-loaded, single-flight Results snapshots for the read-only API."""

from collections import OrderedDict
from dataclasses import dataclass, field
from hashlib import sha256
import json
import logging
import math
import os
import resource
from threading import Lock, Thread
from time import monotonic
from types import SimpleNamespace

import pandas as pd

from core.forecast_rows import RESEARCH_COLUMNS, market_signature, research_rows, utc_timestamp
from result_scopes import standard_playable_rows
from sports_api.results import results_frame
from sports_api.results_view import NESTED_COLUMNS, precompute
from sports_api.store import UpstreamTimeout, UpstreamUnavailable


LOG = logging.getLogger('uvicorn.error')
# Response building inside a request. Loading has its own budget and never holds a request open.
RESULTS_TIMEOUT = 45
DEFAULT_LOAD_LIMIT = 300
LOAD_LIMIT_ENV = 'RESULTS_LOAD_LIMIT_SECONDS'
REFRESH_SECONDS = 60
FAILURE_SECONDS = 30
BUSY_RETRY_SECONDS = 15
DAY_VIEW_LIMIT = 4


class ResultsBusy(Exception):
    pass


@dataclass
class ResultsSnapshot:
    revision: object
    frame: pd.DataFrame
    # Values derived from the frame, reused until this snapshot is replaced (results_view).
    memo: dict = field(default_factory=dict, compare=False)
    # Single-date views of an all-dates snapshot, newest used last.
    days: OrderedDict = field(default_factory=OrderedDict, compare=False)


def memory_mib():
    try:
        with open('/proc/self/statm', encoding='ascii') as statm:
            return round(int(statm.readline().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 2**20, 1)
    except (OSError, ValueError, IndexError):
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def load_limit_seconds():
    try:
        value = float(os.getenv(LOAD_LIMIT_ENV, ''))
    except ValueError:
        return DEFAULT_LOAD_LIMIT
    return value if math.isfinite(value) and value > 0 else DEFAULT_LOAD_LIMIT


def check_deadline(deadline):
    if monotonic() >= deadline:
        raise UpstreamTimeout('Results request deadline expired')


def read_pages(store, deadline, request_id, progress, *, metadata_only):
    pages = iter(store.results_pages(deadline, metadata_only=metadata_only))
    page_number = 0
    while True:
        check_deadline(deadline)
        started = monotonic()
        page = next(pages, None)
        if page is None:
            return
        page_number += 1
        progress['revision' if metadata_only else 'data'] += 1
        LOG.info('results_page request_id=%s phase=%s page=%d duration_ms=%d rows=%d rss_mib=%.1f',
                 request_id, 'revision' if metadata_only else 'data', page_number,
                 round((monotonic() - started) * 1000), len(page), memory_mib())
        yield page
        if len(page) < 200:
            return


def update_revision(digest, page):
    for key, forecast_updated, grade_key, grade_updated, *_ in page:
        # Include a missing grade marker for each forecast, even if none has settled.
        identity = (('forecast', key, forecast_updated), ('grade', key, grade_key, grade_updated))
        digest.update(json.dumps(identity, separators=(',', ':')).encode())
        digest.update(b'\n')


def read_revision(store, deadline, request_id, progress):
    digest = sha256()
    for page in read_pages(store, deadline, request_id, progress, metadata_only=True):
        update_revision(digest, page)
    return digest.hexdigest()


def parse_page(page):
    records = []
    grades = {}
    for key, _, _, _, created, event, card, result, actual, outcome, status, has_grade in page:
        records.append((key, {'created_at': created, 'event_id': json.loads(event) if event else None,
                              'card': json.loads(card), 'result': json.loads(result)}))
        if has_grade:
            grades[key] = {'actual': json.loads(actual) if actual else None,
                           'outcome': outcome, 'status': status}
    return records, grades


def load_snapshot(store, day, deadline, request_id, progress):
    digest = sha256()
    earliest = {}
    for page in read_pages(store, deadline, request_id, progress, metadata_only=False):
        update_revision(digest, page)
        records, grades = parse_page(page)
        page_store = SimpleNamespace(items=lambda _: grades.items(),
                                     research_forecast_items=lambda: records)
        rows = research_rows(page_store, deduplicate=lambda current, **_: current)
        for (key, forecast), row in zip(records, rows):
            # Same winner and ordering as unique_forecasts, including across dates.
            stamp = utc_timestamp(forecast['created_at'])
            order = (pd.isna(stamp), stamp.value if pd.notna(stamp) else 0, key)
            signature = market_signature(forecast['card'], forecast['event_id'])
            previous = earliest.get(signature)
            if previous is None or order < previous[0]:
                for column in NESTED_COLUMNS:
                    value = row[column]
                    row[column] = (json.dumps(value, separators=(',', ':'))
                                   if value is not None and (day is None or row['Game date'] == day)
                                   else None)
                earliest[signature] = (order, row)
        check_deadline(deadline)
    rows = [row for _, row in sorted(earliest.values(), key=lambda item: item[0])]
    standard_ids = {row['ID'] for row in standard_playable_rows(rows)}
    selected = (row for row in rows if row['ID'] in standard_ids and row['Platform'] == 'prizepicks'
                and (day is None or row['Game date'] == day))
    frame = pd.DataFrame.from_records(selected, columns=RESEARCH_COLUMNS)
    frame['Pending reason'] = ''
    frame['Retry after (UTC)'] = ''
    check_deadline(deadline)
    return ResultsSnapshot(digest.hexdigest(), frame)


def day_view(snapshot, day):
    """One date's rows, filtered from the loaded all-dates snapshot instead of re-reading Turso."""
    view = snapshot.days.get(day)
    if view is None:
        frame = snapshot.frame[snapshot.frame['Game date'].eq(day)].reset_index(drop=True)
        view = snapshot.days[day] = ResultsSnapshot(snapshot.revision, frame)
        while len(snapshot.days) > DAY_VIEW_LIMIT:
            snapshot.days.popitem(last=False)
    return view


@dataclass
class CacheEntry:
    snapshot: ResultsSnapshot
    checked: float
    state: str = 'hit'


class ResultsCache:
    """Serve saved snapshots at once; load and refresh them on one background thread."""

    def __init__(self, load_limit=None):
        self.load_limit = load_limit or load_limit_seconds()
        self._lock = Lock()
        self._job = None
        self._entries = OrderedDict()
        self._failures = {}

    def get(self, reader, day, request_id):
        store = reader()
        if not callable(getattr(store, 'results_pages', None)):
            return self._get_inline(store, day)
        snapshot, state = self._get_saved(store, request_id)
        if day is None:
            return snapshot, state
        with self._lock:
            return day_view(snapshot, day), state

    def _get_saved(self, store, request_id):
        day = None  # Only the all-dates snapshot is loaded; dates are views of it.
        with self._lock:
            entry = self._entries.get(day)
            if entry is not None:
                self._entries.move_to_end(day)
                served = entry.snapshot, entry.state
                if self._job is None and monotonic() - entry.checked >= REFRESH_SECONDS:
                    self._start(store, day, request_id)
                return served
            # A failed first load is reported for a short window, then may be tried again.
            failure = self._failures.get(day)
            if failure is not None and monotonic() < failure[1]:
                raise failure[0]('Results background load failed')
            if self._job is None:
                self._failures.pop(day, None)
                self._start(store, day, request_id)
        raise ResultsBusy

    def join(self, timeout=None):
        """Wait for the current background job, if any. Used by tests."""
        job = self._job
        if job is not None:
            job.join(timeout)

    def _start(self, store, day, request_id):
        # Caller holds the lock. The thread cannot clear _job until it is released.
        job = Thread(target=self._run, args=(store, day, request_id), daemon=True,
                     name='results-load')
        job.start()
        self._job = job

    def _save(self, day, entry):
        with self._lock:
            self._entries[day] = entry
            self._entries.move_to_end(day)
            while len(self._entries) > 2:
                self._entries.popitem(last=False)

    def _precompute(self, snapshot, day, deadline, request_id):
        """Best effort: on failure the snapshot is still saved and requests build what is missing."""
        started = monotonic()
        try:
            precompute(snapshot, day, lambda: check_deadline(deadline))
        except Exception as error:
            LOG.warning('results_precompute_failed request_id=%s error=%s elapsed_s=%.1f',
                        request_id, type(error).__name__, monotonic() - started)
        else:
            LOG.info('results_precompute_done request_id=%s elapsed_s=%.1f rss_mib=%.1f',
                     request_id, monotonic() - started, memory_mib())

    def _run(self, store, day, request_id):
        started = monotonic()
        deadline = started + self.load_limit
        progress = {'data': 0, 'revision': 0}
        with self._lock:
            saved = self._entries.get(day)
        try:
            if saved is not None:
                if read_revision(store, deadline, request_id, progress) == saved.snapshot.revision:
                    saved.state, saved.checked = 'hit', monotonic()
                    return
                saved.state = 'settling'
            snapshot = load_snapshot(store, day, deadline, request_id, progress)
            confirmed = read_revision(store, deadline, request_id, progress)
            check_deadline(deadline)
            if snapshot.revision == confirmed or saved is None:
                # Before saving, so no request has to build these for itself.
                self._precompute(snapshot, day, deadline, request_id)
            if snapshot.revision == confirmed:
                self._save(day, CacheEntry(snapshot, monotonic()))
            elif saved is None:
                self._save(day, CacheEntry(snapshot, monotonic(), 'settling'))
            else:
                # Keep the last consistent snapshot until a later refresh succeeds.
                saved.checked = monotonic()
            LOG.info('results_load_done request_id=%s data_pages_completed=%d '
                     'revision_pages_completed=%d elapsed_s=%.1f rss_mib=%.1f',
                     request_id, progress['data'], progress['revision'],
                     monotonic() - started, memory_mib())
        except Exception as error:
            now = monotonic()
            LOG.warning('%s request_id=%s data_pages_completed=%d revision_pages_completed=%d '
                        'elapsed_s=%.1f error=%s rss_mib=%.1f',
                        'results_load_limit' if now >= deadline else 'results_load_failed',
                        request_id, progress['data'], progress['revision'], now - started,
                        type(error).__name__, memory_mib())
            if saved is not None:
                saved.state, saved.checked = 'stale', now
            else:
                kind = (type(error) if isinstance(error, (UpstreamTimeout, UpstreamUnavailable))
                        else RuntimeError)
                with self._lock:
                    self._failures = {key: value for key, value in self._failures.items()
                                      if value[1] > now}
                    self._failures[day] = (kind, now + FAILURE_SECONDS)
        finally:
            with self._lock:
                self._job = None

    def _get_inline(self, store, day):
        """Injected in-memory stores (parity tests) have no transport, so load directly."""
        saved = self._entries.get(day)
        try:
            revision = store.versions('forecast', 'grade')
            if saved is not None and revision == saved.snapshot.revision:
                return saved.snapshot, 'hit'
            frame = results_frame(store)
            if day is not None:
                frame = frame[frame['Game date'].eq(day)].copy()
            for column in NESTED_COLUMNS:
                frame[column] = frame[column].map(
                    lambda value: json.dumps(value) if value is not None else None)
            snapshot = ResultsSnapshot(revision, frame)
            confirmed = store.versions('forecast', 'grade')
        except (UpstreamUnavailable, UpstreamTimeout):
            if saved is None:
                raise
            return saved.snapshot, 'stale'
        if revision != confirmed:
            return snapshot, 'settling'
        self._save(day, CacheEntry(snapshot, monotonic()))
        return snapshot, 'miss'
