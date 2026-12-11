"""Exercise actual V3 grading method with isolated in-memory storage."""
import ast
import time
from types import SimpleNamespace
from unittest.mock import Mock
import requests
import test_combo_regression as f

def setup(direction="MORE", completed=True, count=1):
    env=dict(f.env,time=time)
    names={"completed_actual","confirmed_recap_dnp","missing_actual_reason"}
    nodes=[n for n in f.tree.body if isinstance(n,ast.FunctionDef) and n.name in names]
    cls=next(n for n in f.tree.body if isinstance(n,ast.ClassDef) and n.name=="Workflow")
    nodes.append(next(n for n in cls.body if isinstance(n,ast.FunctionDef) and n.name=="grade"))
    exec(compile(ast.Module(body=nodes,type_ignores=[]),"app.py","exec"),env)
    store=f.populated(1,legacy_points=True)
    key,record=store.items("forecast")[0]
    record["result"]["direction"]=direction
    store.put("forecast",key,record)
    for i in range(1,count):
        import copy
        other=copy.deepcopy(record)
        other["id"]=str(i)
        other["card"]["Line"]+=i
        store.put("forecast",str(i),other)
    summary={"header":{"id":"0","competitions":[{"status":{"type":{"completed":completed}}}]}}
    fetch=Mock(return_value=summary)
    wf=SimpleNamespace(store=store,e={"saved_fetch":fetch,"ESPN_BASE":"","market_columns":lambda c:c["Stat Key"]})
    return env,store,wf,summary,fetch,key

def test_shared_incident():
    e,s,w,_,fetch,_=setup(count=2)
    e["grade"](w)
    incidents=s.items("player_grade_error")
    assert len(incidents)==1 and incidents[0][1]["affected_count"]==2
    fetch.reset_mock()
    e["grade"](w)
    fetch.assert_called_once()  # Recheck historical evidence once per event per pass.

def test_explicit_boxscore_dnp():
    e,_,_,summary,_,_=setup()
    summary["boxscore"]={"players":[{"statistics":[{"athletes":[{"athlete":{"id":"0"},"didNotPlay":True}]}]}]}
    assert e["completed_actual"](summary,"0",["PTS"])["status"]=="DNP"

def test_live_zero_retry():
    e,s,w,_,_,_=setup(completed=False)
    assert e["grade"](w)["pending"]==1
    assert not s.items("audit_error")

def test_pass_no_fetch():
    e,s,w,_,fetch,key=setup(direction="PASS")
    assert e["grade"](w)["passes"]==1
    assert s.get("grade",key)["outcome"]=="PASS"
    fetch.assert_not_called()

def test_temporary_retry():
    e,s,w,_,fetch,key=setup()
    fetch.side_effect=requests.exceptions.Timeout()
    e["grade"](w)
    error=s.get("audit_error",key)
    assert error["attempts"]==1 and error["retry_after"]

def test_invalid_direction_no_fetch():
    e,s,w,_,fetch,key=setup(direction="INVALID")
    e["grade"](w)
    assert s.get("audit_error",key)["deferred_permanently"]
    fetch.assert_not_called()

def test_ambiguous_identity_review():
    e,s,w,summary,_,_=setup()
    key,record=s.items("forecast")[0]
    record["snapshot"]={"verified_team_id":"1","verified_game_roster":[{"id":str(i),"name":"Player 0","team_id":"1"} for i in (2,3)]}
    s.put("forecast",key,record)
    e["grade"](w)
    assert s.get("player_grade_error","0:0")["state"]=="identity_review"
    assert not s.items("grade")

def injury(summary,date=None):
    row={"athlete":{"id":"0","displayName":"Player Zero"},"status":"Out"}
    if date: row["date"]=date
    summary["injuries"]=[{"injuries":[row]}]

def test_postgame_injury_not_dnp():
    e,_,_,summary,_,_=setup()
    injury(summary,"2026-12-01T00:00:00Z")
    assert e["completed_actual"](summary,"0",["PTS"]) is None

def test_boxscore_dnp_despite_newer_injury():
    e,_,_,summary,_,_=setup()
    injury(summary,"2026-12-01T00:00:00Z")
    summary["boxscore"]={"players":[{"statistics":[{"athletes":[{"athlete":{"id":"0"},"didNotPlay":True}]}]}]}
    assert e["completed_actual"](summary,"0",["PTS"])["status"]=="DNP"

