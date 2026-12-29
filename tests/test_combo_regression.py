import ast
import copy
from functools import partial
import hashlib
import json
import math
import unittest
from datetime import datetime,timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
import numpy as np
import pandas as pd

from core.slate import slate_day
from core.status import board_coverage_data, board_preparation_counts, combo_board_readiness

from core.combos import combo_pattern_rows, combo_results_rows

SOURCE=Path(__file__).resolve().parents[1]/'app.py'
tree=ast.parse(SOURCE.read_text())
names={'json_safe','encode','identity','utc_timestamp','market_signature','unique_forecasts',
 'combo_inputs_version','forecast_index','saved_prediction','today_pregame','player_health_key',
 'ui_number','pick_is_selectable','pick_offered_sides','line_freshness','board_coverage','board_download_progress','saved_forecast_records'}
names.update(n.name for n in tree.body if isinstance(n,ast.FunctionDef) and
             (n.name.startswith('combo_') or n.name in ('update_combos','record_combo_actual')))
env=dict(globals(),SLATE_TIMEZONE='America/Los_Angeles',COMBO_POLICIES=('balanced-v1','diverse-v1'),now=lambda:REF)
env.update(market_columns=lambda c:c.get('Stat Key'),fantasy_weights=lambda c: {'PTS':1.0} if 'fantasy' in c.get('Stat','').lower() else None)
exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in names],type_ignores=[]),str(SOURCE),'exec'),env)
# These fixtures exercise the archived v3 contract and its original 50–60% legs.
ladder_env = env.copy()
exec(compile(ast.Module(body=[n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name in names],
                        type_ignores=[]), str(SOURCE), 'exec'), ladder_env)
for name in ('combo_edge_evidence', 'combo_pool', 'combo_candidates', 'combo_snapshot',
             'combo_inputs_version', 'combo_save_standard_suggestions', 'combo_research_suggestions',
             'combo_live_check', 'update_combos'):
    env[name] = partial(env[name], ladder=False)

REF='2026-11-09T18:00:00Z'
ladder_env['now'] = lambda: REF

class Memory:
 def __init__(self):self.records={}
 def put(self,ns,k,v,immutable=False):
  if not immutable or (ns,k) not in self.records:self.records[ns,k]=copy.deepcopy(v)
 def get(self,ns,k,default=None):return copy.deepcopy(self.records.get((ns,k),default))
 def items(self,ns):return [(k,copy.deepcopy(v)) for (n,k),v in self.records.items() if n==ns]


def populated(count=18, *, legacy_points=False):
 store=Memory(); cards=[]; health={}
 for i in range(count):
  stat, keys = ('Points', ['PTS']) if legacy_points else (
      ('3 Point FG', ['FG3M']), ('Fantasy Score', ['PTS','REB','AST','STL','BLK','TOV']),
      ('Points', ['PTS']), ('Rebounds', ['REB']), ('Assists', ['AST']),
      ('Points + Rebounds + Assists', ['PTS','REB','AST']))[i%6]
  c={'Decoded':True,'Platform':'prizepicks','Fixture ID':str(i),'Game':f'Game {i}',
     'Player':f'Player {i}','Stat':stat,'Stat Key':keys,'Period':('fullgame' if legacy_points else 'result'),
     'Odds checked (UTC)':REF,'Line':20.5,'Line Type':'Standard','Available Sides':['MORE','LESS'],
     'Start (UTC)':'2026-11-10T02:00:00Z'}
  k=env['identity'](c)
  f={'id':k,'card':copy.deepcopy(c),'created_at':'2026-11-09T16:00:00Z',
     'event_id':str(i),'result':{'player_id':str(i),'projection':24.,'direction':'MORE',
     'game_context':{'available':True,'home_spread':-4.5},
     'ranking_games':8,'standardized_gap':.9-i*.01,'stat_group':('PrizePicks Fantasy' if stat=='Fantasy Score' else '+'.join(keys)),'estimated_hit_probability':.54,'forecast_model':'player-game-mc-v1' if not legacy_points and i%6<2 else None}}
  store.put('forecast',k,f)
  health[env['player_health_key'](c)]={'checked_at':REF,'injuries_available':True,
              'player_id':str(i),'team_id':str(i),'statuses':[],'blocked':False}
  cards.append(c)
 store.put('board','board',{'v4_rows':cards}); store.put('health','2026-11-09',{'players':health})
 store.put('board_run','2026-11-09',{'stage':'finished','import_complete':True,'board_scan_at':None})
 return store

