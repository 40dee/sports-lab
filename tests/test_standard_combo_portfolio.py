from collections import Counter

from standard_combo_portfolio import legs_key, saved_portfolio
from test_combo_regression import REF, env, populated


def test_persisted_cap_spans_sizes_modes_and_rebuilds():
    store = populated(18)
    env['update_combos'](store, True, REF)
    first = saved_portfolio(store, '2026-11-09')
    assert {combo['size'] for combo in first.values()} == set(range(2, 7))

    env['combo_research_suggestions'](store, 'standard', 6, REF)
    env['update_combos'](store, True, '2026-11-09T18:10:00Z')
    saved = saved_portfolio(store, '2026-11-09')
    assert all(saved[key] == combo for key, combo in first.items())
    usage = Counter(leg for combo in saved.values() for leg in legs_key(combo))
    assert max(usage.values()) <= 3
    assert len(saved) <= min(15, (18 + 1) // 2)
    assert len(usage) >= 12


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
