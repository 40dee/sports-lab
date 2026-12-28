"""Read-only production audit. Write aggregate results to the runner only."""

import json
import os
from collections import Counter, defaultdict
from datetime import date, datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from core.combos import combo_line_type
from core.forecast_rows import research_rows, unique_forecasts
from goblin_tracker import playable_rows
from model_comparison import MODELS, collect, summarize
from result_scopes import standard_playable_rows
from scripts.grading_audit_readonly import pregame, probability, sharp_records
from sports_api.results import prop_family
from sports_api.store import TursoReader

SIDES = ('MORE', 'LESS')
SHARP_BUCKETS = (
    ('🔥 Sharp +EV (54%+ · sharp side)', 'sharp'),
    ('✓ Sharp aligned (53.5%+ · model side)', 'model'),
    ('🎯 Pinnacle-backed (53.5%+ · sharp side)', 'sharp'),
    ('⚠️ Sharp opposition (<49% · model side)', 'model'),
)
LEG_FLAGS = ('Fantasy', 'REB LESS', 'Goblin', 'MC V1 60%+', 'Sharp opposition',
             'Sub-50% MORE', 'Other', 'Missing forecast')


def summary(results):
    wins = sum(win for win, _ in results)
    settled = len(results)
    errors = [(p - win) ** 2 for win, p in results if p is not None]
    return dict(settled=settled, wins=wins, losses=settled - wins,
                hit_rate=wins / settled if settled else None, brier_n=len(errors),
                brier=sum(errors) / len(errors) if errors else None)


