import ast
import copy
from pathlib import Path
import unittest
import pandas as pd
from streamlit.testing.v1 import AppTest
import test_combo_regression as fixtures

class FantasyParityTests(unittest.TestCase):
    def test_six_stat_history_scoring_requires_complete_components(self):
        source=Path(fixtures.SOURCE).read_text();tree=ast.parse(source)
        env={'pd':pd}
        for name in ('fantasy_weights','market_columns','score_frame'):
            node=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name==name][-1]
            exec(compile(ast.Module(body=[node],type_ignores=[]),str(fixtures.SOURCE),'exec'),env)
        card={'Platform':'prizepicks','Period':'result','Stat':'Fantasy Score'}
        frame=pd.DataFrame([{'PTS':20,'REB':10,'AST':5,'STL':2,'BLK':1,'TOV':3},
                            {'PTS':20,'REB':10,'AST':5,'STL':None,'BLK':1,'TOV':3}])
        result=env['score_frame'](frame,card)
        self.assertAlmostEqual(result.iloc[0],45.5)
        self.assertTrue(pd.isna(result.iloc[1]))

    def test_fantasy_results_have_date_dropdown_separate_record_and_research_link(self):
        store=fixtures.populated(1);board=store.get('board','board');card=board['v4_rows'][0]
        old=store.get('forecast',fixtures.env['identity'](card))
        card.update({'Stat':'Fantasy Score','Stat Key':'fantasy_score','Period':'result'})
        key=fixtures.env['identity'](card)
        old.update(id=key,card=copy.deepcopy(card))
        store.put('forecast',key,old)
        store.put('grade',key,{'status':'FINAL','outcome':'WIN','actual':45.5})
        store.put('board','board',board)
        app=AppTest.from_string(Path(fixtures.SOURCE).read_text().replace('\nrender_app_pages()\n','\nrender_fantasy_plays(workflow,st)\n'),default_timeout=60).run()
        app.session_state['_sports_lab_offline_records_v1']=store.records
        app.session_state['sports_lab_page_buttons']='Fantasy'
        app.session_state['fantasy_view_buttons_v2']='Results'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertTrue(any(x.label=='Game day · Pacific' for x in app.selectbox))
        self.assertFalse(any(x.label=='Game day · Pacific' for x in app.get('pills')))
        self.assertTrue(any('1 green · 0 red' in x.value for x in app.caption))
        self.assertTrue(any(x.key=='fantasy_research_'+key and x.label.strip()=='Player 0' for x in app.button))
        self.assertTrue(any(x.label=='Fantasy directional hit rate' and x.value=='100.0%' for x in app.metric))


    def test_live_fantasy_renders_exact_shadow_pick_without_primary_forecast(self):
        from live_mc_v1 import VERSION

        current = pd.Timestamp.now(tz='UTC')
        start = (current.tz_convert('America/Los_Angeles').normalize() + pd.DateOffset(days=1)
                 - pd.Timedelta(seconds=1)).tz_convert('UTC').isoformat()
        card = {
            'Decoded': True, 'Platform': 'prizepicks', 'Fixture ID': 'fantasy-game',
            'Game': 'Spurs vs Grizzlies', 'Player': 'Fantasy Player',
            'Stat': 'Fantasy Score', 'Stat Key': 'fantasy_score', 'Period': 'result',
            'Line': 31.5, 'Line Type': 'Standard', 'Available Sides': ['MORE', 'LESS'],
            'Start (UTC)': start, 'Odds checked (UTC)': current.isoformat(),
            'Raw Handicap': 31.5, 'Direction': 'MORE', 'Line Status': 'active',
            'Odds': None, 'Market ID': 'fantasy', 'Outcome ID': 'more', 'Player ID': '1',
        }
        unmatched = dict(card, Player='Wrong Line Player', Line=32.5)
        alternate = dict(unmatched, Line=30.5)
        key = fixtures.env['identity'](card)
        alternate_key = fixtures.env['identity'](alternate)
        shadow = {
            'forecast_id': key, 'version': VERSION, 'line': 31.5, 'player': card['Player'],
            'game': card['Game'], 'stat': 'fantasy score', 'start': start,
            'generated_at': (current - pd.Timedelta(minutes=1)).isoformat(),
            'direction': 'MORE', 'simulated_probability': .31,
            'conditional_more': .31, 'conditional_less': .69,
        }
        app = AppTest.from_file(str(fixtures.SOURCE), default_timeout=60)
        app.session_state['_sports_lab_offline_records_v1'] = {
            ('board', 'board'): {
                'v4_rows': [dict(card, **{'Line Type': 'Goblin'}), card, unmatched],
                'v4_summary': [], 'v4_errors': [],
                'v4_scan_at': current.isoformat(),
            },
            ('monte_carlo_results', f'{VERSION}:{key}'): shadow,
            ('monte_carlo_results', f'{VERSION}:{alternate_key}'): dict(
                shadow, forecast_id=alternate_key, line=30.5, player=alternate['Player'],
            ),
        }
        app.session_state['plays_clean_stat'] = 'Fantasy'
        app.run()
        self.assertFalse(app.exception, list(app.exception))
        rendered = '\n'.join(markdown.value for markdown in app.markdown)
        self.assertIn('Fantasy Player', rendered)
        self.assertIn('Line 31.5', rendered)
        self.assertIn('↓ LESS', rendered)
        self.assertIn('69%', rendered)
        self.assertIn('Model: MC V1', rendered)
        self.assertNotIn('Wrong Line Player', rendered)

        app.button(key='detail_' + key).click().run()
        self.assertFalse(app.exception, list(app.exception))
        detail = '\n'.join(markdown.value for markdown in app.markdown)
        self.assertIn('↓ LESS 31.5', detail)
        self.assertIn('69%', detail)
        self.assertIn('Model: MC V1', detail)

        app.button(key='back_to_plays').click().run()
        self.assertFalse(app.exception, list(app.exception))
        self.assertEqual(app.session_state['plays_clean_stat'], 'Fantasy')
        self.assertIn('Model: MC V1', '\n'.join(markdown.value for markdown in app.markdown))
