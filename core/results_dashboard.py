"""Results page calculations shared by the Streamlit app and the read-only API.

Moved from the Streamlit renderers so both apps show the same numbers. Nothing here draws.
"""

import pandas as pd

from core.results import compact_result_stat, results_daily_summary
from result_scopes import results_breakdowns

CONFIDENCE_GROUPS = (
    ('Gold Zone (50–65%)', ('50–54.9%', '55–59.9%', '60–64.9%')),
    ('High Confidence (65%+)', ('65–69.9%', '70%+')),
    ('Low Confidence (<50%)', ('Below 50%',)),
)
PROP_ORDER = ('PTS', 'REB', 'AST', '3PM', 'STL', 'BLK', 'TOV', 'AST + PTS + REB')


def direction_confidence(rows):
    """Records are (label, wins, losses); `unavailable` counts picks without saved confidence."""
    breakdowns = results_breakdowns(rows)
    directions = {r['Direction']: r for r in breakdowns['direction']}
    confidence = {r['Saved confidence']: r for r in breakdowns['confidence']}
    return {
        'direction': [(side, directions.get(side, {}).get('Wins', 0),
                       directions.get(side, {}).get('Losses', 0)) for side in ('MORE', 'LESS')],
        'confidence': [(label, sum(confidence.get(key, {}).get('Wins', 0) for key in keys),
                        sum(confidence.get(key, {}).get('Losses', 0) for key in keys))
                       for label, keys in CONFIDENCE_GROUPS],
        'unavailable': confidence.get('Unavailable', {}).get('Settled picks', 0),
    }


def standard_prop_records(rows):
    """Per prop family, excluding Fantasy Score."""
    groups = {}
    for row in rows:
        if 'fantasy' in str(row.get('Stat', '')).lower():
            continue
        label = compact_result_stat(row.get('Stat', 'Unknown'))
        if '+' in label:
            label = ' + '.join(sorted(part.strip() for part in label.split('+')))
        groups.setdefault(label, []).append(row)
    records = []
    for label in list(PROP_ORDER) + sorted(set(groups) - set(PROP_ORDER)):
        directions = results_breakdowns(groups.get(label, []))['direction']
        records.append(('PRA' if label == 'AST + PTS + REB' else label,
                        sum(r['Wins'] for r in directions), sum(r['Losses'] for r in directions)))
    return records


def fantasy_summary(frame):
    """Standard Fantasy Score performance for an already selected, non-empty frame."""
    settled = frame[frame['Outcome'].isin(['WIN', 'LOSS']) & frame['Grade status'].eq('FINAL')]
    wins = int(settled['Outcome'].eq('WIN').sum())
    losses = len(settled) - wins
    pushes = int(frame['Outcome'].eq('TIE').sum())
    probabilities = (pd.to_numeric(settled['Estimated hit probability'], errors='coerce')
                     if 'Estimated hit probability' in settled else pd.Series(index=settled.index, dtype=float))
    valid = probabilities.between(0, 1)
    brier = ((probabilities[valid] - settled.loc[valid, 'Outcome'].eq('WIN').astype(float)) ** 2).mean()
    daily = pd.DataFrame()
    if not settled.empty:
        daily = pd.DataFrame(results_daily_summary(settled))
        daily['Cumulative hit rate'] = daily['Wins'].cumsum() / daily['Settled picks'].cumsum()
    return {'settled': settled, 'wins': wins, 'losses': losses, 'pushes': pushes, 'brier': brier,
            'brier_count': int(valid.sum()), 'daily': daily.to_dict('records')}


def brier_rating(brier):
    """Display-only rating of an existing Brier score: (label, colour)."""
    if pd.isna(brier):
        return 'No settled estimates', '#9db1c0'
    if brier < .24:
        return 'Excellent Calibration', '#23e689'
    if brier < .25:
        return 'Good Calibration', '#86efac'
    if brier <= .26:
        return 'Coin Flip', '#facc15'
    return 'Poor Calibration', '#e04f5f'