class ComboTests(unittest.TestCase):
 def test_gap_cutoff_removed_and_default_ranking_does_not_reward_large_gap(self):
  store=populated(2)
  for gap,(key,frozen) in zip((.05,1.2),store.items('forecast')):
   frozen['result']['standardized_gap']=gap
   store.put('forecast',key,frozen)
  before=copy.deepcopy(store.records)
  pool,reasons=env['combo_pool'](store,REF)
  self.assertEqual(len(pool),2)
  self.assertTrue(all(abs(p['score']-.54)<1e-9 for p in pool))
  self.assertEqual({p['projected_gap_score'] for p in pool},{.05,1.2})
  self.assertTrue(all(p['ranking_model']['version']=='proven-edges-v3' for p in pool))
  self.assertEqual(before,store.records)
 def test_generator_all_sizes_distinct_players_two_teams_and_bounded_exposure(self):
  store=populated(); report=env['update_combos'](store,True,REF)
  self.assertGreater(report['generated'],0)
  saved=store.get('combo_suggestions','2026-11-09')
  for size in range(2,7):
   self.assertIn(len(saved['sizes'][str(size)]),range(1,4))
  for _,c in store.items('combo'):
   self.assertEqual(len(set(l['player_id'] for l in c['legs'])),c['size'])
   self.assertGreaterEqual(len(set(l['team_id'] for l in c['legs'])),2)
   self.assertEqual(len({l['event_id'] for l in c['legs']}),c['size'])
   self.assertEqual(len({env['combo_stat_key'](l['card']) for l in c['legs']}),c['size'])
   self.assertEqual(c['kind'],'paper');self.assertIsNone(c['payout_terms'])
 def test_more_only_blocks_less_without_flipping(self):
  store=populated(1); c=store.get('board','board')['v4_rows'][0]
  f=store.get('forecast',env['identity'](c)); f['result']['direction']='LESS'
  store.put('forecast',f['id'],f);c['Available Sides']=['MORE']
  store.put('board','board',{'v4_rows':[c]})
  pool,reasons=env['combo_pool'](store,REF)
  self.assertEqual(pool,[]);self.assertIn('Direction unavailable or unverified',reasons)
  self.assertEqual(store.get('forecast',f['id'])['result']['direction'],'LESS')
 def test_missing_stale_uncertain_injury_checks_block(self):
  for change in ({'checked_at':'2026-11-09T15:00:00Z'}, {'injuries_available':False},
                 {'blocked':True},{'statuses':['Questionable']},{'player_id':'wrong'}):
   store=populated(1);h=store.get('health','2026-11-09');key=next(iter(h['players']))
   h['players'][key].update(change);store.put('health','2026-11-09',h)
   self.assertEqual(env['combo_pool'](store,REF)[0],[])
 def test_live_news_removes_out_player_from_saved_and_new_combos(self):
  store=populated(2)
  pool,_=env['combo_pool'](store,REF)
  combo=env['combo_snapshot'](pool,'balanced-v1',REF)
  forecast=store.get('forecast',pool[0]['forecast_id'])
  store.put('injury_news','live',{'posts':[
   {'text':'Player 0 (ankle) ruled out tonight.', 'timestamp':'2026-11-09T17:50:00Z'},
   {'text':'Player 1 (knee) listed as questionable.', 'timestamp':'2026-11-09T17:51:00Z'},
  ]})
  remaining,excluded=env['combo_pool'](store,REF)
  self.assertEqual([leg['card']['Player'] for leg in remaining],['Player 1'])
  self.assertEqual(excluded['Ruled out by news feed.'],1)
  self.assertEqual(env['combo_live_check'](store,combo,REF),
                   (False,'A player was ruled out by Bluesky injury news.'))
  self.assertEqual(store.get('forecast',pool[0]['forecast_id']),forecast)
 def test_insufficient_candidates_never_fill_sizes(self):
  store=populated(2);env['update_combos'](store,True,REF)
  self.assertEqual(store.get('combo_suggestions','2026-11-09')['sizes']['6'],[])
 def test_frozen_snapshots_and_first_daily_cohorts_do_not_change_on_rebuild(self):
  store=populated();env['update_combos'](store,True,REF)
  cohorts=store.items('combo_cohort'); originals=dict(store.items('combo'))
  env['update_combos'](store,True,'2026-11-09T18:10:00Z')
  self.assertEqual(store.items('combo_cohort'),cohorts)
  for key,value in originals.items():self.assertEqual(store.get('combo',key),value)
 def test_never_backfill_started_games(self):
  store=populated();env['update_combos'](store,True,'2026-11-10T03:00:00Z')
  self.assertEqual(store.items('combo'),[])
 def test_grade_pending_missing_void_allhit_missed(self):
  store=populated(2);pool,_=env['combo_pool'](store,REF)
  combo=env['combo_snapshot'](pool,'balanced-v1',REF)
  keys=[l['forecast_id'] for l in pool]
  for outcomes,state in [(('WIN','WIN'),'ALL_HIT'),(('WIN','LOSS'),'MISSED'),
        (('WIN','TIE'),'VOID_REVIEW'),(('WIN','DNP'),'VOID_REVIEW'),
        (('WIN','PENDING'),'PENDING'),(('WIN','LATE_EXCLUDED'),'PENDING')]:
   g={k:{'outcome':o,'actual':22} for k,o in zip(keys,outcomes)}
   self.assertEqual(env['combo_directional_grade'](combo,g,REF)['state'],state)
 def test_live_changes_expiry_and_duplicate_entry_rejected(self):
  store=populated(2);pool,_=env['combo_pool'](store,REF);c=env['combo_snapshot'](pool,'balanced-v1',REF)
  store.put('combo',c['id'],c)
  record=env['record_combo_actual'];terms={'0':0,'1':0,'2':3}
  record(store,c,'entry1','Power',10,terms,True,REF)
  with self.assertRaises(ValueError):record(store,c,'entry1','Power',10,terms,True,REF)
  board=store.get('board','board');board['v4_rows'][0]['Line']=21.5;store.put('board','board',board)
  self.assertFalse(env['combo_live_check'](store,c,REF)[0])
  with self.assertRaises(ValueError):record(store,c,'entry2','Power',10,terms,True,REF)
 def test_money_uses_recorded_terms_not_hardcoded_and_defers_void(self):
  e={'stake':10,'terms':{'0':0,'1':.5,'2':2}}
  self.assertEqual(env['combo_money_result'](e,{'state':'MISSED','wins':1})['Profit'],-5)
  self.assertIsNone(env['combo_money_result'](e,{'state':'VOID_REVIEW'})['Return'])
  self.assertIsNone(env['combo_money_result'](e,{'state':'PENDING'})['Return'])
  e.update(platform_confirmed_at=REF,platform_return=8)
  self.assertEqual(env['combo_money_result'](e,{'state':'MISSED','wins':0})['Profit'],-2)
 def test_overlap_deduplicated_in_leg_patterns(self):
  store=populated();env['update_combos'](store,True,REF)
  for _,c in store.items('combo'):
   for leg in c['legs']:store.put('grade',leg['forecast_id'],{'outcome':'WIN','actual':24})
  env['update_combos'](store,False,REF)
  rows=combo_pattern_rows(store, combo_results_rows(store))
  direction=next(r for r in rows if r['Pattern']=='Direction: MORE')
  self.assertLessEqual(direction['Unique records'],18)
  self.assertEqual(direction['Hit / all-hit rate'],1)
  self.assertEqual(store.items('combo_model'),[])
 def test_learning_requires_chronological_days_not_many_overlapping_entries(self):
  store=populated()
  pool,_=env['combo_pool'](store,REF)
  for size in range(2,7):
   policies={}
   for policy in env['COMBO_POLICIES']:
    keys=[]
    for legs in env['combo_candidates'](pool,size,policy):
     combo=env['combo_snapshot'](legs,policy,REF)
     key=combo['id']
     store.put('combo',key,combo)
     store.put('combo_grade',key,{'state':'ALL_HIT'})
     keys.append(key)
    policies[policy]=keys
   store.put('combo_cohort',f'2026-11-09:{size}',{'day':'2026-11-09','size':size,'policies':policies})
  reports=env['combo_learning'](store,REF)
  self.assertTrue(all(r['paired_days']==1 for r in reports))
  self.assertEqual(store.items('combo_model'),[])
 def test_guarded_policy_promotion_then_waits_for_new_days(self):
  store=Memory()
  for d in range(14):
   day=(pd.Timestamp('2026-10-01')+pd.Timedelta(days=d)).date().isoformat()
   policies={}
   for policy in env['COMBO_POLICIES']:
    keys=[]
    for j in range(3):
     key=f'{day}-{policy}-{j}';keys.append(key)
     legs=[{'forecast_id':f'{day}-{j}-{i}','event_id':f'{day}-{j}-{i}'} for i in range(6)]
     store.put('combo',key,{'legs':legs})
     store.put('combo_grade',key,{'state':'ALL_HIT' if policy=='diverse-v1' else 'MISSED'})
    policies[policy]=keys
   store.put('combo_cohort',day+':6',{'day':day,'size':6,'policies':policies})
  reports=env['combo_learning'](store,REF)
  self.assertEqual(store.get('combo_model','6')['policy'],'diverse-v1')
  self.assertTrue(next(r for r in reports if r['size']==6)['promoted'])
  self.assertEqual(len(store.items('combo_review')),1)
  env['combo_learning'](store,REF)
  self.assertEqual(len(store.items('combo_review')),1)
 def test_worker_hooks_and_browsing_no_automatic_fetch_or_training(self):
  render=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='render_combos')
  calls={n.func.attr if isinstance(n.func,ast.Attribute) else n.func.id for n in ast.walk(render)
         if isinstance(n,ast.Call) and isinstance(n.func,(ast.Name,ast.Attribute))}
  self.assertFalse(calls & {'saved_fetch','scan','learn','grade','combo_learning'})
  auto=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=='automatic_board_run')
  self.assertIn('update_combos',ast.unparse(auto))
  cls=next(n for n in tree.body if isinstance(n,ast.ClassDef) and n.name=='Workflow')
  self.assertIn('update_combos',ast.unparse(next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=='maintenance')))

