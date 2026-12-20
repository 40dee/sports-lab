"""Read-only summaries over the existing combo grades and research cohorts."""

import pandas as pd


def combo_results_rows(store):
    combos,grades=dict(store.items('combo')),dict(store.items('combo_grade'))
    cohorts=store.items('combo_cohort')
    rows=[]
    for _,cohort in cohorts:
        for policy,keys in cohort['policies'].items():
            for key in keys:
                c=combos.get(key); g=grades.get(key,{})
                if c: rows.append({'Day':c['day'],'Size':c['size'],'Policy':policy,
                    'Result':g.get('state','PENDING'),'Wins':g.get('wins',0),
                    'Legs':len(c['legs']),'Combo ID':key})
    return rows


def combo_pattern_rows(store,cohort_rows):
    from collections import defaultdict
    buckets=defaultdict(dict)
    grades=dict(store.items('grade'))
    combos=dict(store.items('combo'))
    for row in cohort_rows:
        combo=combos[row['Combo ID']]
        for leg in combo['legs']:
            outcome=(grades.get(leg['forecast_id']) or {}).get('outcome')
            if outcome not in ('WIN','LOSS'):continue
            key=leg['forecast_id']
            for label in ('Direction: '+leg['direction'],'Stat: '+leg['stat_group'],
                          'Tier: '+str(leg['card'].get('Line Type'))):
                buckets[label][key]=outcome
        if row['Result'] in ('ALL_HIT','MISSED'):
            games=len({leg['event_id'] for leg in combo['legs']})
            label='Combo exposure: '+('Separate games' if games==combo['size'] else 'Shared game')
            buckets[label][combo['id']]=row['Result']
    return [{'Pattern':label,'Unique records':len(values),
             'Hit / all-hit rate':sum(v in ('WIN','ALL_HIT') for v in values.values())/len(values)}
            for label,values in sorted(buckets.items())]


def combo_hit_rate_summary(rows):
    summaries=[];seen=set();unique=[]
    for row in rows:
        key=row.get('Combo ID')
        if key and key in seen:continue
        if key:seen.add(key)
        unique.append(row)
    for size in range(2,7):
        group=[r for r in unique if r.get('Size')==size]
        hits=sum(r.get('Result')=='ALL_HIT' for r in group)
        misses=sum(r.get('Result')=='MISSED' for r in group)
        decided=hits+misses
        summaries.append({'Players':size,'Full combo hits':hits,'Misses':misses,
            'Settled combos':decided,'Hit rate':f'{hits/decided:.1%}' if decided else '—',
            'Pending':sum(r.get('Result','PENDING')=='PENDING' for r in group),
            'Tie / DNP review':sum(r.get('Result')=='VOID_REVIEW' for r in group),
            'Days':len({r['Day'] for r in group})})
    return summaries


def combo_line_type(combo):
    tiers={str(leg.get('card',{}).get('Line Type','')).strip().lower() for leg in combo.get('legs',[])}
    tiers={'standard' if tier=='regular' else tier for tier in tiers}
    if not tiers or not tiers<={'standard','goblin','demon'}:return 'Unverified'
    return next(iter(tiers)).title() if len(tiers)==1 else 'Mixed'


def combo_playable_result_tier(combo, tier):
    legs = combo.get('legs') or []
    if not legs:
        return False
    for leg in legs:
        line_type = str(leg.get('card', {}).get('Line Type', '')).strip().lower()
        direction = str(leg.get('direction', '')).strip().upper()
        if line_type not in ('standard', 'regular', 'goblin'):
            return False
        if direction not in ('MORE', 'LESS') or (line_type == 'goblin' and direction != 'MORE'):
            return False
    return tier == 'All Playable' or combo_line_type(combo) == tier


def combo_tier_result_rows(combos, grades, tier, policy, ranking_version, all_saved=False):
    # Freeze the first available three options per day/size/tier/policy/version.
    # Later rebuilds and hindsight winners must not inflate the record.
    groups={};rows=[]
    ordered=sorted(combos.items(),key=lambda item:(str(item[1].get('created_at','')),
        -float(item[1].get('ranking_score') or 0),item[0]))
    for key,combo in ordered:
        version=(combo.get('ranking_model') or {}).get('version','original-gap-v1')
        if combo.get('policy')!=policy or not (combo_line_type(combo)==tier if tier=='Demon' else combo_playable_result_tier(combo,tier)) or version!=ranking_version:continue
        group=(combo.get('day'),combo.get('size'),combo_line_type(combo))
        if not all_saved and groups.get(group,0)>=3:continue
        groups[group]=groups.get(group,0)+1
        grade=grades.get(key) or {}
        rows.append({'Combo ID':key,'Day':combo['day'],'Size':combo['size'],
            'Result':grade.get('state','PENDING')})
    return rows


def combo_hit_rates(combos, combo_grades, tier, date):
    """Return the populated size groups in compact display order."""
    paired = tier == 'Standard + Goblin'
    tiers = ('Standard', 'Goblin') if paired else (tier,)
    rows_by_tier = {label: [] for label in tiers}
    for key, combo in combos.items():
        if date != 'All dates' and combo.get('day') != date:
            continue
        label = combo_line_type(combo) if paired else tier
        if label in rows_by_tier and combo_playable_result_tier(combo, label):
            rows_by_tier[label].append({'Combo ID': key, 'Day': combo['day'], 'Size': combo['size'],
                'Result': (combo_grades.get(key) or {}).get('state', 'PENDING')})
    summaries_by_tier = [combo_hit_rate_summary(rows_by_tier[label]) for label in tiers]
    summaries = [(label, summary) for group in zip(*summaries_by_tier)
                 if any(summary['Days'] for summary in group)
                 for label, summary in zip(tiers, group)]
    return summaries


def combo_research_summary(df):
    """Aggregate the full research cohort by size and policy."""
    if df.empty:
        return [], None
    settled=df[df['Result'].isin(['ALL_HIT','MISSED'])]
    summary=[]
    for (size,policy),group in df.groupby(['Size','Policy']):
        final=group[group['Result'].isin(['ALL_HIT','MISSED'])]
        summary.append({'Players':int(size),'Policy':policy,'All hit':int((final['Result']=='ALL_HIT').sum()),
            'Missed':int((final['Result']=='MISSED').sum()),'Pending / void review':len(group)-len(final),
            'All-hit rate':None if final.empty else float((final['Result']=='ALL_HIT').mean()),'Days':group['Day'].nunique()})
    chart = None
    if not settled.empty:
        chart=settled.assign(hit=settled['Result'].eq('ALL_HIT').astype(float)).groupby(['Size','Policy'],as_index=False)['hit'].mean()
    return summary, chart