def audit(reader, cutoff):
    grades = dict(reader.items('grade'))
    forecasts = reader.research_forecast_items()
    store = SimpleNamespace(items=lambda _: grades.items(), research_forecast_items=lambda: forecasts)
    all_rows = research_rows(store, deduplicate=lambda records, **_: records)
    by_id = {row['ID']: row for row in all_rows}
    rows = [by_id[key] for key, _ in unique_forecasts(forecasts)
            if by_id[key]['Game date'] <= cutoff]
    standard = standard_playable_rows(rows)
    goblin = playable_rows(rows)
    singles = defaultdict(list)
    sharp = defaultdict(list)
    for tier, cohort in (('Standard', standard), ('Goblin', goblin)):
        for side in SIDES:
            for bucket in ('Fantasy', 'REB', 'MC V1 60%+'):
                singles[tier, bucket, side]
        for row in cohort:
            side = row['Pick']
            if row['Grade status'] != 'FINAL' or row['Outcome'] not in ('WIN', 'LOSS') or not pregame(row):
                continue
            p = probability(row['Estimated hit probability'])
            stat = prop_family(row['Stat'])
            result = (int(row['Outcome'] == 'WIN'), p)
            if stat in ('Fantasy', 'REB'):
                singles[tier, stat, side].append(result)
            if row['Forecast model'] == 'player-game-mc-v1' and p is not None and p >= .60:
                singles[tier, 'MC V1 60%+', side].append(result)
            if tier != 'Standard':
                continue
            for track, label, win, price in sharp_records(row):
                if track != 'sharp':
                    continue
                basis = 'sharp' if 'sharp side' in label else 'model'
                scored_side = side
                if basis == 'sharp':
                    actual_more = float(row['Actual']) > float(row['Line'])
                    scored_side = 'MORE' if actual_more == bool(win) else 'LESS'
                sharp[label, basis, scored_side].append((win, price))
    for label, basis in SHARP_BUCKETS:
        for side in SIDES:
            sharp[label, basis, side]

    combo_grades = dict(reader.items('combo_grade'))
    combos = dict(reader.items('combo'))
    directions = defaultdict(list)
    composition = defaultdict(list)
    for key, combo in combos.items():
        day = combo.get('day')
        legs = combo.get('legs') or []
        state = (combo_grades.get(key) or {}).get('state')
        if not day or day > cutoff or not 2 <= len(legs) <= 6 or state not in ('ALL_HIT', 'MISSED'):
            continue
        size = len(legs)
        leg_sides = {leg.get('direction') for leg in legs}
        direction = ({'MORE': 'all-MORE', 'LESS': 'all-LESS'}.get(next(iter(leg_sides)))
                     if len(leg_sides) == 1 else 'mixed' if leg_sides <= set(SIDES) else None)
        direction = direction or 'unknown'
        has_goblin = any(str((leg.get('card') or {}).get('Line Type', '')).strip().lower() == 'goblin'
                         for leg in legs)
        line_type = combo_line_type(combo)
        cohort = 'Mixed with Goblin' if line_type == 'Mixed' and has_goblin else line_type
        result = (int(state == 'ALL_HIT'), None)
        directions[size, direction, cohort].append(result)
        flags = Counter()
        for leg in legs:
            row = by_id.get(leg.get('forecast_id'))
            card = leg.get('card') or {}
            side = leg.get('direction')
            stat = prop_family(str(card.get('Stat') or (row or {}).get('Stat') or ''))
            leg_flags = []
            if stat == 'Fantasy':
                leg_flags.append('Fantasy')
            if stat == 'REB' and side == 'LESS':
                leg_flags.append('REB LESS')
            if str(card.get('Line Type', '')).strip().lower() == 'goblin':
                leg_flags.append('Goblin')
            if row is None:
                leg_flags.append('Missing forecast')
            elif row['Pick'] == side:
                p = probability(row['Estimated hit probability'])
                if p is not None and p >= .60 and row['Forecast model'] == 'player-game-mc-v1':
                    leg_flags.append('MC V1 60%+')
                if p is not None and p < .50 and side == 'MORE':
                    leg_flags.append('Sub-50% MORE')
                if any(track == 'sharp' and 'Sharp opposition' in label
                       for track, label, _, _ in sharp_records(row)):
                    leg_flags.append('Sharp opposition')
            flags.update(leg_flags or ['Other'])
        for flag in LEG_FLAGS:
            composition[size, direction, cohort, flag, flags[flag]].append(result)

    ghost = dict(reader.items('shadow_hybrid'))
    v2 = dict(reader.items('shadow_mc_v2_forecasts'))
    shadow_frame, invalid, historical = collect(standard, grades, {}, ghost, v2)
    shadows = [
        dict(model=model, direction=side,
             **summarize(shadow_frame[(shadow_frame.Model == model) & (shadow_frame.Direction == side)]))
        for model in MODELS[2:] for side in SIDES
    ]
    return dict(
        through_date_pacific=cutoff,
        singles=[dict(tier=tier, bucket=bucket, direction=side, **summary(results))
                 for (tier, bucket, side), results in sorted(singles.items())],
        goblin_eligible_less=sum(row['Pick'] == 'LESS' for row in goblin),
        goblin_eligible_reb_less=sum(row['Pick'] == 'LESS' and prop_family(row['Stat']) == 'REB'
                                    for row in goblin),
        sharp=[dict(bucket=label, scored_side=basis, direction=side, **summary(results))
               for (label, basis, side), results in sorted(sharp.items())],
        standard_track_combos=[dict(size=size, direction=side, leg_tier=tier, **summary(results))
                               for (size, side, tier), results in sorted(directions.items())],
        combo_composition=[dict(size=size, direction=side, leg_tier=tier, flag=flag,
                                legs_with_flag=count, **summary(results))
                           for (size, side, tier, flag, count), results in sorted(composition.items())],
        shadows=shadows,
        shadow_saved_counts=dict(shadow_hybrid=len(ghost), shadow_mc_v2_forecasts=len(v2)),
        shadow_comparison_exclusions=dict(invalid=invalid, before_comparison_cutoff=historical),
        notes=['Composition flags can overlap. Each flag is tabulated separately by leg count.',
               'Standard track is the stored combo namespace. Leg tier is computed from saved legs.',
               'Combo rates use saved ALL_HIT and MISSED states. No combo Brier is inferred.',
               'Shadow namespace counts cover all saved dates. Scored rows use the cutoff.',
               'Shadow comparison exclusions include the analytical comparison rows.'],
    )


def main():
    cutoff = os.environ.get('AUDIT_THROUGH_DATE') or datetime.now(ZoneInfo('America/Los_Angeles')).date().isoformat()
    cutoff = date.fromisoformat(cutoff).isoformat()
    reader = TursoReader(os.environ['TURSO_DATABASE_URL'], os.environ['TURSO_READ_ONLY_TOKEN'])
    try:
        report = audit(reader, cutoff)
    except Exception:
        # Logs are public. A parser or network exception can contain a record or endpoint.
        raise SystemExit('Read-only audit failed during data loading or aggregation.') from None
    Path('combo-composition-summary.json').write_text(
        json.dumps(report, indent=2, allow_nan=False) + '\n', encoding='utf-8')
    print('Aggregate audit summary generated.')


if __name__ == '__main__':
    main()
