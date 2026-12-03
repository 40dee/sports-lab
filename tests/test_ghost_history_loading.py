import ast
import json
from pathlib import Path
import unittest

class GhostHistoryTests(unittest.TestCase):
    def test_frozen_history_formats(self):
        tree=ast.parse(Path("app.py").read_text())
        node=next(n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name=="shadow_history_rows")
        env={"json":json}
        exec(compile(ast.Module(body=[node],type_ignores=[]),"app.py","exec"),env)
        load=env["shadow_history_rows"]
        rows=[{"AST":i,"GAME_DATE":"2026-11-01"} for i in range(15)]
        class Store:
            def get(self,namespace,key):
                return {"data":json.dumps(rows)} if key=="valid" else None
        for value in (rows,json.dumps(rows),{"games":rows},{"data":json.dumps(rows)},{"source_ref":"valid"}):
            self.assertEqual(load(Store(),value),rows)
        for value in (None,"bad",[],{"source_ref":"missing"}):
            self.assertIsNone(load(Store(),value))
