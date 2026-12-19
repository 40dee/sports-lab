import ast
from collections import Counter
from datetime import datetime
import hashlib
from hashlib import sha256
import json
import os
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import math
import re
from decimal import Decimal
import pandas as pd
import requests

from goblin_tracker import NAMESPACE, combo_outcome, playable_rows, single_summary
from result_scopes import standard_playable_rows, timestamp
from standard_combo_portfolio import legs_key

cutoff = pd.Timestamp('2026-12-19T05:50:45Z')
SLATE_TIMEZONE = 'America/Los_Angeles'
zone = ZoneInfo(SLATE_TIMEZONE)
url = os.environ['TURSO_DATABASE_URL'].replace('libsql://','https://',1).rstrip('/')+'/v2/pipeline'
headers = {'Authorization':'Bearer '+os.environ['TURSO_AUTH_TOKEN']}
session = requests.Session()

def read(sql, args=()):
    if not sql.lstrip().startswith('SELECT '):
        raise ValueError('Read-only audit')
    response = session.post(url, headers=headers, json={'requests':[{'type':'execute','stmt':{
        'sql':sql,'args':[{'type':'text','value':str(a)} for a in args]}},{'type':'close'}]},timeout=90)
    response.raise_for_status()
    result = response.json()['results'][0]
    if result['type'] != 'ok':
        raise RuntimeError(result['error'].get('message','SELECT failed'))
    return [[field.get('value') for field in row] for row in result['response']['result']['rows']]

def records(namespace, prefix=''):
    cursor = ''
    while True:
        page=read("SELECT key,payload FROM sports_records WHERE namespace=? AND key LIKE ? AND key>? ORDER BY key LIMIT 100",
                  (namespace,prefix+'%',cursor))
        for cursor,payload in page:
            yield cursor,json.loads(payload)
        if len(page)<100:
            return

def emit(label, **fields):
    print(label, json.dumps(fields,default=str,separators=(',',':')),flush=True)

tree = ast.parse(Path('app.py').read_text())
def bind(node):
    exec(compile(ast.Module(body=[node],type_ignores=[]),'app.py','exec'),globals())

for node in tree.body:
    if isinstance(node,ast.FunctionDef) and node.name in ('utc_timestamp','json_safe','encode','identity','unique_forecasts','market_signature','market_columns','fantasy_weights'):
        if node.name=='market_columns' and 'market_columns' in globals():
            _base_market_columns=market_columns
        bind(node)
for cls, method in (('Store','forecast_items'),('Workflow','research_rows')):
    definition=next(node for node in tree.body if isinstance(node,ast.ClassDef) and node.name==cls)
    bind(next(node for node in definition.body if isinstance(node,ast.FunctionDef) and node.name==method))

class Store:
    remote=False
    def _cached_read(self, name, namespace, key, load):
        return load()
    def query(self, sql, args=(), fetch=False):
        return read(sql,args)
    def items(self, namespace):
        return records(namespace)
    def research_forecast_items(self):
        return forecast_items(self,research_only=True)

today=datetime.now(zone).date().isoformat()
# The OddsPapi account endpoint is unmetered. All database queries are SELECTs.
credential = os.environ.get('ODDS_API_KEY')
try:
    account = requests.get('https://api.oddspapi.io/v4/account', params={'apiKey':credential}, timeout=20) if credential else None
    if account is None or account.status_code != 200:
        cached = read('SELECT payload FROM sports_records WHERE namespace=? AND key=?', ('odds_status','account'))
        saved = json.loads(cached[0][0]) if cached else {}
        matching = bool(credential and saved.get('credential') == sha256(credential.encode()).hexdigest())
        emit('PRODUCTION_ODDSPAPI', state='unavailable', http_status=account.status_code if account is not None else None,
             cached_same_key=matching, cached_checked_at=saved.get('checked_at') if matching else None,
             cached_provider_remaining=max(0,saved['limit']-saved['used']) if matching else None)
    else:
        body = account.json()
        active = [s for s in body['subscriptions'] if s.get('is_active') is True]
        selected = [s for s in active if s.get('subscription_id') == body.get('current_subscription_id')]
        subscription, = selected or active
        used, limit = subscription['request_count'], subscription['request_limit']
        month = datetime.utcnow().strftime('%Y-%m')
        key = month+':oddspapi:'+sha256(credential.encode()).hexdigest()[:16]
        monthly = read('SELECT payload FROM sports_records WHERE namespace=? AND key=?', ('request_budget',key))
        daily = read('SELECT payload FROM sports_records WHERE namespace=? AND key=?', ('request_budget',today+':oddspapi'))
        reserved = int(monthly[0][0]) if monthly else 0
        configured = os.environ.get('ODDSPAPI_MONTHLY_REQUEST_CAP')
        cap = min(limit, max(0, int(configured))) if configured else limit
        emit('PRODUCTION_ODDSPAPI', used=used, limit=limit, provider_remaining=max(0,limit-used),
             effective_cap=cap,effective_remaining=max(0,cap-max(used,reserved)),
             configured_daily_cap=int(os.environ['ODDSPAPI_DAILY_REQUEST_CAP']),
             reserved_today=int(daily[0][0]) if daily else 0)
except (ValueError, KeyError, TypeError, requests.RequestException) as error:
    emit('PRODUCTION_ODDSPAPI', state='unavailable', error=type(error).__name__)

