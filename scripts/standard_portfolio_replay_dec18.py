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
from standard_combo_portfolio import legs_key, portfolio_id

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

# Export only replay inputs. Player, game and exact-leg identities are ordinal IDs.
import base64
import zlib
for day, combos in sorted(candidates.items()):
    legs = {}
    players = {}
    games = {}
    rows = []
    identities = {key:index for index,key in enumerate(sorted({portfolio_id(c) for c in combos}))}
    for combo in sorted(combos,key=lambda c:(c['created_at'],c['id'])):
        keys = []
        for leg in legs_key(combo):
            if leg not in legs:
                games.setdefault(leg[0],len(games))
                players.setdefault(leg[1],len(players))
                legs[leg]=[len(legs),games[leg[0]],players[leg[1]]]
            keys.append(legs[leg])
        rows.append([combo['created_at'],combo['ranking_score'],keys,identities[portfolio_id(combo)]])
    data=base64.b64encode(zlib.compress(json.dumps(rows,separators=(',',':')).encode())).decode()
    print('ANON_PORTFOLIO_INPUT',day,data,flush=True)
