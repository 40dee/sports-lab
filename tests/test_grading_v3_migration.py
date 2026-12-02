import json
import sqlite3
import pytest
from scripts.migrate_grading_v3 import migrate, INCIDENT

def fixture():
    db=sqlite3.connect(":memory:")
    db.execute("CREATE TABLE sports_records(namespace TEXT,key TEXT,payload TEXT,updated TEXT,PRIMARY KEY(namespace,key))")
    groups={"legacy":[],"pass":[],"review":[]}
    def put(ns,k,v):
        db.execute("INSERT INTO sports_records VALUES(?,?,?,?)",(ns,k,json.dumps(v),"original"))
    i=0
    for group,n in (("legacy",279),("pass",113),("review",5)):
        for _ in range(n):
            i+=1
            k=f"{i:064x}"
            groups[group].append(k)
            put("audit_error",k,{"deferred_permanently":group!="pass","resolved":False})
            if group=="legacy":
                put("paper_forecast",k,{"forecast_id":k})
            else:
                put("forecast",k,{"id":k,"event_id":"401909324","result":{"direction":"PASS" if group=="pass" else "MORE","player_id":"3064440"}})
    db.commit()
    return db,groups

def snapshot(db):
    return db.execute("SELECT * FROM sports_records ORDER BY namespace,key").fetchall()

def test_full_dry_run():
    db,g=fixture()
    before=snapshot(db)
    assert migrate(db,g)=={"legacy":279,"pass":113,"review":5}
    assert snapshot(db)==before

def test_apply_and_rerun():
    db,g=fixture()
    assert migrate(db,g,True)=={"legacy":279,"pass":113,"review":5}
    after=snapshot(db)
    assert migrate(db,g,True)=={"legacy":0,"pass":0,"review":0}
    assert snapshot(db)==after
    assert db.execute("SELECT count(*) FROM sports_records WHERE namespace='grade'").fetchone()[0]==113
    incident=json.loads(db.execute("SELECT payload FROM sports_records WHERE namespace='player_grade_error' AND key=?",(INCIDENT,)).fetchone()[0])
    assert incident["affected_count"]==5

def test_late_failure_rolls_back_everything():
    db,g=fixture()
    db.execute("DELETE FROM sports_records WHERE namespace='forecast' AND key=?",(g["review"][-1],))
    db.commit()
    before=snapshot(db)
    with pytest.raises(ValueError):
        migrate(db,g,True)
    assert snapshot(db)==before

def test_conflicting_grade_preserved():
    db,g=fixture()
    db.execute("INSERT INTO sports_records VALUES(?,?,?,?)",("grade",g["pass"][-1],json.dumps({"outcome":"WIN"}),"original"))
    db.commit()
    before=snapshot(db)
    with pytest.raises(ValueError):
        migrate(db,g,True)
    assert snapshot(db)==before
