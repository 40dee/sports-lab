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

    def test_dictionary_history_generates_shadow_forecast(self):
        import hashlib
        import math
        import pandas as pd
        import numpy as np
        from types import SimpleNamespace
        from scripts.backtest_3years import bayesian_probability
        current=pd.Timestamp.now(tz="UTC")
        start=current+pd.Timedelta(hours=2)
        card={"Platform":"PrizePicks","Line":5.5,"Start (UTC)":start.isoformat(),"Decoded":True}
        rows=[{"AST":i%8+2,"GAME_DATE":(current-pd.Timedelta(days=i+1)).isoformat(),"GAME_ID":str(i)} for i in range(15)]
        # 30 frozen rows: 20 valid unique games and 10 invalid/duplicate rows.
        rows.extend({"AST":i%8+2,"GAME_DATE":(current-pd.Timedelta(days=i+1)).isoformat(),"GAME_ID":str(i)} for i in range(15,20))
        expected=[row["AST"] for row in rows[:15]]
        rows.extend([dict(rows[0]),dict(rows[1]),dict(rows[2]),dict(rows[3]),
                     {"AST":99,"GAME_DATE":"invalid","GAME_ID":"bad-date"},
                     {"AST":99,"GAME_DATE":start.isoformat(),"GAME_ID":"future"},
                     {"AST":-1,"GAME_DATE":rows[0]["GAME_DATE"],"GAME_ID":"negative"},
                     {"AST":"bad","GAME_DATE":rows[0]["GAME_DATE"],"GAME_ID":"bad-ast"},
                     {"AST":None,"GAME_DATE":rows[0]["GAME_DATE"],"GAME_ID":"null-ast"},
                     {"AST":99,"GAME_DATE":rows[0]["GAME_DATE"],"GAME_ID":None}])
        self.assertEqual(len(rows),30)
        rows.reverse()
        frozen={"id":"fixture","card":card,"created_at":current.isoformat(),"result":{"direction":"MORE","games":{"source_ref":"fixture-history"},"estimated_hit_probability":.55,"calibrated_probability":.55}}
        class Store:
            def __init__(self):
                self.db={("board","board"):{"v4_scan_at":current.isoformat(),"v4_rows":[card]},("source","fixture-history"):{"data":json.dumps(rows)}}
            def get(self,n,k): return self.db.get((n,k))
            def items(self,n): return [(k,v) for (ns,k),v in self.db.items() if ns==n]
            def put(self,n,k,v,**kwargs): self.db[(n,k)]=v
        store=Store()
        env=dict(json=json,pd=pd,np=np,math=math,hashlib=hashlib,SHADOW_START=current-pd.Timedelta(days=30),SHADOW_VERSION="fixture",
                 utc_timestamp=lambda x:pd.to_datetime(x,utc=True,errors="coerce"),slate_day=lambda x:"fixture-day",
                 saved_forecast_records=lambda *a,**k:[],forecast_index=lambda x:{},saved_prediction=lambda *a:frozen,
                 shadow_candidate=lambda x:"candidate",shadow_key=lambda x:x,shadow_checkpoint=lambda *a,**k:(None,[],500),
                 shadow_audit=lambda *a:None,pick_offered_sides=lambda x:["MORE","LESS"],pick_is_selectable=lambda *a:True,
                 now=lambda:pd.Timestamp.now(tz="UTC").isoformat())
        tree=ast.parse(Path("app.py").read_text())
        nodes=[n for n in tree.body if isinstance(n,ast.FunctionDef) and n.name in ("shadow_history_rows","shadow_require_pregame","shadow_capture")]
        exec(compile(ast.Module(body=nodes,type_ignores=[]),"app.py","exec"),env)
        from unittest.mock import patch
        with patch("probability_calibration.display_probability",return_value=.55), patch("scripts.backtest_3years.bayesian_probability", wraps=bayesian_probability) as simulation:
            result=env["shadow_capture"](SimpleNamespace(store=store,e={"market_columns":lambda x:["AST"]}))
        simulation.assert_called_once()
        self.assertEqual(list(simulation.call_args.args[0]),expected)
        self.assertEqual(result["saved"],1)
        self.assertNotIn("missing_history",result["reasons"])
        record=store.get("shadow_hybrid","fixture")
        self.assertEqual(record["history_games"],15)
        self.assertEqual(record["runs"],10000)
        self.assertLess(pd.Timestamp(record["frozen_at"]),start)
        self.assertTrue(0<=record["hybrid_probability"]<=.60)
