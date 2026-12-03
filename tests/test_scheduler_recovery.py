import ast
from pathlib import Path
import unittest
import pandas as pd

class SchedulerRecoveryTests(unittest.TestCase):
    def test_window_and_delayed_wake(self):
        tree=ast.parse(Path("app.py").read_text())
        node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="scheduled_board_refresh_due")
        env={"pd":pd,"utc_timestamp":lambda v:pd.to_datetime(v,utc=True,errors="coerce"),"SLATE_TIMEZONE":"America/Los_Angeles"}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"app.py","exec"),env)
        due=env["scheduled_board_refresh_due"]
        starts=["2026-12-03T00:00:00Z"]
        self.assertFalse(due("2026-12-02T22:44:59Z",starts,{}))
        self.assertTrue(due("2026-12-02T22:45:00Z",starts,{}))
        self.assertTrue(due("2026-12-02T23:00:00Z",starts,{}))
        self.assertFalse(due("2026-12-03T00:00:00Z",starts,{}))
        self.assertFalse(due("2026-12-02T23:00:00Z",starts,{"refreshes":1}))
        self.assertFalse(due("2026-12-02T23:00:00Z",[],{}))

    def test_external_wake_uses_same_worker_and_dry_run_isolated(self):
        board=Path(".github/workflows/board-capture.yml").read_text()
        grade=Path(".github/workflows/grading-worker.yml").read_text()
        legacy=Path(".github/workflows/grade-nba.yml").read_text()
        self.assertIn("types: [nba-board-wake]",board)
        self.assertIn("group: board-capture",board)
        self.assertIn("group: grading",grade)
        self.assertIn("cancel-in-progress: false",board)
        self.assertEqual(board.count("python app.py --auto-board --scheduled"),1)
        self.assertNotIn("needs:",grade)
        self.assertNotIn("ODDS_API_KEY",grade)
        self.assertNotIn("secrets.",legacy)
        self.assertNotIn("schedule:",legacy)
        self.assertNotIn("repository_dispatch:",legacy)
