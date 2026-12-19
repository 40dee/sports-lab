"""Read-only replay of saved v3 candidates and Dec 18 verified inputs."""
import ast
from collections import Counter, defaultdict
import json
import os
import re
from pathlib import Path
import sys
import urllib.request

sys.path.insert(0, str(Path.cwd()))
sys.path.insert(0, str(Path.cwd() / 'tests'))
from test_combo_regression import env
from standard_combo_portfolio import choose_additions, legs_key

import pandas as pd

url = os.environ['TURSO_DATABASE_URL'].replace('libsql://', 'https://', 1).rstrip('/') + '/v2/pipeline'
headers = {'Authorization': 'Bearer ' + os.environ['TURSO_AUTH_TOKEN'], 'Content-Type': 'application/json'}


def read(sql, args=()):
    assert sql.lstrip().startswith('SELECT ')
    body = {'requests': [{'type': 'execute', 'stmt': {'sql': sql, 'args': [
        {'type': 'text', 'value': arg} for arg in args]}}, {'type': 'close'}]}
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=90) as res:
        answer = json.load(res)['results'][0]
    if answer['type'] != 'ok':
        raise RuntimeError('SELECT failed')
    return [[value.get('value') for value in row] for row in answer['response']['result']['rows']]


def scan(sql):
    cursor = ''
    while True:
        page = read(sql, (cursor,))
        for cursor, payload in page:
            yield cursor, json.loads(payload)
        if len(page) < 80:
            return


def one(namespace, key):
    rows = read('SELECT payload,updated FROM sports_records WHERE namespace=? AND key=?', (namespace, key))
    return (json.loads(rows[0][0]), rows[0][1]) if rows else ({}, None)


candidates = defaultdict(list)
for _, combo in scan("""SELECT key,payload FROM sports_records WHERE namespace='combo' AND key>?
    AND key NOT LIKE 'std-diversified:%' AND key NOT LIKE 'dashboard:%'
    AND json_extract(payload,'$.day') BETWEEN '2026-12-12' AND '2026-12-18'
    AND json_extract(payload,'$.rules_version')='proven-edges-v3'
    AND json_extract(payload,'$.size') BETWEEN 2 AND 6 ORDER BY key LIMIT 80"""):
    if all(str(leg['card'].get('Line Type', '')).lower() in ('standard', 'regular') for leg in combo['legs']):
        candidates[combo['day']].append(combo)

for day in pd.date_range('2026-12-12','2026-12-18').strftime('%Y-%m-%d'):
    original = candidates[day]
    batches = defaultdict(list)
    for combo in sorted(original, key=lambda c: (c['created_at'], -c['size'], -c['ranking_score'], c['id'])):
        batches[combo['created_at']].append(combo)
    saved = {}
    for batch in batches.values():
        saved.update(choose_additions(saved,batch))
    cap_only = choose_additions({}, [c for batch in batches.values() for c in batch])
    counts = Counter(leg for combo in cap_only.values() for leg in legs_key(combo))
    print('CAP_REPLAY',day,len(original),len(saved),len(cap_only),dict(sorted(Counter(c['size'] for c in cap_only.values()).items())),
          max(counts.values(),default=0),flush=True)

day = '2026-12-18'
begin, end = '2026-12-18T08:00:00', '2026-12-19T08:00:00'
board_meta, board_updated = one('board_run',day)
health, health_updated = one('health',day)
news, news_updated = one('injury_news','live')
checks = dict(scan("""SELECT key,payload FROM sports_records WHERE namespace='odds_refresh' AND key>?
    ORDER BY key LIMIT 80"""))
cards = [card for _,card in scan(f"""SELECT printf('%08d',j.key),
    json_remove(j.value,'$.Sportsbook Quotes','$.Portrait')
    FROM sports_records b,json_each(b.payload,'$.v4_rows') j
    WHERE b.namespace='board' AND b.key='board' AND printf('%08d',j.key)>?
    AND lower(json_extract(j.value,'$.Platform'))='prizepicks'
    AND lower(json_extract(j.value,'$."Line Type"')) IN ('standard','regular')
    AND json_extract(j.value,'$."Start (UTC)"')>='{begin}'
    AND json_extract(j.value,'$."Start (UTC)"')<'{end}'
    ORDER BY printf('%08d',j.key) LIMIT 80""")]
fc = list(scan(f"""SELECT key,json_object('id',json_extract(payload,'$.id'),
    'created_at',json_extract(payload,'$.created_at'),'event_id',json_extract(payload,'$.event_id'),
    'card',json_remove(json_extract(payload,'$.card'),'$.Sportsbook Quotes','$.Portrait'),
    'result',json_extract(payload,'$.result'))
    FROM sports_records WHERE namespace='forecast' AND key>?
    AND json_extract(payload,'$.card."Start (UTC)"')>='{begin}'
    AND json_extract(payload,'$.card."Start (UTC)"')<'{end}'
    ORDER BY key LIMIT 80"""))
