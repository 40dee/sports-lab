"""Read-only performance summaries over saved Results rows."""

from dataclasses import dataclass
import math

import pandas as pd

from result_scopes import standard_playable_rows, timestamp


@dataclass(frozen=True)
class ResultsSummary:
    wins: int
    losses: int
    hit_rate: float | None
    brier: float
    brier_count: int


def standard_results_frame(frame, research):
    """Apply the existing Standard playable cohort before display filters."""
    ids={row['ID'] for row in standard_playable_rows(research)}
    return frame[frame['ID'].isin(ids)].copy()


def result_hit_rate(wins, losses):
    total = wins + losses
    return wins / total if total else None


def results_summary(visible):
    """Summarize the selected Results cohort after the applicable filters."""
    wins, losses = (int(visible['Outcome'].eq(value).sum()) for value in ('WIN', 'LOSS'))
    settled = visible[visible['Outcome'].isin(['WIN', 'LOSS']) & visible['Grade status'].eq('FINAL')]
    settled = settled[settled.apply(lambda row: bool(
        timestamp(row.get('Created (UTC)')) and timestamp(row.get('Start (UTC)'))
        and timestamp(row.get('Created (UTC)')) < timestamp(row.get('Start (UTC)'))
        and row.get('Pick') in ('MORE', 'LESS')), axis=1)] if not settled.empty else settled
    probabilities = pd.to_numeric(settled['Estimated hit probability'], errors='coerce') if 'Estimated hit probability' in settled else pd.Series(index=settled.index, dtype=float)
    valid = probabilities.between(0, 1)
    brier = ((probabilities[valid] - settled.loc[valid, 'Outcome'].eq('WIN').astype(float)) ** 2).mean()
    return ResultsSummary(wins, losses, result_hit_rate(wins, losses), brier, int(valid.sum()))


def results_daily_summary(frame):
    rows = []
    for day, group in frame.groupby('Game date', sort=True):
        wins = int(group['Outcome'].eq('WIN').sum())
        losses = int(group['Outcome'].eq('LOSS').sum())
        decided = wins + losses
        rows.append({'Date': str(day), 'Wins': wins, 'Losses': losses,
                     'Settled picks': decided,
                     'Hit rate': wins / decided if decided else None})
    return rows


def compact_result_stat(value):
    import re
    text = re.sub(r'(?i)^over under player\s+', '', str(value))
    text = re.sub(r'(?i)\s*\(incl\.?\s*overtime\)', '', text)
    for word, short in [('fantasy score', 'Fantasy'), ('3 point field goals', '3PM'),
                        ('3 point fg', '3PM'), ('points', 'PTS'), ('rebounds', 'REB'),
                        ('assists', 'AST'), ('steals', 'STL'), ('blocks', 'BLK'),
                        ('turnovers', 'TOV')]:
        text = re.sub(re.escape(word), short, text, flags=re.I)
    return text.strip()


def results_comparison_rows(frame):
    """One prop family at a time; missing actuals never become zero bars."""
    records = frame.sort_values('Start (UTC)', ascending=False, kind='stable').head(6).to_dict('records')
    bars = []
    for i, row in enumerate(records):
        book = {'prizepicks':'PP', 'draftkings':'DK', 'kalshi':'Kalshi'}.get(str(row.get('Platform')), str(row.get('Platform')))
        label = f"{row.get('Game date')} · {book} · line {row.get('Line')} ({i + 1})"
        for field in ('Line', 'Projection', 'Actual'):
            try:
                value = float(row.get(field))
                if not math.isfinite(value):
                    continue
            except (ValueError, TypeError):
                continue
            if field == 'Actual' and row.get('Outcome') in ('PENDING', 'DNP', 'LATE_EXCLUDED'):
                continue
            bars.append({'Pick': label, 'Series': field, 'Value': value,
                         'Outcome': row.get('Outcome'), 'Direction': row.get('Pick')})
    return bars