if __name__=='__main__':unittest.main()

class StandardTierTests(unittest.TestCase):
 def test_standard_filter_runs_before_one_line_per_player(self):
  store=populated(8);board=store.get('board','board')
  for card in list(board['v4_rows']):
   goblin=dict(card,Line=10.5,**{'Line Type':'Goblin','Available Sides':['MORE']})
   forecast=store.get('forecast',env['identity'](card))
   forecast.update(id=env['identity'](goblin),card=goblin)
   forecast['result']['standardized_gap']=2.0
   store.put('forecast',forecast['id'],forecast)
   board['v4_rows'].append(goblin)
  store.put('board','board',board)
  mixed,_=env['combo_pool'](store,REF)
  standard,_=env['combo_pool'](store,REF,tier_mode='standard')
  self.assertTrue(all(abs(x['score']-.54)<1e-9 for x in mixed))
  self.assertEqual(len(standard),8)
  self.assertTrue(all(x['card']['Line Type']=='Standard' for x in standard))
  env['update_combos'](store,True,REF)
  saved=store.get('combo_suggestions','2026-11-09:standard')
  self.assertEqual(saved['tier_mode'],'standard')
  for keys in saved['sizes'].values():
   for key in keys:
    self.assertTrue(all(l['card']['Line Type']=='Standard' for l in store.get('combo',key)['legs']))
 def test_standard_never_fills_with_special_lines(self):
  store=populated(8);board=store.get('board','board')
  for card in board['v4_rows']:card['Line Type']='Goblin'
  store.put('board','board',board)
  env['update_combos'](store,True,REF)
  saved=store.get('combo_suggestions','2026-11-09:standard')
  self.assertEqual(saved['eligible_players'],0)
  self.assertTrue(all(not keys for keys in saved['sizes'].values()))
 def test_goblin_and_demon_are_excluded_from_new_combos(self):
  store=populated(8);board=store.get('board','board')
  for card in list(board['v4_rows']):
   original=store.get('forecast',env['identity'](card))
   for tier,line in (('Goblin',10.5),('Demon',30.5)):
    special=dict(card,Line=line,**{'Line Type':tier,'Available Sides':['MORE']})
    forecast=copy.deepcopy(original)
    forecast.update(id=env['identity'](special),card=special)
    store.put('forecast',forecast['id'],forecast);board['v4_rows'].append(special)
  store.put('board','board',board)
  env['update_combos'](store,True,REF)
  self.assertTrue(store.items('combo'))
  self.assertTrue(all(l['card']['Line Type']=='Standard' for _, combo in store.items('combo') for l in combo['legs']))
  self.assertIsNone(store.get('combo_suggestions','2026-11-09:goblin'))
  self.assertEqual(env['combo_pool'](store,REF,tier_mode='goblin')[0],[])
  self.assertIsNone(store.get('combo_suggestions','2026-11-09:demon'))
  self.assertEqual(env['combo_pool'](store,REF,tier_mode='demon')[0],[])



