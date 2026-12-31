"""Bounded, single-flight Results snapshots for the read-only API."""

from collections import OrderedDict
from concurrent.futures import Future, wait
from dataclasses import dataclass
from hashlib import sha256
import json
import logging
import os
import resource
from threading import Lock
from time import monotonic
from types import SimpleNamespace

import pandas as pd

from core.forecast_rows import RESEARCH_COLUMNS, market_signature, research_rows, utc_timestamp
from result_scopes import standard_playable_rows
from sports_api.results import results_frame
from sports_api.store import UpstreamTimeout, UpstreamUnavailable


LOG = logging.getLogger('uvicorn.error')
RESULTS_TIMEOUT = 45
NESTED_COLUMNS = ('Market', 'Analytical forecast')


class ResultsBusy(Exception):
    pass


@dataclass
class ResultsSnapshot:
    revision: object
    frame: pd.DataFrame


def memory_mib():
    try:
        with open('/proc/self/statm', encoding='ascii') as statm:
            return round(int(statm.readline().split()[1]) * os.sysconf('SC_PAGE_SIZE') / 2**20, 1)
    except (OSError, ValueError, IndexError):
        return round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1)


def check_deadline(deadline):
    if monotonic() >= deadline:
        raise UpstreamTimeout('Results request deadline expired')


def read_pages(store, deadline, request_id, *, metadata_only):
    pages = iter(store.results_pages(deadline, metadata_only=metadata_only))
    page_number = 0
    while True:
        check_deadline(deadline)
        started = monotonic()
        page = next(pages, None)
        if page is None:
            return
        page_number += 1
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


def read_revision(store, deadline, request_id):
    digest = sha256()
    for page in read_pages(store, deadline, request_id, metadata_only=True):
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


def load_snapshot(store, day, deadline, request_id):
    digest = sha256()
    earliest = {}
    for page in read_pages(store, deadline, request_id, metadata_only=False):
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


class ResultsCache:
    """One expensive database reader, with same-date callers joining its future."""

    def __init__(self):
        self._lock = Lock()
        self._active = None
        self._snapshots = OrderedDict()

    def get(self, reader, day, deadline, request_id):
        check_deadline(deadline)
        with self._lock:
            if self._active is not None:
                active_day, future = self._active
                if day != active_day:
                    raise ResultsBusy
                leader = False
            else:
                future = Future()
                self._active = (day, future)
                leader = True
                saved = self._snapshots.get(day)
                if saved is not None:
                    self._snapshots.move_to_end(day)
        if not leader:
            finished, _ = wait((future,), timeout=max(0, deadline - monotonic()))
            if not finished:
                raise UpstreamTimeout('Results request deadline expired while waiting for snapshot')
            check_deadline(deadline)
            return future.result()

        try:
            result = self._load(reader, day, saved, deadline, request_id)
            check_deadline(deadline)
            future.set_result(result)
            return result
        except BaseException as error:
            future.set_exception(error)
            raise
        finally:
            with self._lock:
                self._active = None

    def _load(self, reader, day, saved, deadline, request_id):
        try:
            store = reader()
            if callable(getattr(store, 'results_pages', None)):
                revision = read_revision(store, deadline, request_id) if saved is not None else None
                if saved is not None and revision == saved.revision:
                    return saved, 'hit'
                snapshot = load_snapshot(store, day, deadline, request_id)
                confirmed = read_revision(store, deadline, request_id)
            else:
                # The injected in-memory stores used by parity tests have no transport.
                revision = store.versions('forecast', 'grade')
                if saved is not None and revision == saved.revision:
                    return saved, 'hit'
                frame = results_frame(store)
                if day is not None:
                    frame = frame[frame['Game date'].eq(day)].copy()
                for column in NESTED_COLUMNS:
                    frame[column] = frame[column].map(
                        lambda value: json.dumps(value) if value is not None else None)
                snapshot = ResultsSnapshot(revision, frame)
                confirmed = store.versions('forecast', 'grade')
            check_deadline(deadline)
        except (UpstreamUnavailable, UpstreamTimeout):
            if saved is None:
                raise
            return saved, 'stale'
        if snapshot.revision != confirmed:
            return snapshot, 'settling'
        with self._lock:
            self._snapshots[day] = snapshot
            self._snapshots.move_to_end(day)
            while len(self._snapshots) > 2:
                self._snapshots.popitem(last=False)
        return snapshot, 'miss'
