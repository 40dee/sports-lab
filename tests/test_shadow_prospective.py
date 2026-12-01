import ast
import hashlib
import json
from pathlib import Path
import numpy as np
import pandas as pd

def load():
    tree=ast.parse((Path(__file__).resolve().parents[1]/"app.py").read_text())
    names={"shadow_key","shadow_candidate","shadow_audit","shadow_comparison","shadow_metrics","shadow_coverage","shadow_mcnemar"}
    nodes=[n for n in tree.body if (isinstance(n,ast.FunctionDef) and n.name in names) or (isinstance(n,ast.Assign) and any(isinstance(t,ast.Name) and t.id in {"SHADOW_VERSION","SHADOW_LIMIT","SHADOW_START"} for t in n.targets))]
    env=dict(pd=pd,np=np,hashlib=hashlib,encode=json.dumps,now=lambda:"2026-12-02T00:00:00Z",utc_timestamp=lambda x:pd.to_datetime(x,utc=True,errors="coerce"))
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"<shadow>","exec"),env)
    return env

class Store:
    def __init__(self): self.data={}
    def get(self,n,k): return self.data.get((n,k))
    def put(self,n,k,v,immutable=False):
        if not immutable or (n,k) not in self.data: self.data[n,k]=v
    def items(self,n): return [(k,v) for (ns,k),v in self.data.items() if ns==n]

def test_version_isolation():
    e=load(); s=Store()
    s.put("shadow_hybrid","f",{"version":"v1"},immutable=True)
    s.put("shadow_hybrid",e["shadow_key"]("f"),{"version":e["SHADOW_VERSION"]},immutable=True)
    assert len(s.items("shadow_hybrid"))==2

def test_cutoff_and_settlement_audit():
    e=load(); s=Store(); k=e["shadow_key"]("f")
    s.put("shadow_hybrid",k,dict(version=e["SHADOW_VERSION"],forecast_id="f",start="2026-12-01T07:59:59Z",frozen_at="2026-11-30T00:00:00Z"))
    assert e["shadow_comparison"](s,audit=True)==[]
    assert s.get("shadow_hybrid_skips","settlement:"+k)["status"]=="permanent"

def test_unique_coverage_and_immutable_record():
    e=load(); s=Store(); v=e["SHADOW_VERSION"]
    s.put("shadow_candidates","c",dict(version=v),immutable=True)
    s.put("shadow_candidates","c",dict(version="other"),immutable=True)
    s.put("shadow_hybrid",e["shadow_key"]("f"),dict(version=v,forecast_id="f",candidate_id="c"),immutable=True)
    assert e["shadow_coverage"](s)==(1,1)

def test_brier_separate():
    e=load(); m=e["shadow_metrics"]([dict(analytical_probability=.5,analytical_win=1,hybrid_raw_probability=.8,hybrid_probability=.6,hybrid_win=1)])
    assert np.isclose(m["hybrid_raw"],.04)
    assert np.isclose(m["hybrid_calibrated"],.16)

def test_audit_recovery():
    e=load(); s=Store(); audit=e["shadow_audit"]
    audit(s,"c","capture","missing_history","pending")
    audit(s,"c","capture","enrolled","recovered")
    assert s.get("shadow_hybrid_skips","capture:c")["status"]=="recovered"
    assert "missing_history" in s.get("shadow_hybrid_skips","capture:c")["reasons"]

def test_mcnemar_no_discordance():
    assert load()["shadow_mcnemar"]([dict(analytical_win=1,hybrid_win=1)])==(0,0,1.0)