class SavedProjectionComboTests(unittest.TestCase):
 def test_stale_saved_quotes_build_paper_combos_without_becoming_live_or_changing_cohorts(self):
  store=populated(18);board=store.get('board','board')
  for card in board['v4_rows']:card['Odds checked (UTC)']='2026-11-09T10:00:00Z'
  store.put('board','board',board)
  self.assertEqual(env['combo_pool'](store,REF)[0],[])
  snapshot=env['combo_research_suggestions'](store,'standard',6,REF)
  self.assertTrue(snapshot['sizes']['6'])
  self.assertEqual(snapshot['quote_mode'],'research')
  self.assertIsNone(store.get('combo_suggestions','2026-11-09:standard'))
  self.assertEqual(store.items('combo_cohort'),[])
  for key in snapshot['sizes']['6']:
   combo=store.get('combo',key)
   self.assertEqual(combo['size'],6)
   self.assertFalse(env['combo_live_check'](store,combo,REF)[0])
 def test_saved_projection_mode_keeps_injury_and_tier_checks(self):
  store=populated(1);health=store.get('health','2026-11-09')
  next(iter(health['players'].values()))['blocked']=True
  store.put('health','2026-11-09',health)
  self.assertEqual(env['combo_pool'](store,REF,quote_mode='research')[0],[])

