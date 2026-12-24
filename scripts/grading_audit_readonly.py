"""Aggregate frozen grading evidence without importing Streamlit or writing to Turso."""
import csv
import json
import os
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from itertools import chain
from pathlib import Path
from zoneinfo import ZoneInfo

from core.forecast_rows import research_rows
from goblin_tracker import combo_outcome, playable_rows
from market_compare import BOOK_WEIGHTS
from result_scopes import sharp_market_breakdowns, standard_playable_rows, timestamp
from sports_api.results import prop_family
from sports_api.store import TursoReader

BASELINES = {'Standard': (6838, .508043, .253459), 'Goblin': (1224, .701797, .226101)}
WINDOWS = {'7d': 7, '14d': 14, '30d': 30, 'prior 14d': 14, 'lifetime': None}


def probability(value):
    try:
        p = float(value)
        return p if not isinstance(value, bool) and 0 <= p <= 1 else None
    except (ValueError, TypeError):
        return None


def pregame(row):
    created, start = (timestamp(row.get(key)) for key in ('Created (UTC)', 'Start (UTC)'))
    return bool(created and start and created < start)


def summarize(groups, end):
    output = []
    for (track, group, stat), records in sorted(groups.items()):
        lifetime_rate = None
        summaries = []
        for window, days in reversed(list(WINDOWS.items())):
            upper = end - timedelta(days=14) if window == 'prior 14d' else end
            lower = (upper - timedelta(days=days - 1)).isoformat() if days else ''
            selected = [(d, w, p) for d, w, p in records if lower <= d <= upper.isoformat()]
            scored = [(w, p) for _, w, p in selected if p is not None]
            n = len(selected)
            wins = sum(w for _, w, _ in selected)
            rate = wins / n if n else None
            if window == 'lifetime':
                lifetime_rate = rate
            brier = sum((p-w)**2 for w, p in scored)/len(scored) if scored else None
            item = dict(track=track, group=group, stat=stat, window=window,
                        from_date=lower or min((d for d, _, _ in selected), default=None),
                        through_date=upper.isoformat(), settled=n, wins=wins, losses=n-wins,
                        hit_rate=rate, brier=brier, brier_n=len(scored), low_sample=n < 30,
                        delta_hit_vs_lifetime=rate-lifetime_rate if rate is not None and lifetime_rate is not None else None)
            if track == 'singles' and window == 'lifetime':
                bn, br, bb = BASELINES[group]
                item.update(baseline_n=bn, baseline_hit_rate=br, baseline_brier=bb,
                            delta_n=n-bn, delta_hit_rate=rate-br if rate is not None else None,
                            delta_brier=brier-bb if brier is not None else None)
            summaries.append(item)
            if track in ('model', 'matched model'):
                bins = defaultdict(list)
                for w,p in scored:
                    bins[min(19, int(p*20))].append((w,p))
                for bucket, values in sorted(bins.items()):
                    summaries.append(dict(track='model calibration', group=group, stat=stat, window=window,
                                          from_date=item['from_date'], through_date=item['through_date'],
                                          probability_bin=f'{bucket*5}–{bucket*5+5}%', settled=len(values),
                                          mean_probability=sum(p for _,p in values)/len(values),
                                          hit_rate=sum(w for w,_ in values)/len(values), low_sample=len(values)<30))
        output.extend(summaries)
    return output


def sharp_records(row):
    memberships = sharp_market_breakdowns([row])
    market = row.get('Market')
    if not isinstance(market, dict):
        return
    books = market.get('books', [])
    more = probability(market.get('more'))
    less = probability(market.get('less'))
    if more is None or less is None or abs(more+less-1) > 1e-6:
        return
    if 'books' in market:
        if not isinstance(books, list) or not books:
            return
        pairs = [(probability(b.get('more')), probability(b.get('less')), BOOK_WEIGHTS.get(b.get('book'), 1.0)) for b in books]
        if any(m is None or l is None or abs(m+l-1)>1e-6 for m,l,_ in pairs):
            return
        more = sum(m*w for m,_,w in pairs)/sum(w for _,_,w in pairs)
        less = 1-more
    probs = {'MORE': more, 'LESS': less}
    offered = row.get('Available sides')
    if not isinstance(offered, (list, tuple)) or any(side not in probs for side in offered):
        offered = ('MORE','LESS') if str(row.get('Line type','')).lower() in ('standard','regular') else ()
    best = max(offered, key=probs.get) if offered else None
    for result in memberships:
        label = result['Category']
        side = best if 'sharp side' in label else row.get('Pick')
        p = probs[side]
        yield 'sharp', label, result['Wins'], p
        if 'Pinnacle-backed' in label or 'Sharp aligned' in label:
            for cutoff in (.535, .54, .55, .56, .575, .60):
                if p >= cutoff:
                    yield 'sharp threshold', f'{label.split(" (")[0]} ≥ {cutoff:.1%}', result['Wins'], p