def saved_record(namespace, key):
    matches = read('SELECT payload FROM sports_records WHERE namespace=? AND key=?', (namespace,key))
    return json.loads(matches[0][0]) if matches else {}

incident_day = '2026-12-19'
board = saved_record('board','board')
for cache_key in ('pp_fantasy_daily_v1','pp_fantasy_compact_v1'):
    feed = saved_record('source', cache_key)
    emit('PRIZEPICKS_SAVED_FEED', cache=cache_key, slate=feed.get('slate_day'), fetched_at=feed.get('fetched_at'),
         updated_at=feed.get('updated_at'), source_status=feed.get('source_status'),
         complete=feed.get('pagination_complete'), pages=feed.get('pages_downloaded'),
         records=len(feed.get('items') or []),
         event_dates=Counter(str((item.get('event') or {}).get('starts_at',''))[:10] for item in (feed.get('items') or [])))
incident = saved_record('automation',incident_day)
capture_at = pd.Timestamp('2026-12-19T21:45:47Z')
def upcoming(stamp):
    start = pd.to_datetime(stamp, utc=True, errors='coerce')
    return pd.notna(start) and start > capture_at and start.tz_convert(zone).date().isoformat() == incident_day

feed = saved_record('source','pp_fantasy_daily_v1')
today_items = [item for item in (feed.get('items') or []) if upcoming((item.get('event') or {}).get('starts_at'))]
today_rows = [row for row in (board.get('v4_rows') or []) if upcoming(row.get('Start (UTC)'))]
emit('INCIDENT_GAME_MATCH', capture_at=capture_at, scan_at=board.get('v4_scan_at'),
     future_feed_rows=len(today_items), future_board_rows=len(today_rows),
     future_feed_games=sorted({str((item.get('event') or {}).get('starts_at')) for item in today_items}),
     errors=incident.get('errors'))

for day, board_run in records('board_run','2026-12-'):
    stamp = pd.to_datetime(board_run.get('started_at'),utc=True,errors='coerce')
    if not cutoff < stamp or day <= '2026-12-18' or day > today:
        continue
    combo_records=dict(records('combo','std-diversified:'+day+':'))
    snapshots=dict(records('combo_suggestions',day+':standard'))
    verified=snapshots.get(day+':standard',{})
    visible={key for ids in (verified.get('sizes') or {}).values() for key in ids}
    hits=Counter(leg for combo in combo_records.values() for leg in legs_key(combo))
    total=len(combo_records)
    emit('LIVE_SLATE',day=day,stage=board_run.get('stage'),started=stamp,finished=board_run.get('finished_at'),
         verified_snapshot=verified.get('created_at'),input_version=verified.get('input_version'),
         verified_visible=len(visible&combo_records.keys()),
         verified_written=sum(c.get('quote_mode')=='verified' for c in combo_records.values()),
         total_saved=total,distinct_saved_legs=len(hits),max_leg_uses=max(hits.values(),default=0),
         minimum_distinct_candidate_legs=max(0,2*total-1),
         verified_slate_budget=verified.get('slate_budget'), verified_candidate_legs=verified.get('distinct_candidate_legs'),
         budget_proven_from_saved_legs=total<=min(15,(len(hits)+1)//2),
         eligible_players=verified.get('eligible_players'),excluded=verified.get('excluded'))

store=Store()
grades=dict(store.items('grade'))
rows=research_rows(SimpleNamespace(store=store,e={'market_columns':market_columns}))
standard=[row for row in standard_playable_rows(rows) if row['Platform']=='prizepicks']
goblins=playable_rows(rows)
def frozen_before_merge(row):
    grade=grades.get(row['ID'],{})
    graded=pd.to_datetime(grade.get('graded_at'),utc=True,errors='coerce')
    return pd.notna(graded) and graded<=cutoff

def results(rows, label):
    settled=[r for r in rows if r['Outcome'] in ('WIN','LOSS')]
    wins=sum(r['Outcome']=='WIN' for r in settled)
    brier=[]
    evidence=[]
    for row in settled:
        grade=grades.get(row['ID'],{})
        evidence.append((row['ID'],row['Outcome'],grade.get('status'),grade.get('actual')))
        p=row.get('Estimated hit probability')
        if (row['Grade status']=='FINAL' and isinstance(p,(int,float)) and 0<=p<=1
                and timestamp(row['Created (UTC)']) and timestamp(row['Start (UTC)'])
                and timestamp(row['Created (UTC)'])<timestamp(row['Start (UTC)'])):
            brier.append((p-(row['Outcome']=='WIN'))**2)
    emit(label,settled=len(settled),wins=wins,hit_rate=round(wins/len(settled),6) if settled else None,
         brier=sum(brier)/len(brier) if brier else None,brier_count=len(brier),
         grade_digest=sha256(json.dumps(sorted(evidence),default=str).encode()).hexdigest())

results(standard,'STANDARD_CURRENT')
results([r for r in standard if frozen_before_merge(r)],'STANDARD_PREMERGE_COHORT')
for label, picks in [('GOBLIN_CURRENT',goblins),('GOBLIN_PREMERGE_COHORT',[r for r in goblins if frozen_before_merge(r)])]:
    results(picks,label)
emit('GOBLIN_COMBOS',outcomes=Counter(combo_outcome(c,grades) for _,c in store.items(NAMESPACE)))