def test_undated_injury_not_dnp():
    e,_,_,summary,_,_=setup()
    injury(summary)
    assert e["completed_actual"](summary,"0",["PTS"]) is None

def test_event_specific_recap_dnp():
    e,_,_,summary,_,_=setup()
    injury(summary)
    summary["article"]={"gameId":"0","type":"Recap","story":"Player Zero did not play."}
    assert e["completed_actual"](summary,"0",["PTS"])["status"]=="DNP"

def populated_final(summary):
    summary["header"]["competitions"][0]["competitors"]=[{"team":{"id":i}} for i in ("1","2")]
    summary["boxscore"]={"players":[{"team":{"id":i},"statistics":[{"labels":["MIN","PTS"],"athletes":[{"athlete":{"id":str(int(i)+10)},"stats":["30","10"]}]}]} for i in ("1","2")]}

def test_missing_player_verified_dnp():
    e,s,w,summary,_,key=setup()
    populated_final(summary)
    record=s.get("forecast",key)
    record["snapshot"]={"verified_event_id":"0","verified_team_id":"1","verified_game_roster":[{"id":"0","name":"Player 0","team_id":"1"}]}
    s.put("forecast",key,record)
    e["grade"](w)
    assert s.get("grade",key)["outcome"]=="DNP"

def test_missing_player_insufficient_evidence():
    e,s,w,summary,_,key=setup()
    populated_final(summary)
    e["grade"](w)
    assert s.get("grade",key)["outcome"]=="EXCLUDED_INSUFFICIENT_EVIDENCE"


def test_frozen_mc_v1_direction_is_displayed_and_graded():
    from live_mc_v1 import VERSION
    from probability_calibration import display_probability

    e, store, wf, summary, _, _ = setup()
    cls = next(node for node in f.tree.body if isinstance(node, ast.ClassDef) and node.name == "Workflow")
    freeze = next(node for node in cls.body if isinstance(node, ast.FunctionDef) and node.name == "freeze")
    model_label = next(node for node in f.tree.body if isinstance(node, ast.FunctionDef) and node.name == "ui_forecast_model")
    exec(compile(ast.Module(body=[freeze, model_label], type_ignores=[]), "app.py", "exec"), e)
    e["validate_forecast_numbers"] = lambda *_: None
    e["now"] = lambda: f.pd.Timestamp.now(tz="UTC").isoformat()
    wf.e["st"] = SimpleNamespace(session_state={})
    wf.event_for = lambda _: ({"id": "0"}, {"status": {"type": {"state": "pre"}}})
    wf.record_paper_forecast = Mock()
    card = dict(store.items("forecast")[0][1]["card"], Stat="3 Point FG", Line=12.5,
                **{"Start (UTC)": "2100-01-01T00:00:00Z", "Period": "result", "Stat Key": ["FG3M"]})
    history = [
        {"GAME_ID": str(i), "GAME_DATE": f"2026-01-0{i+1}", "SEASON": "2025-26",
         "MIN": 30, "PTS": 15, "REB": 5, "AST": 1, "FG3M": 1, "STL": 1, "BLK": 0, "TOV": 1}
        for i in range(5)
    ]
    analytical = {"direction": "MORE", "projection": 15, "estimated_hit_probability": .65,
                  "games": history, "player_id": "0", "components": [{"Pace factor": 1}]}
    frozen = e["freeze"](wf, card, analytical, "2025-26")
    result = frozen["result"]
    assert result["forecast_model"] == VERSION
    assert result["direction"] == "LESS"
    assert result["analytical_forecast"]["direction"] == "MORE"
    assert display_probability(result) == result["estimated_hit_probability"] > .90
    assert e["ui_forecast_model"](card, result) == "MC V1"
    assert e["ui_forecast_model"](card, analytical) == "Analytical"
    assert e["freeze"](wf, card, analytical, "2025-26") == frozen

    # Advance the fixture in the grading input while keeping the saved model result.
    due = dict(frozen, created_at="2026-01-09T00:00:00Z",
               card=dict(card, **{"Start (UTC)": "2026-01-10T00:00:00Z"}))
    summary["boxscore"] = {"players": [{"statistics": [{"labels": ["MIN", "3PT"],
        "athletes": [{"athlete": {"id": "0"}, "stats": ["30", "4-8"]}]}]}]}
    assert e["grade"](wf, selected_records=[(frozen["id"], due)])["graded"] == 1
    assert store.get("grade", frozen["id"])["outcome"] == "WIN"
    assert store.get("forecast", frozen["id"]) == frozen
