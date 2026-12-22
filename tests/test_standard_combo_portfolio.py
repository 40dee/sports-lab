from collections import Counter
from copy import deepcopy

from standard_combo_portfolio import legs_key, portfolio_id, saved_portfolio
from test_combo_regression import REF, env, populated


def test_full_history_does_not_fill_current_suggestion_slots():
    store = populated(18)
    env['update_combos'](store, True, REF)
    day = '2026-11-09'
    first = saved_portfolio(store, day)
    assert {combo['size'] for combo in first.values()} == set(range(2, 7))

    # Start with a full, unlinked historical portfolio with different lines.
    archived = populated(18)
    seed = next(iter(first.values()))
    for index in range(15):
        old = deepcopy(seed)
        old['legs'][0]['card']['Line'] += index + 1
        key = portfolio_id(old)
        old['id'] = key
        archived.put('combo', key, old, immutable=True)
    history = saved_portfolio(archived, day)

    snapshot, generated = env['combo_save_standard_suggestions'](
        archived, env['combo_clock'](REF), 'research',
    )
    saved = saved_portfolio(archived, day)
    linked = [key for keys in snapshot['sizes'].values() for key in keys]
    assert generated > 0
    assert all(saved[key] == combo for key, combo in history.items())
    assert all(snapshot['sizes'][str(size)] for size in range(2, 7))
    assert set(linked).isdisjoint(history)
    assert len(linked) <= snapshot['slate_budget'] <= 15
    usage = Counter(leg for key in linked for leg in legs_key(saved[key]))
    assert max(usage.values()) <= 3

    repeated, generated = env['combo_save_standard_suggestions'](
        archived, env['combo_clock'](REF), 'research',
    )
    assert repeated['sizes'] == snapshot['sizes']
    assert generated == 0


def test_thin_slate_saves_its_only_valid_combo():
    store = populated(2)
    env['update_combos'](store, True, REF)
    saved = saved_portfolio(store, '2026-11-09')
    assert len(saved) == 1
    assert next(iter(saved.values()))['size'] == 2


def test_verified_check_can_build_before_final_hour_without_extending_freshness():
    store = populated(18)
    board = store.get('board', 'board')
    for card in board['v4_rows']:
        forecast_id = env['identity'](card)
        forecast = store.get('forecast', forecast_id)
        card['Odds checked (UTC)'] = '2026-11-09T17:00:00Z'
        card['Start (UTC)'] = '2026-11-09T19:15:00Z'
        forecast['card'].update(card)
        store.put('forecast', forecast_id, forecast)
    store.put('board', 'board', board)

    snapshot, generated = env['combo_save_standard_suggestions'](
        store, env['combo_clock'](REF), 'verified',
    )
    assert snapshot['eligible_players'] == 18
    assert generated > 0

    snapshot, generated = env['combo_save_standard_suggestions'](
        store, env['combo_clock']('2026-11-09T18:15:00Z'), 'verified',
    )
    assert snapshot['eligible_players'] == generated == 0
    assert snapshot['excluded']['Line source missing or stale'] == 18
