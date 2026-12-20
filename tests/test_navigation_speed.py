from core.status import combo_board_readiness
import ast,unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
TREE=ast.parse(Path(__file__).resolve().parents[1].joinpath('app.py').read_text())
class NavigationSpeedTests(unittest.TestCase):
 def env(self,ui=True,scan='scan1',checked='2026-11-12T02:50Z'):
  run={'stage':'finished','import_complete':True,'board_scan_at':'scan1','finished_at':'2026-11-12T02:40Z'}
  coverage={'checked_at':checked,'board_scan_at':scan,'ready':10,'imported':10,'upcoming_unavailable':0}
  values={('board_run','day'):run,('board','board'):{'v4_scan_at':'scan1'},('coverage','day'):coverage}
  store=SimpleNamespace(ui_read_projection=ui,get=lambda ns,key:values.get((ns,key)))
  verify=Mock(return_value=coverage)
  env={'combo_clock':lambda _:0,'slate_day':lambda _:'day','utc_timestamp':lambda v:v,
       'pd':SimpleNamespace(isna=lambda v:v is None,notna=lambda v:v is not None),'board_coverage':verify}
  env['combo_board_readiness'] = combo_board_readiness
  node=next(n for n in TREE.body if isinstance(n,ast.FunctionDef) and n.name=='combo_board_ready')
  exec(compile(ast.Module(body=[node],type_ignores=[]),'app.py','exec'),env)
  return env,store,verify
 def test_unchanged_verified_ui_board_avoids_full_forecast_read(self):
  env,store,verify=self.env();self.assertTrue(env['combo_board_ready'](store)[0]);verify.assert_not_called()
 def test_changed_board_or_old_validation_rechecks(self):
  for kwargs in ({'scan':'old'},{'checked':'2026-11-12T02:30Z'}):
   env,store,verify=self.env(**kwargs);env['combo_board_ready'](store);verify.assert_called_once()
 def test_worker_still_performs_full_validation(self):
  env,store,verify=self.env(ui=False);env['combo_board_ready'](store);verify.assert_called_once()
 def test_background_checks_keep_ready_rows_visible(self):
  for ui in (True,False):
   env,store,verify=self.env(ui=ui)
   store.get('board_run','day')['stage']='preparing'
   self.assertTrue(env['combo_board_ready'](store)[0])
   if ui:verify.assert_not_called()
   else:verify.assert_called_once()
 def test_active_worker_rechecks_changed_snapshot_and_excludes_pending(self):
  env,store,verify=self.env()
  store.get('board_run','day')['stage']='preparing'
  store.get('coverage','day')['board_scan_at']='old'
  self.assertTrue(env['combo_board_ready'](store)[0]);verify.assert_called_once()
  env,store,verify=self.env()
  store.get('board_run','day')['stage']='preparing'
  store.get('coverage','day')['upcoming_pending']=1
  self.assertTrue(env['combo_board_ready'](store)[0])
  store.get('coverage','day')['ready']=0
  self.assertFalse(env['combo_board_ready'](store)[0])
 def test_navigation_has_no_periodic_whole_page_timer(self):
  node=next(n for n in TREE.body if isinstance(n,ast.FunctionDef) and n.name=='render_app_pages')
  self.assertTrue(all(not isinstance(d,ast.Call) or not any(k.arg=='run_every' for k in d.keywords) for d in node.decorator_list))
 def test_small_poll_does_not_download_board_or_forecasts(self):
  node=next(n for n in TREE.body if isinstance(n,ast.FunctionDef) and n.name=='poll_saved_board_updates')
  calls={n.func.attr for n in ast.walk(node) if isinstance(n,ast.Call) and isinstance(n.func,ast.Attribute)}
  self.assertFalse(calls & {'items','forecast_items','query','put'})
if __name__=='__main__':unittest.main()
