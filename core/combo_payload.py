"""Saved suggestions, paper Goblin pairs and tracked entries."""


from injury_news import card_news_key, live_status_for, read_live_posts
from goblin_tracker import NAMESPACE, combo_outcome, playable_rows, snapshot, suggested_pairs

from core.combo_evidence import (
    combo_directional_grade, combo_live_check, combo_money_result, combo_selection_revision,
    combo_selection_valid,
)
from core.combos import combo_hit_rates
from core.forecast_rows import research_rows
from core.goblin import leg_outcome
from core.slate import slate_day


def read_many(store, namespace, keys):
    reader = getattr(store, 'get_many', None)
    keys = tuple(dict.fromkeys(keys))
    if callable(reader):
        return reader(namespace, keys)
    return {key: store.get(namespace, key) for key in keys}


def suggestions(store, reference):
    day = slate_day(reference)
    saved = (store.get('combo_suggestions', day + ':standard:research')
             or store.get('combo_suggestions', day + ':standard') or {})
    sizes = saved.get('sizes') or {}
    keys = [key for size in range(2, 7) for key in sizes.get(str(size), ())]
    combos = read_many(store, 'combo', keys)
    posts = read_live_posts(store)
    output = []
    for key in keys:
        combo = combos.get(key)
        if (not combo or combo.get('selection_revision') != combo_selection_revision()
                or not combo_selection_valid(combo['legs'])):
            continue
        statuses = [(leg['card']['Player'], live_status_for(posts, *card_news_key(leg['card']), reference))
                    for leg in combo['legs']]
        if any(status == 'OUT' for _, status in statuses):
            continue
        valid, note = combo_live_check(store, combo, reference, board_ready=lambda *_: (True, ''))
        output.append({**combo, 'combo_id': key, 'ready': valid, 'review_note': note,
                       'injuries': [{'player': player, 'status': status} for player, status in statuses if status]})
    return output


def goblin_combos(store, reference):
    day = slate_day(reference)
    posts = read_live_posts(store)
    eligible = [row for row in playable_rows(research_rows(store))
                if live_status_for(posts, row['Player'], row['Start (UTC)'], reference) != 'OUT']
    pairs = sorted(store.items(NAMESPACE), key=lambda item: item[1]['created_at'], reverse=True)
    output = []
    forecasts = read_many(store, 'forecast', (leg['forecast_id'] for _, pair in pairs for leg in pair['legs']))
    grades = read_many(store, 'grade', (leg['forecast_id'] for _, pair in pairs for leg in pair['legs']))
    for rows in suggested_pairs(eligible, reference, day):
        option = snapshot(rows, reference, day)
        # A suggestion does not yet have a saved creation time.
        option.pop('created_at')
        legs = [
            {**leg, 'card': {'Player': row['Player'], 'Stat': row['Stat'], 'Line': row['Line'],
                             'Line Type': row['Line type'], 'Start (UTC)': row['Start (UTC)']},
             'direction': row['Pick'], 'projection': row['Projection'], 'outcome': 'PENDING'}
            for leg, row in zip(option['legs'], rows)
        ]
        output.append({**option, 'combo_id': option['id'], 'kind': 'suggestion', 'legs': legs,
                       'outcome': 'Pending'})
    for key, pair in pairs:
        legs = []
        for leg in pair['legs']:
            frozen = forecasts.get(leg['forecast_id']) or {}
            legs.append({**leg, 'direction': 'MORE', 'card': frozen.get('card') or {
                'Player': leg['player'], 'Stat': 'Fantasy Score', 'Line': leg['line'], 'Line Type': 'Goblin',
            }, 'projection': (frozen.get('result') or {}).get('projection'),
                         'outcome': leg_outcome(grades.get(leg['forecast_id']) or {})})
        output.append({**pair, 'combo_id': key, 'kind': 'saved', 'legs': legs,
                       'outcome': combo_outcome(pair, grades)})
    return output


def played_combos(store, reference):
    marks = sorted((record for _, record in store.items('combo_played') if record.get('active')),
                   key=lambda record: record.get('marked_at', ''), reverse=True)
    entries = [record for _, record in store.items('combo_actual')]
    keys = [record['combo_id'] for record in marks + entries]
    combos = read_many(store, 'combo', keys)
    saved_grades = read_many(store, 'combo_grade', (record['combo_id'] for record in entries))
    grades = read_many(store, 'grade', (leg['forecast_id'] for combo in combos.values() if combo
                                        for leg in combo['legs']))
    output = []
    for kind, records in (('marked', marks), ('actual', entries)):
        for record in records:
            key = record['combo_id']
            combo = combos.get(key)
            if not combo:
                continue
            grade = saved_grades.get(key) if kind == 'actual' else None
            if not grade:
                grade = combo_directional_grade(combo, grades, reference)
                grade.pop('graded_at')
            output.append({**combo, 'combo_id': key, 'kind': kind, 'entry': record, 'grade': grade,
                           'settlement': combo_money_result(record, grade) if kind == 'actual' else None})
    return output


def build_combos(store, reference, sections):
    builders = {'suggestions': suggestions, 'goblin': goblin_combos, 'played': played_combos}
    payload = {name: builder(store, reference) for name, builder in builders.items() if name in sections}
    combos = dict(store.items('combo'))
    combos.pop('dashboard:goblin-suggestions', None)
    rows = combo_hit_rates(combos, dict(store.items('combo_grade')), 'Standard + Goblin', 'All dates')
    counts = ('Full combo hits', 'Misses', 'Settled combos', 'Pending', 'Tie / DNP review')
    by_size = [{'tier': tier, **row,
                'Hit rate': row['Full combo hits'] / row['Settled combos'] if row['Settled combos'] else None}
               for tier, row in rows]
    payload['hit_rates'] = []
    for tier in ('Standard', 'Goblin'):
        matching = [row for row in by_size if row['tier'] == tier]
        summary = {field: sum(row[field] for row in matching) for field in counts}
        total = summary['Settled combos']
        payload['hit_rates'].append({'tier': tier, **summary,
                                     'Hit rate': summary['Full combo hits'] / total if total else None})
    if 'hit_rates_by_size' in sections:
        payload['hit_rates_by_size'] = by_size
    return payload
