"""Paper tracking for frozen, selectable Fantasy Score Goblin MORE picks."""

import hashlib
import json
import math

from result_scopes import normalized, timestamp


NAMESPACE = 'goblin_combo'


def playable_rows(rows):
    eligible = {}
    for row in rows:
        if (normalized(row.get('Platform')) != 'prizepicks'
                or normalized(row.get('Line type')) != 'goblin'
                or normalized(row.get('Stat')) not in ('fantasy', 'fantasyscore')
                or row.get('Pick') != 'MORE' or row.get('Selectable') is not True
                or not isinstance(row.get('Available sides'), (list, tuple))
                or 'MORE' not in row['Available sides']):
            continue
        created, start = timestamp(row.get('Created (UTC)')), timestamp(row.get('Start (UTC)'))
        if created and start and created < start and all(row.get(field) for field in ('ID', 'Event', 'Player')):
            eligible.setdefault(str(row['ID']), row)
    return list(eligible.values())


def upcoming_rows(rows, now, day):
    return [row for row in playable_rows(rows) if row.get('Game date') == day
            and timestamp(row['Created (UTC)']) <= now < timestamp(row['Start (UTC)'])]


def snapshot(legs, now, day):
    if (len(legs) != 2 or len(upcoming_rows(legs, now, day)) != 2
            or len({str(row['Event']) for row in legs}) != 2
            or len({normalized(row['Player']) for row in legs}) != 2):
        raise ValueError('Choose two saved Fantasy Goblin MORE picks from different games before tipoff.')
    ids = sorted(str(row['ID']) for row in legs)
    key = hashlib.sha256(json.dumps(ids).encode()).hexdigest()
    return {'id': key, 'day': day, 'created_at': now.isoformat(),
            'legs': [{'forecast_id': str(row['ID']), 'player': row['Player'], 'line': row['Line']}
                     for row in legs]}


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


def combo_outcome(combo, grades):
    legs = [leg_outcome(grades.get(leg['forecast_id']) or {}) for leg in combo['legs']]
    if 'PENDING' in legs:
        return 'Pending'
    if 'REVIEW' in legs:
        return 'Review'
    return 'Full hit' if all(outcome == 'WIN' for outcome in legs) else 'Miss'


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
