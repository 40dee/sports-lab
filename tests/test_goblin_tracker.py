import unittest
from pathlib import Path

from goblin_tracker import combo_outcome, playable_rows, single_summary, snapshot
from result_scopes import timestamp


class TestGoblinTracker(unittest.TestCase):
    def setUp(self):
        self.day = '2026-12-15'
        self.now = timestamp('2026-12-15T23:00:00Z')
        self.first = {
            'ID': 'one', 'Event': 'game-1', 'Player': 'First Player', 'Platform': 'PrizePicks',
            'Stat': 'Fantasy Score', 'Line type': 'Goblin', 'Line': 20.5, 'Pick': 'MORE',
            'Selectable': True, 'Available sides': ['MORE'], 'Game date': self.day,
            'Created (UTC)': '2026-12-15T22:00:00Z', 'Start (UTC)': '2026-12-16T01:00:00Z',
        }
        self.second = dict(self.first, ID='two', Event='game-2', Player='Second Player')

    def test_scope_requires_an_offered_selectable_pregame_goblin_more(self):
        rejected = [
            {'Pick': 'LESS'}, {'Line type': 'Demon'}, {'Stat': 'Points'}, {'Selectable': False},
            {'Available sides': None}, {'Available sides': ['LESS']},
            {'Created (UTC)': self.first['Start (UTC)']},
        ]
        rows = [dict(self.first, **changes) for changes in rejected]
        self.assertEqual(playable_rows([*rows, self.first, self.first]), [self.first])

    def test_pair_is_frozen_once_and_requires_distinct_upcoming_games(self):
        first = snapshot([self.first, self.second], self.now, self.day)
        reverse = snapshot([self.second, self.first], self.now, self.day)
        self.assertEqual(first['id'], reverse['id'])
        self.assertEqual(first['legs'][0]['line'], 20.5)
        with self.assertRaises(ValueError):
            snapshot([self.first, dict(self.second, Event='game-1')], self.now, self.day)
        with self.assertRaises(ValueError):
            snapshot([self.first, self.second], timestamp(self.first['Start (UTC)']), self.day)

    def test_grading_distinguishes_pending_review_hits_and_misses(self):
        pair = snapshot([self.first, self.second], self.now, self.day)
        win = {'outcome': 'WIN', 'status': 'FINAL'}
        for grade, expected in (
            ({'outcome': 'WIN'}, 'Pending'),
            ({'outcome': 'DNP', 'status': 'DNP'}, 'Review'),
            ({'outcome': 'TIE', 'status': 'FINAL'}, 'Review'),
            ({'outcome': 'LOSS', 'status': 'FINAL'}, 'Miss'),
            (win, 'Full hit'),
        ):
            with self.subTest(expected=expected):
                self.assertEqual(combo_outcome(pair, {'one': win, 'two': grade}), expected)
        self.assertEqual(single_summary([
            dict(self.first, **{'Outcome': 'WIN', 'Grade status': 'FINAL', 'Estimated hit probability': .5}),
            dict(self.second, **{'Outcome': 'WIN'}),
        ]), (1, 0, 1, 0, .25))

    def test_same_saved_pair_grade_renders_in_combos_and_compare(self):
        from streamlit.testing.v1 import AppTest

        app = AppTest.from_file(str(Path(__file__).resolve().parents[1] / 'app.py'), default_timeout=60).run()
        pair = snapshot([self.first, self.second], self.now, self.day)
        app.session_state['_sports_lab_offline_records_v1'].update({
            ('goblin_combo', pair['id']): pair,
            ('grade', 'one'): {'outcome': 'WIN', 'status': 'FINAL'},
            ('grade', 'two'): {'outcome': 'LOSS', 'status': 'FINAL'},
        })

        app.button_group(key='sports_lab_page_buttons').set_value('Combos').run()
        app.button_group(key='combo_mode').set_value('Goblin Combos').run()
        self.assertFalse(app.exception, list(app.exception))
        self.assertEqual(app.dataframe[-1].value.iloc[0]['Result'], 'Miss')

        app.button_group(key='sports_lab_page_buttons').set_value('Compare').run()
        app.button_group(key='compare_goblin_view').set_value('Goblin MORE').run()
        self.assertFalse(app.exception, list(app.exception))
        self.assertEqual(app.dataframe[-1].value.iloc[0]['Result'], 'Miss')