class DifferentTeamsTests(unittest.TestCase):
 def test_builder_never_pairs_teammates_even_when_their_scores_are_highest(self):
  store=populated(18);pool,_=env['combo_pool'](store,REF)
  pool[1]['team_id']=pool[0]['team_id']
  for size in range(2,7):
   options=env['combo_candidates'](pool,size,'balanced-v1')
   self.assertTrue(options)
   for legs in options:self.assertEqual(len({leg['team_id'] for leg in legs}),size)
 def test_same_team_snapshot_is_rejected_and_unique_team_shortage_returns_empty(self):
  store=populated(6);pool,_=env['combo_pool'](store,REF)
  for leg in pool:leg['team_id']='one-team'
  self.assertEqual(env['combo_candidates'](pool,2,'balanced-v1'),[])
  with self.assertRaisesRegex(ValueError,'different team'):env['combo_snapshot'](pool[:2],'balanced-v1',REF)

class SlateSizeGameLimitTests(unittest.TestCase):
 def test_normal_slate_uses_one_player_per_game(self):
  pool,_=env['combo_pool'](populated(18),REF)
  for size in range(2,7):
   options=env['combo_candidates'](pool,size,'balanced-v1')
   self.assertTrue(options)
   for legs in options:self.assertEqual(len({leg['event_id'] for leg in legs}),size)
 def test_small_slate_never_relaxes_the_cross_game_rule(self):
  pool,_=env['combo_pool'](populated(6),REF)
  for i, leg in enumerate(pool):
   leg['event_id']=str(i//2)
  self.assertEqual(env['combo_candidates'](pool,6,'balanced-v1'),[])
  with self.assertRaises(ValueError):
   env['combo_snapshot'](pool[:2],'balanced-v1',REF)


class ProvenEdgesTests(unittest.TestCase):
 def test_spread_gate_uses_saved_context_at_pool_and_builder(self):
  store=populated(5)
  for (key, frozen), spread in zip(store.items('forecast'), (-9.5, 9.5, -10, 10, None)):
   frozen['result']['game_context']['home_spread']=spread
   store.put('forecast',key,frozen)
  pool,reasons=env['combo_pool'](store,REF)
  self.assertEqual({leg['home_spread'] for leg in pool},{-9.5,9.5})
  self.assertEqual(reasons['Game spread is 10 points or more'],2)
  self.assertEqual(reasons['No verified saved game spread'],1)
  invalid=[pool[0],dict(pool[1],home_spread=10)]
  self.assertEqual(env['combo_candidates'](invalid,2,'balanced-v1'),[])
  with self.assertRaises(ValueError):
   env['combo_snapshot'](invalid,'balanced-v1',REF)

 def test_saved_probability_bounds_tiers_and_offered_sides(self):
  for stat, keys in (
      ('3 Point FG', ['FG3M']), ('Fantasy Score', ['PTS', 'AST', 'REB', 'STL', 'BLK', 'TOV']),
  ):
   card = {'Stat': stat, 'Stat Key': keys, 'Period': 'result', 'Platform': 'prizepicks',
           'Line Type': 'Standard', 'Available Sides': ['MORE', 'LESS']}
   result = {'direction': 'LESS', 'estimated_hit_probability': .60, 'forecast_model': 'player-game-mc-v1'}
   evidence = env['combo_edge_evidence']
   self.assertEqual(evidence(card, result)['probability'], .60)
   self.assertEqual(evidence(dict(card, **{'Line Type': 'Regular'}), dict(result, estimated_hit_probability=.50))['probability'], .50)
   self.assertIsNone(evidence(dict(card, **{'Line Type': 'Demon'}), result))
   self.assertIsNone(evidence(dict(card, **{'Line Type': 'Goblin'}), result))
   for p in (.4999, .6001, .65, None):
    self.assertIsNone(evidence(card, dict(result, estimated_hit_probability=p)))
   self.assertIsNone(evidence(card, dict(result, direction='PASS')))
  analytical = evidence(dict(card, Stat='Points', **{'Stat Key': ['PTS']}), dict(result, forecast_model=None))
  self.assertEqual(analytical['model'], 'Analytical')

 def test_same_stat_rejected_even_across_games(self):
  pool,_=env['combo_pool'](populated(8),REF)
  legs=[x for x in pool if env['combo_stat_key'](x['card'])==('FG3M',)]
  self.assertNotEqual(legs[0]['event_id'],legs[1]['event_id'])
  self.assertEqual(env['combo_candidates'](legs,2,'balanced-v1'),[])
  with self.assertRaises(ValueError):env['combo_snapshot'](legs,'balanced-v1',REF)
 def test_shortage_returns_fewer(self):
  pool,_=env['combo_pool'](populated(2),REF)
  self.assertEqual(len(env['combo_candidates'](pool,2,'balanced-v1')),1)
  self.assertEqual(env['combo_candidates'](pool,3,'balanced-v1'),[])
