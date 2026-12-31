"""Reused Results values must equal what a full rebuild produces."""

from hashlib import sha1
import json

import pandas as pd
import pytest

from sports_api.results_cache import ResultsSnapshot
from sports_api.results_view import MEMO_LIMIT, log_revision, records, remember


def clean(value):
    return None if isinstance(value, float) and value != value else value


def frame(count=450):
    return pd.DataFrame([{'ID': f'k{i}', 'Line': float('nan') if i % 7 == 0 else i + .5,
                          'Market': json.dumps({'b': i, 'a': [1, 2]}) if i % 3 else None,
                          'Analytical forecast': None} for i in range(count)])


def test_revision_matches_hashing_the_whole_table():
    data = frame()
    rows = list(records(data, clean, lambda: None))
    whole = json.dumps({'cols': list(data.columns)}, separators=(',', ':'))[:-1] + ',"rows":['
    whole += ','.join(json.dumps(row, sort_keys=True, separators=(',', ':')) for row in rows) + ']}'
    assert log_revision(data, clean, lambda: None) == sha1(whole.encode()).hexdigest()[:12]


def test_page_slice_matches_the_same_rows_of_the_full_log():
    data = frame()
    rows = list(records(data, clean, lambda: None))
    assert list(records(data.iloc[25:50], clean, lambda: None)) == rows[25:50]


def test_value_is_built_once_per_snapshot_and_memo_is_bounded():
    snapshot, built = ResultsSnapshot('r', frame(1)), []
    build = lambda: built.append(1) or 'value'
    assert remember(snapshot, 'key', build) == ('value', False)
    assert remember(snapshot, 'key', build) == ('value', True)
    assert len(built) == 1
    assert remember(ResultsSnapshot('r', frame(1)), 'key', build) == ('value', False)
    for index in range(MEMO_LIMIT * 2):
        remember(snapshot, index, build)
    assert len(snapshot.memo) <= MEMO_LIMIT


def test_failed_build_saves_nothing():
    snapshot = ResultsSnapshot('r', frame(1))

    def fail():
        raise TimeoutError

    with pytest.raises(TimeoutError):
        remember(snapshot, 'key', fail)
    assert snapshot.memo == {}