env['re'] = re
nodes = defaultdict(list)
for node in ast.parse(Path('app.py').read_text()).body:
    if isinstance(node,ast.FunctionDef):
        nodes[node.name].append(node)
for name in ('market_columns','fantasy_weights','normalize_player','player_health_key',
             'pick_offered_sides','pick_is_selectable','combo_pool'):
    if name=='market_columns':
        exec(compile(ast.Module(body=[nodes[name][0]],type_ignores=[]),'app.py','exec'),env)
        env['_base_market_columns']=env['market_columns']
    exec(compile(ast.Module(body=[nodes[name][-1]],type_ignores=[]),'app.py','exec'),env)

ts = env['utc_timestamp']
health_rows = health.get('players',{})
lookup = env['forecast_index'](fc)
checked_legs = defaultdict(list)
for combo in candidates[day]:
    for leg in combo['legs']:
        if ts(leg.get('health_checked_at'))<=ts(combo.get('created_at')):
            checked_legs[env['player_health_key'](leg['card'])].append(leg)

def health_at(current, infer):
    known = {key:dict(row) for key,row in health_rows.items()
             if pd.notna(ts(row.get('checked_at'))) and ts(row['checked_at'])<=current}
    for key,legs in checked_legs.items():
        available = [leg for leg in legs if current-pd.Timedelta(hours=1)<=ts(leg['health_checked_at'])<=current]
        if available:
            leg=max(available,key=lambda leg:ts(leg['health_checked_at']))
            if key not in known or ts(known[key]['checked_at'])<ts(leg['health_checked_at']):
                known[key] = {'checked_at':leg['health_checked_at'],'injuries_available':True,
                              'player_id':leg['player_id'],'team_id':leg['team_id'],'statuses':[]}
    if infer:
        for card in cards:
            key=env['player_health_key'](card)
            if key in known and current-ts(known[key]['checked_at'])<=pd.Timedelta(hours=1):
                continue
            snapshot=env['saved_prediction'](lookup,card) or {}
            player=(snapshot.get('result') or {}).get('player_id')
            if player and ts(snapshot.get('created_at'))<=current:
                known[key]={'checked_at':current.isoformat(),'injuries_available':True,
                            'player_id':player,'team_id':'missing-replay-team','statuses':[]}
    return known


class Replay:
    def __init__(self,current,infer=False):
        self.current=current
        self.infer=infer

    def get(self,namespace,key):
        if namespace=='board':
            return {'v4_rows':cards}
        if namespace=='health':
            return {'players':health_at(self.current,self.infer)}
        if namespace=='injury_news' and ts(news_updated)<=self.current:
            return news
        return {}

    def items(self,namespace):
        assert namespace=='odds_refresh'
        return [(key,check) for key,check in checks.items() if ts(check.get('attempted_at'))<=self.current]


print('REPLAY_INPUTS',len(cards),len(fc),len(health_rows),health_updated,news_updated,
      json.dumps({k:board_meta.get(k) for k in ('started_at','import_finished_at','finished_at','stage')}),flush=True)
starts = [ts(c.get('Start (UTC)')) for c in cards]
created = [ts(f.get('created_at')) for _,f in fc]
starts = [x for x in starts if pd.notna(x)]
created = [x for x in created if pd.notna(x)]
if not starts or not created:
    print('TIMING_REPLAY unavailable', flush=True)
else:
    start = ts(board_meta.get('import_finished_at'))
    stop = ts(board_meta.get('finished_at'))
    if pd.isna(start) or pd.isna(stop):
        raise RuntimeError('Original board preparation window was not retained.')
    moments = pd.date_range(start,stop,freq='30s').union(pd.DatetimeIndex([stop]))
    best = (0,None,{})
    freshness_blocked = 0
    eligibility_unknown = 0
    potential = (0,None)
    last = None
    for current in moments:
        eligible,reasons = env['combo_pool'](Replay(current),current,tier_mode='standard',forecast_lookup=lookup)
        assumed,_ = env['combo_pool'](Replay(current,True),current,tier_mode='standard',forecast_lookup=lookup)
        if len(assumed)>potential[0]:
            potential = (len(assumed),current.isoformat())
        last = len(eligible)
        if len(eligible)>best[0]:
            best = (len(eligible),current.isoformat(),reasons)
        freshness_blocked = max(freshness_blocked,reasons.get('Line source missing or stale',0))
        eligibility_unknown = max(eligibility_unknown,reasons.get('Roster or injury check missing/stale',0))
    print('TIMING_REPLAY_RETAINED_HEALTH',len(moments),best[0],best[1],
          'max_stale_rows',freshness_blocked,'max_missing_health_rows',eligibility_unknown,
          'end_count',last,'potential_if_missing_health_checks_passed',*potential,flush=True)
