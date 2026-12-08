import ast
from pathlib import Path
import unittest
import test_combo_regression as fixtures
from streamlit.testing.v1 import AppTest

node=next(n for n in fixtures.tree.body if isinstance(n,ast.FunctionDef) and n.name=='mark_combo_played')
env=dict(fixtures.env)
exec(compile(ast.Module(body=[node],type_ignores=[]),str(fixtures.SOURCE),'exec'),env)


def populated():
    store=fixtures.populated(2)
    pool,_=fixtures.env['combo_pool'](store,fixtures.REF)
    combo=fixtures.env['combo_snapshot'](pool,'balanced-v1',fixtures.REF)
    store.put('combo',combo['id'],combo)
    return store,combo


class PlayedTests(unittest.TestCase):
    def test_mark_is_persistent_reversible_and_separate_from_money_and_paper_grades(self):
        store,combo=populated()
        before=store.get('combo',combo['id'])
        first=env['mark_combo_played'](store,combo['id'],True,'2026-11-11T18:00Z')
        second=env['mark_combo_played'](store,combo['id'],True,'2026-11-11T18:01Z')
        self.assertEqual(first['marked_at'],second['marked_at'])
        self.assertEqual(len(store.items('combo_played')),1)
        self.assertEqual(store.get('combo',combo['id']),before)
        self.assertEqual(store.items('combo_actual'),[])
        self.assertEqual(store.items('combo_grade'),[])
        env['mark_combo_played'](store,combo['id'],False)
        self.assertFalse(store.get('combo_played',combo['id'])['active'])
        with self.assertRaises(ValueError):env['mark_combo_played'](store,'missing')

    def test_played_history_shows_frozen_legs_and_outcomes_without_undo_or_payout_form(self):
        store, combo = populated()
        env['mark_combo_played'](store, combo['id'])
        for leg, should_win in zip(combo['legs'], (True, False)):
            line = leg['card']['Line']
            above = (leg['direction'] == 'MORE') == should_win
            actual = line + 1 if above else line - 1
            store.put('grade', leg['forecast_id'], {
                'status': 'FINAL', 'outcome': 'WIN' if should_win else 'LOSS', 'actual': actual,
            })

        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'app.py'), default_timeout=60).run()
        app.session_state['_sports_lab_offline_records_v1'].update(store.records)
        app.button_group(key='sports_lab_page_buttons').set_value('Combos').run()
        app.button_group(key='combo_mode').set_value('Played entries').run()

        self.assertFalse(app.exception, list(app.exception))
        entry = next(x.value for x in app.markdown if '<strong>2-player entry</strong>' in x.value)
        self.assertIn('1/2 hit', entry)
        self.assertIn('>Missed</strong>', entry)
        for leg, mark in zip(combo['legs'], ('✓', '✕')):
            with self.subTest(player=leg['card']['Player']):
                player_row = entry.split(f"<strong>{leg['card']['Player']}</strong>", 1)[1].split('</span>', 1)[0]
                self.assertIn(f"{leg['direction']} {leg['card']['Line']}", player_row)
                self.assertIn(mark, player_row)
        self.assertFalse(any(b.label == 'Confirm platform return' for b in app.button))
        self.assertFalse(any((b.key or '').startswith('quick_played_played_') or 'undo' in b.label.lower()
                             for b in app.button))
