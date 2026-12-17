from pathlib import Path
import unittest
from streamlit.testing.v1 import AppTest

class NavigationTests(unittest.TestCase):
    def test_partial_import_holds_all_three_pick_views(self):
        import pandas as pd
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        day=pd.Timestamp.now(tz='America/Los_Angeles').date().isoformat()
        stamp=pd.Timestamp.now(tz='UTC').isoformat()
        app.session_state['_sports_lab_offline_records_v1']={
            ('board_run',day):{'stage':'preparing','import_complete':False,'started_at':stamp},
            ('board_download',day):{'games_total':10,'games_done':4,'games_with_lines':4,'lines':100,'state':'partial'},
            ('preparation','last'):{'run_at':stamp,'total':100,'ready':25,'pending':70,'unavailable':5}}
        for page in ('Plays','Combos'):
            app.session_state['sports_lab_page_buttons']=page
            app.run()
            self.assertFalse(app.exception,list(app.exception))
            self.assertTrue(any('picks are waiting for the complete board' in x.value for x in app.info))
            self.assertFalse(any('combo_option_' in str(x) for x in app.markdown))

    def test_more_only_less_card_is_a_pass_without_changing_projection(self):
        import pandas as pd
        import test_combo_regression as fixtures
        store=fixtures.populated(1)
        current=pd.Timestamp.now(tz='UTC')
        start=current.tz_convert('America/Los_Angeles').normalize()+pd.DateOffset(days=1)-pd.Timedelta(microseconds=1)
        board=store.get('board','board');card=board['v4_rows'][0]
        frozen=store.get('forecast',fixtures.env['identity'](card))
        card.update({'Start (UTC)':start.tz_convert('UTC').isoformat(),
                     'Odds checked (UTC)':current.isoformat(),'Period':'result',
                     'Line Type':'Demon','Available Sides':['MORE']})
        key=fixtures.env['identity'](card)
        frozen.update(id=key,card=dict(card))
        frozen['result'].update(direction='LESS',projection=0.49)
        store.put('forecast',key,frozen)
        store.put('board','board',board)
        store.put('board_run',fixtures.env['slate_day'](current),
            {'stage':'finished','import_complete':True,'board_scan_at':board.get('v4_scan_at')})
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        app.session_state['_sports_lab_offline_records_v1']=store.records
        app.session_state['v4_rows']=board['v4_rows']
        app.session_state['sports_lab_page_buttons']='Plays'
        app.session_state['mobile_tier']='Demon'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        cards=[item.value for item in app.markdown if 'sl-card sl-compact' in item.value and 'Player 0' in item.value]
        self.assertEqual(app.session_state['plays_direction_filter_v3'], 'All')
        app.button_group(key='plays_direction_filter_v3').set_value('MORE').run()
        self.assertEqual(len([item for item in app.markdown if 'sl-card sl-compact' in item.value and 'Player 0' in item.value]), 0)
        app.button_group(key='plays_direction_filter_v3').set_value('All').run()
        self.assertFalse(app.exception, list(app.exception))
        self.assertEqual(store.get('forecast',key)['result']['direction'],'LESS')
        self.assertEqual(store.get('forecast',key)['result']['projection'],0.49)

    def test_standard_filters_default_and_manual_choice_persists(self):
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertEqual(app.session_state['mobile_tier'],'Standard')
        self.assertEqual(app.session_state['fantasy_tier_filter'],'Standard')
        app.session_state['mobile_tier']='Demon'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertEqual(app.session_state['mobile_tier'],'Demon')
        app.session_state['sports_lab_page_buttons']='Plays'
        app.session_state['mobile_stat_pills']='Fantasy Score'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertEqual(app.session_state['fantasy_tier_filter'],'Standard')

    def test_all_pages_render_without_provider_credentials(self):
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        self.assertFalse(app.exception,list(app.exception))
        for page in ('Plays','Combos','Results','Settings'):
            with self.subTest(page=page):
                app.session_state['sports_lab_page_buttons']=page
                app.run()
                self.assertFalse(app.exception,list(app.exception))

    def test_stale_saved_forecasts_are_visible_but_not_entry_ready(self):
        import pandas as pd
        import test_combo_regression as fixtures
        store=fixtures.populated(3)
        current=pd.Timestamp.now(tz='UTC')
        start=current.tz_convert('America/Los_Angeles').normalize()+pd.DateOffset(days=1)-pd.Timedelta(microseconds=1)
        board=store.get('board','board');health={}
        for card in board['v4_rows']:
            key=fixtures.env['identity'](card)
            frozen=store.get('forecast',key)
            card['Start (UTC)']=start.tz_convert('UTC').isoformat()
            card['Period']='result'
            key=fixtures.env['identity'](card)
            card.pop('Odds checked (UTC)',None)
            frozen.update(id=key,card=dict(card),created_at=(current-pd.Timedelta(hours=1)).isoformat())
            store.put('forecast',key,frozen)
            health[fixtures.env['player_health_key'](card)]={'player_id':frozen['result']['player_id'],
                'team_id':frozen['result']['player_id'],'checked_at':current.isoformat(),
                'injuries_available':True,'blocked':False,'statuses':[]}
        day=fixtures.env['slate_day'](current)
        store.put('board','board',board)
        store.put('board_run',day,{'stage':'finished','import_complete':True,'board_scan_at':board.get('v4_scan_at')})
        store.put('health',day,{'players':health,'checked_at':current.isoformat(),
            'roster_matched':3,'injury_checked':3,'blocked':0})
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        app.session_state['_sports_lab_offline_records_v1']=store.records
        app.session_state['v4_rows']=board['v4_rows']
        app.session_state['sports_lab_page_buttons']='Plays'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertTrue(any('Showing saved pregame projections' in item.value for item in app.warning))
        self.assertTrue(any('Player 0' in item.value and '↑ MORE' in item.value and 'VERIFY LINE' not in item.value for item in app.markdown))
        self.assertFalse(any(button.label in ('☆ Save','★ Saved') for button in app.button))
        self.assertFalse(any('No matching upcoming picks' in item.value for item in app.info))
        # Changing view must also keep these saved research cards visible.
        app.session_state['mobile_view_buttons']='All props'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertTrue(any('Player 0' in item.value for item in app.markdown))

        # A completed board must retain the combo body across page refreshes,
        # even if there are no saved qualifying suggestions.
        for page in ('Combos', 'Plays', 'Combos', 'Combos'):
            app.session_state['sports_lab_page_buttons']=page
            app.run()
            self.assertFalse(app.exception,list(app.exception))
            if page == 'Combos':
                self.assertTrue(any(item.value=='Combos' for item in app.subheader))
                self.assertFalse(any(button.label=='Build from saved board' for button in app.button))
                self.assertTrue(any('Waiting for the board worker to save Standard suggestions' in item.value
                                    for item in app.info))

    def test_stale_upcoming_fantasy_remains_visible_for_review(self):
        import pandas as pd
        import test_combo_regression as fixtures
        store=fixtures.populated(3)
        current=pd.Timestamp.now(tz='UTC')
        start=current.tz_convert('America/Los_Angeles').normalize()+pd.DateOffset(days=1)-pd.Timedelta(microseconds=1)
        board=store.get('board','board')
        for number,card in enumerate(board['v4_rows']):
            frozen=store.get('forecast',fixtures.env['identity'](card))
            card['Line Type']=('Standard','Goblin','Demon')[number]
            card.update({'Start (UTC)':start.tz_convert('UTC').isoformat(),
                         'Period':'result','Stat':'Fantasy Score','Stat Key':'fantasy_score'})
            card.pop('Odds checked (UTC)',None)
            key=fixtures.env['identity'](card)
            frozen.update(id=key,card=dict(card),created_at=(current-pd.Timedelta(hours=1)).isoformat())
            store.put('forecast',key,frozen)
        store.put('board','board',board)
        store.put('board_run',fixtures.env['slate_day'](current),{'stage':'finished','import_complete':True,'board_scan_at':board.get('v4_scan_at')})
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        app.session_state['_sports_lab_offline_records_v1']=store.records
        app.session_state['v4_rows']=board['v4_rows']
        app.session_state['sports_lab_page_buttons']='Plays'
        app.session_state['mobile_stat_pills']='Fantasy Score'
        app.session_state['fantasy_board_scope_v2']='All saved lines'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertTrue(any('Showing saved pregame projections for review' in item.value for item in app.warning))
        cards=[item.value for item in app.markdown if 'sl-card sl-compact' in item.value and 'Player 0' in item.value]
        self.assertTrue(cards)
        self.assertTrue(any('↑ MORE' in card and 'Verify line' in card for card in cards))
        self.assertFalse(any('No selectable upcoming Fantasy plays' in item.value for item in app.info))
        self.assertEqual(app.session_state['sports_lab_page'],'Plays')
        self.assertEqual(app.session_state['mobile_stat_pills'],'Fantasy Score')
        self.assertEqual(app.session_state['fantasy_tier_filter'],'Standard')
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        cards=[item.value for item in app.markdown if 'sl-card sl-compact' in item.value]
        self.assertEqual(len(cards),1)
        self.assertIn('Player 0',cards[0])
        self.assertNotIn('Player 1',cards[0])





    def test_manual_entry_table_renders_with_roster_and_no_odds_credentials(self):
        import pandas as pd
        app=AppTest.from_file(str(Path(__file__).resolve().parents[1]/'app.py'),default_timeout=60).run()
        current=pd.Timestamp.now(tz='UTC')
        start=current.tz_convert('America/Los_Angeles').normalize()+pd.DateOffset(days=1)-pd.Timedelta(seconds=1)
        game={'id':'123','game':'Team A vs Team B','start':start.isoformat(),
              'teams':[{'id':'1','displayName':'Team A'},{'id':'2','displayName':'Team B'}]}
        app.session_state['_manual_games']=[game]
        app.session_state['_manual_roster']={'event':'123','names':['Player A','Player B']}
        app.session_state['sports_lab_page_buttons']='Settings'
        app.run()
        self.assertFalse(app.exception,list(app.exception))
        self.assertFalse(any(b.label=='Import and calculate these lines' for b in app.button))
        self.assertFalse(any(b.label=='🔍 SCAN AND DECODE NBA LINES' for b in app.button))
        self.assertTrue(any(e.label=='Board & Quotas' for e in app.expander))
        self.assertTrue(any(e.label=='Backups & Diagnostics' for e in app.expander))



