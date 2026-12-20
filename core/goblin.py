"""Read-only outcomes for the existing Goblin singles cohort."""

import math


def leg_outcome(record):
    status, outcome = record.get('status'), record.get('outcome')
    if status == 'EXCLUDED' or (status == 'DNP' and outcome == 'DNP'):
        return 'REVIEW'
    if status == 'FINAL':
        if outcome in ('WIN', 'LOSS'):
            return outcome
        if outcome in ('TIE', 'DNP'):
            return 'REVIEW'
    return 'PENDING'


def single_summary(rows):
    wins = losses = pending = review = 0
    squared_errors = []
    for row in rows:
        outcome = leg_outcome({'status': row.get('Grade status'), 'outcome': row.get('Outcome')})
        if outcome == 'PENDING':
            pending += 1
        elif outcome == 'REVIEW':
            review += 1
        else:
            won = outcome == 'WIN'
            wins += won
            losses += not won
            try:
                p = float(row.get('Estimated hit probability'))
            except (TypeError, ValueError):
                continue
            if math.isfinite(p) and 0 <= p <= 1:
                squared_errors.append((p - won) ** 2)
    brier = sum(squared_errors) / len(squared_errors) if squared_errors else float('nan')
    return wins, losses, pending, review, brier
