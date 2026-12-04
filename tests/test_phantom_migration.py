import sqlite3
import json
from scripts.apply_phantom_bets import migrate

def test_approved_migration_preserves_history_and_is_idempotent():
    db=sqlite3.connect(':memory:')
    db.execute('CREATE TABLE sports_records(namespace TEXT,key TEXT,payload TEXT,updated TEXT,PRIMARY KEY(namespace,key))')
    rows=[]
    for i in range(710):
        tier='Demon' if i<667 else 'Goblin'
        status='EXCLUDED_DEMON' if i<667 else 'EXCLUDED_PHANTOM_BET'
        key=str(i)
        f={'card':{'Platform':'prizepicks','Line Type':tier,'Available Sides':['MORE']},'result':{'direction':'LESS','projection':12},'created_at':'original'}
        db.execute('INSERT INTO sports_records VALUES(?,?,?,?)',('forecast',key,json.dumps(f),'original'))
        if i>=18:
            db.execute('INSERT INTO sports_records VALUES(?,?,?,?)',('grade',key,json.dumps({'status':'FINAL','outcome':'WIN','actual':10,'graded_at':'original'}),'original'))
        rows.append(dict(forecast_id=key,proposed_status=status,line_type=tier,direction='LESS'))
    db.commit()
    migrate(db,rows)
    first=db.execute('SELECT * FROM sports_records ORDER BY namespace,key').fetchall()
    migrate(db,rows)
    assert first==db.execute('SELECT * FROM sports_records ORDER BY namespace,key').fetchall()
    g,u=db.execute("SELECT payload,updated FROM sports_records WHERE namespace='grade' AND key='709'").fetchone()
    assert json.loads(g)=={'status':'EXCLUDED_PHANTOM_BET','original_grade_status':'FINAL','outcome':'WIN','actual':10,'graded_at':'original'}
    assert u=='original'
