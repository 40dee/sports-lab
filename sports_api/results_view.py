"""Derived Results values, computed once per saved snapshot and reused.

A snapshot never changes after it is saved; new data produces a new snapshot, which starts with
an empty memo. So nothing here needs its own expiry.
"""

from hashlib import sha1
import json

from sports_api.results_cache import NESTED_COLUMNS

# Summary plus a few filtered log revisions. Bounded so filter values cannot grow memory.
MEMO_LIMIT = 32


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


def records(frame, clean, check):
    """Yield the served form of each row; `clean` is the API's JSON-safe conversion."""
    cols = list(frame.columns)
    nested = {cols.index(column) for column in NESTED_COLUMNS}
    for index, values in enumerate(frame.itertuples(index=False, name=None)):
        if index % 200 == 0:
            check()
        yield {column: clean(json.loads(value)) if i in nested and isinstance(value, str)
               else clean(value)
               for i, (column, value) in enumerate(zip(cols, values))}


def log_revision(frame, clean, check):
    """Hash the whole served-data projection without materializing the full pick log."""
    cols = list(frame.columns)
    digest = sha1()
    digest.update(b'{"cols":' + json.dumps(cols, separators=(',', ':')).encode() + b',"rows":[')
    for index, record in enumerate(records(frame, clean, check)):
        if index:
            digest.update(b',')
        digest.update(json.dumps(record, sort_keys=True, separators=(',', ':'),
                                 allow_nan=False).encode())
    digest.update(b']}')
    return digest.hexdigest()[:12]
