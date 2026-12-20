"""Results filters and payloads over the shared Streamlit research cohort."""

from datetime import date

import pandas as pd

from core.forecast_rows import RESEARCH_COLUMNS, research_rows, utc_timestamp
from core.results import compact_result_stat, results_comparison_rows, results_summary, standard_results_frame


OUTCOMES = ('WIN', 'LOSS', 'PENDING', 'TIE', 'DNP', 'LATE_EXCLUDED',
            'EXCLUDED_INSUFFICIENT_EVIDENCE')


def results_frame(store):
    rows = research_rows(store)
    frame = pd.DataFrame(rows, columns=RESEARCH_COLUMNS)
    if rows:
        frame = standard_results_frame(frame, rows)
    frame = frame[frame['Platform'].eq('prizepicks')].copy()
    frame['Pending reason'] = ''
    frame['Retry after (UTC)'] = ''
    return frame


def game_date(value):
    return date.fromisoformat(value).isoformat() if value else None


def prop_family(stat):
    return ' + '.join(sorted(part.strip() for part in compact_result_stat(stat).split('+')))


def filter_results(frame, params):
    if 'date' in params:
        frame = frame[frame['Game date'].eq(params['date'])]
    for param, column in (('result', 'Outcome'), ('player', 'Player')):
        if param in params:
            frame = frame[frame[column].eq(params[param])]
    if 'prop' in params:
        frame = frame[frame['Stat'].map(prop_family).eq(params['prop'])]
    return frame


def table(cols, rows, fmt):
    if fmt == 'obj':
        return rows
    return {'cols': list(cols), 'rows': [[row[column] for column in cols] for row in rows]}


def build_results(store, kind, params):
    frame = filter_results(results_frame(store), params)
    if kind == 'summary':
        summary = results_summary(frame)
        return {'n': summary.wins + summary.losses, 'hit_rate': summary.hit_rate,
                'brier': summary.brier}
    if kind == 'chart':
        ordered = frame.assign(_start=frame['Start (UTC)'].map(utc_timestamp))
        ordered = ordered.sort_values(['_start', 'ID'], ascending=[False, True])
        # The shared builder sorts the latest six, so hand it UTC timestamps.
        ordered['Start (UTC)'] = ordered.pop('_start')
        bars = results_comparison_rows(ordered.head(6))
        return table(('Pick', 'Series', 'Value', 'Outcome', 'Direction'), bars, params['fmt'])
    return {'cols': list(frame.columns), 'rows': frame.to_dict('records')}