def audit(store, end):
    rows = [r for r in research_rows(store) if str(r['Platform']).lower() == 'prizepicks']
    standard = standard_playable_rows(rows)
    goblin = playable_rows(rows)
    groups = defaultdict(list)
    quality = Counter()
    for tier, cohort in (('Standard', standard), ('Goblin', goblin)):
        groups['singles', tier, 'All']
        for row in cohort:
            day = row['Game date']
            model = row.get('Forecast model') or 'Analytical (unlabeled Results default)'
            stat = prop_family(row['Stat'])
            stat = 'PRA' if stat == 'AST + PTS + REB' else stat
            quality[' | '.join((tier, str(model), stat, str(row['Outcome'])))] += 1
            if day == 'Unknown' or not pregame(row) or row['Grade status'] != 'FINAL' or row['Outcome'] not in ('WIN','LOSS'):
                continue
            w = int(row['Outcome'] == 'WIN')
            p = probability(row['Estimated hit probability'])
            groups['singles',tier,'All'].append((day,w,p))
            for label in (stat, 'All'):
                groups['model',str(model),label].append((day,w,p))
                groups['model',str(model)+' / '+tier,label].append((day,w,p))
            analytical = row.get('Analytical forecast')
            if model == 'player-game-mc-v1' and isinstance(analytical, dict):
                side = analytical.get('direction')
                offered = row.get('Available sides')
                actual = row.get('Actual')
                line = row.get('Line')
                ap = probability(analytical.get('probability'))
                if (side in ('MORE', 'LESS') and (not isinstance(offered, (list, tuple)) or side in offered)
                        and ap is not None and p is not None and actual is not None and actual != line):
                    for label in (stat, 'All'):
                        groups['matched model', 'MC V1', label].append((day, w, p))
                        groups['matched model', 'Analytical', label].append(
                            (day, int((float(actual) > float(line)) == (side == 'MORE')), ap))
            if tier == 'Standard':
                for track,label,win,prob in sharp_records(row):
                    groups[track,label,'All'].append((day,win,prob))
    grade = dict(store.items('grade'))
    combo_grade = dict(store.items('combo_grade'))
    combos = dict(store.items('combo'))
    goblin_combos = dict(store.items('goblin_combo'))
    for track, records in (('Standard', combos), ('Goblin', goblin_combos)):
        for key, combo in records.items():
            legs = combo.get('legs') or []
            day = combo.get('day')
            if not day or not 2 <= len(legs) <= 6:
                continue
            state = (combo_grade.get(key, {}).get('state') if track == 'Standard'
                     else combo_outcome(combo, grade)) or 'PENDING'
            policy = str(combo.get('policy') or 'Unspecified')
            quality[f'Combo | {track} | {len(legs)} | {policy} | {state}'] += 1
            if state in ('ALL_HIT','MISSED','Full hit','Miss'):
                for label in (policy, 'All policies'):
                    groups['combo',f'{track} / {label}',str(len(legs))].append(
                        (day,int(state in ('ALL_HIT','Full hit')),None))
    snapshots = dict(store.items('combo_suggestions'))
    latest_day = max((k[:10] for k in snapshots if k.endswith((':standard', ':standard:research'))), default='')
    active = {key: value for key,value in snapshots.items()
              if key in (latest_day+':standard', latest_day+':standard:research')}
    linked = {key: set(chain.from_iterable((value.get('sizes') or {}).values())) for key,value in active.items()}
    historical = {key for key,combo in combos.items() if combo.get('legs') and combo.get('day') == latest_day}
    portfolio = {key for key in historical if key.startswith('std-diversified:')}
    union = set().union(*linked.values())
    return dict(as_of=end.isoformat(), metrics=summarize(groups,end), quality=dict(quality),
                raw_prizepicks_outcomes=dict(Counter(str(r['Outcome']) for r in rows)),
                slot_audit=dict(day=latest_day or None, stored=len(historical),
                                diversified_stored=len(portfolio), linked_existing=len(union & historical),
                                unlinked=len(historical-union), diversified_unlinked=len(portfolio-union),
                                by_snapshot={key:dict(created_at=active[key].get('created_at'),
                                    by_size={size:len(set(ids) & historical) for size,ids in active[key].get('sizes',{}).items()},
                                    missing_record_count=len(ids-set(combos))) for key,ids in linked.items()}),
                notes=['Stored unlinked records are not necessarily stale.',
                       'Sharp Brier scores frozen sportsbook probabilities on the side each bucket grades.',
                       'Goblin baseline provenance remains unverified without the original frozen cohort.',
                       'Baseline deltas are descriptive; current saved history may use a different cohort.',
                       'Unlabeled forecasts are reported under the Results Analytical default, separately from explicit engine tags.',
                       'Threshold sweeps are descriptive and use overlapping samples.'])


def main():
    end = datetime.now(ZoneInfo('America/Los_Angeles')).date()
    report = audit(TursoReader(os.environ['TURSO_DATABASE_URL'], os.environ['TURSO_READ_ONLY_TOKEN']), end)
    destination = Path('grading-audit')
    destination.mkdir(exist_ok=True)
    (destination/'audit.json').write_text(json.dumps(report, indent=2, allow_nan=False)+'\n')
    rows = report['metrics']
    fields = sorted(set().union(*(row.keys() for row in rows))) if rows else ['track']
    with (destination/'metrics.csv').open('w', newline='') as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)
    for row in rows:
        print(json.dumps(row, allow_nan=False))
    print(json.dumps({key: value for key, value in report.items() if key != 'metrics'}, allow_nan=False))


if __name__ == '__main__':
    main()
