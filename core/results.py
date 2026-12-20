"""Read-only performance summaries over saved Results rows."""

from dataclasses import dataclass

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
