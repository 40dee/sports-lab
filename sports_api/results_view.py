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

from core.results import results_daily_summary, results_summary
from core.results_dashboard import (brier_rating, direction_confidence, fantasy_summary,
                                    standard_prop_records)
from result_scopes import sharp_market_breakdowns
from sports_api.results import prop_family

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
    """Memo key for a log revision: every filter counts; format and order do not."""
    return ('log', *sorted((name, value) for name, value in params.items() if name not in ('fmt', 'sort')))


def newest_first(frame):
    """Latest game first; picks for the same start keep their saved order."""
    starts = pd.to_datetime(frame['Start (UTC)'], utc=True, errors='coerce', format='mixed')
    return frame.loc[starts.sort_values(ascending=False, kind='stable', na_position='last').index]


def newest_revision(revision):
    """The newest-first view changes exactly when the underlying rows change."""
    return sha1(f'{revision}:newest'.encode()).hexdigest()[:12]


def _days(rows):
    return [{'date': str(row['Date']), 'wins': row['Wins'], 'losses': row['Losses'],
             'settled': row['Settled picks'], 'hit_rate': row['Hit rate'],
             **({'cumulative': row['Cumulative hit rate']} if 'Cumulative hit rate' in row else {})}
            for row in rows]


def _record(label, wins, losses):
    return {'label': label, 'wins': int(wins), 'losses': int(losses)}


def _cards(rows):
    cards = direction_confidence(rows)
    return {'direction': [_record(*item) for item in cards['direction']],
            'confidence': [_record(*item) for item in cards['confidence']],
            'confidence_unavailable': cards['unavailable']}


def _overview(wins, losses, brier, brier_count):
    return {'wins': wins, 'losses': losses,
            'hit_rate': wins / (wins + losses) if wins + losses else None,
            'brier': brier, 'brier_count': brier_count, 'brier_label': brier_rating(brier)[0]}


def _decoded_market(value):
    return json.loads(value) if isinstance(value, str) else value


def build_dashboard(frame, check):
    """Everything the Results screen shows above the pick log, for one date selection."""
    check()
    summary = results_summary(frame)
    rows = frame.to_dict('records')
    check()
    cards = _cards(rows)
    check()
    props = [_record(*item) for item in standard_prop_records(rows)]
    check()
    fantasy = None
    fantasy_frame = frame[frame['Stat'].astype(str).str.lower().str.contains('fantasy', regex=False)]
    if not fantasy_frame.empty:
        values = fantasy_summary(fantasy_frame)
        fantasy = {**_overview(values['wins'], values['losses'], values['brier'], values['brier_count']),
                   'pushes': values['pushes'], 'daily': _days(values['daily']),
                   **_cards(values['settled'].to_dict('records'))}
    check()
    sharp = sharp_market_breakdowns([{**row, 'Market': _decoded_market(row.get('Market'))} for row in rows])
    check()
    players = {}
    for player, stat in zip(frame['Player'], frame['Stat']):
        if isinstance(player, str):
            players.setdefault(player, set()).add(prop_family(stat))
    body = {**_overview(summary.wins, summary.losses, summary.brier, summary.brier_count),
            'daily': _days(results_daily_summary(frame)), **cards, 'props': props, 'fantasy': fantasy,
            'sharp': [{'label': row['Category'], 'wins': row['Wins'], 'losses': row['Losses']}
                      for row in sharp],
            'players': {name: sorted(families) for name, families in sorted(players.items())}}
    body = json_safe(body)
    return body, digest(body)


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
    """Fill the memo with what the web app asks for: summary, dashboard and unfiltered log revision.

    `day` is the snapshot's own date filter, so its frame already holds only those rows.
    """
    check()
    remember(snapshot, ('summary',), lambda: build_summary(snapshot.frame))
    check()
    params = {} if day is None else {'date': day}
    remember(snapshot, log_key(params), lambda: log_revision(snapshot.frame, check))
    check()
    # Last, so a failure here still leaves the summary and pick log ready.
    remember(snapshot, ('dashboard',), lambda: build_dashboard(snapshot.frame, check))
