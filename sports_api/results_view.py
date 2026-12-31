"""Derived Results values, computed once per saved snapshot and reused.

A snapshot never changes after it is saved; new data produces a new snapshot, which starts with
an empty memo. So nothing here needs its own expiry.
"""

from datetime import datetime
from decimal import Decimal
from hashlib import sha1
import json
from math import isfinite

import numpy as np
import pandas as pd

from core.results import results_summary

# Summary plus a few filtered log revisions. Bounded so filter values cannot grow memory.
MEMO_LIMIT = 32
# Columns the snapshot keeps as JSON text.
NESTED_COLUMNS = ('Market', 'Analytical forecast')


def json_safe(value):
    if value is pd.NaT or value is pd.NA:
        return None
    if isinstance(value, np.generic):
        return json_safe(value.item())
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (tuple, list, np.ndarray)):
        return [json_safe(item) for item in value]
    if isinstance(value, (float, Decimal)):
        return float(value) if isfinite(value) else None
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def digest(value):
    encoded = json.dumps(json_safe(value), sort_keys=True, separators=(',', ':'), allow_nan=False)
    return sha1(encoded.encode()).hexdigest()[:12]


def remember(snapshot, key, build):
    """Return (value, reused). A build that raises saves nothing."""
    value = snapshot.memo.get(key)
    if value is not None:
        return value, True
    value = build()
    if len(snapshot.memo) >= MEMO_LIMIT:
        snapshot.memo.clear()
    snapshot.memo[key] = value
    return value, False


def records(frame, check):
    """Yield the served form of each row."""
    cols = list(frame.columns)
    nested = {cols.index(column) for column in NESTED_COLUMNS}
    for index, values in enumerate(frame.itertuples(index=False, name=None)):
        if index % 200 == 0:
            check()
        yield {column: json_safe(json.loads(value)) if i in nested and isinstance(value, str)
               else json_safe(value)
               for i, (column, value) in enumerate(zip(cols, values))}


def log_key(params):
    """Memo key for a log revision: every filter counts; the response format does not."""
    return ('log', *sorted((name, value) for name, value in params.items() if name != 'fmt'))


def build_summary(frame):
    summary = results_summary(frame)
    body = {'n': summary.wins + summary.losses, 'hit_rate': summary.hit_rate,
            'brier': summary.brier}
    return body, digest(body)


def log_revision(frame, check):
    """Hash the whole served-data projection without materializing the full pick log."""
    cols = list(frame.columns)
    digest = sha1()
    digest.update(b'{"cols":' + json.dumps(cols, separators=(',', ':')).encode() + b',"rows":[')
    for index, record in enumerate(records(frame, check)):
        if index:
            digest.update(b',')
        digest.update(json.dumps(record, sort_keys=True, separators=(',', ':'),
                                 allow_nan=False).encode())
    digest.update(b']}')
    return digest.hexdigest()[:12]


def precompute(snapshot, day, check):
    """Fill the memo with what the web app asks for: the summary and the unfiltered log revision.

    `day` is the snapshot's own date filter, so its frame already holds only those rows.
    """
    check()
    remember(snapshot, ('summary',), lambda: build_summary(snapshot.frame))
    check()
    params = {} if day is None else {'date': day}
    remember(snapshot, log_key(params), lambda: log_revision(snapshot.frame, check))
