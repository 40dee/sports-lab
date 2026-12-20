"""Read-only Turso transport for the API."""

from datetime import date, datetime, time, timedelta, timezone
import json
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import requests


class UpstreamUnavailable(Exception):
    pass


class UpstreamTimeout(Exception):
    pass


class TursoReader:
    def __init__(self, url, token):
        parsed = urlsplit(url.replace('libsql://', 'https://', 1))
        if (parsed.scheme != 'https' or not parsed.hostname
                or not parsed.hostname.endswith('.turso.io')
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in ('', '/') or not token):
            raise ValueError('Invalid read-only Turso configuration')
        self.endpoint = f'https://{parsed.netloc}/v2/pipeline'
        self.headers = {'Authorization': f'Bearer {token}'}

    def _select(self, sql, args=(), timeout=5):
        try:
            response = requests.post(
                self.endpoint, headers=self.headers, allow_redirects=False, timeout=timeout,
                json={'requests': [
                    {'type': 'execute', 'stmt': {'sql': sql, 'want_rows': True,
                     'args': [{'type': 'text', 'value': arg} for arg in args]}},
                    {'type': 'close'},
                ]},
            )
            if response.status_code != 200:
                raise UpstreamUnavailable
            item = response.json()['results'][0]
            if item['type'] != 'ok' or item['response']['type'] != 'execute':
                raise UpstreamUnavailable
            return [[cell.get('value') for cell in row]
                    for row in item['response']['result']['rows']]
        except requests.Timeout:
            raise UpstreamTimeout from None
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            raise UpstreamUnavailable from None

    def ping(self):
        self._select('SELECT 1', timeout=2)

    def get(self, namespace, key):
        rows = self._select(
            'SELECT payload FROM sports_records WHERE namespace=? AND key=?', (namespace, key))
        return json.loads(rows[0][0]) if rows else None

    def records(self, keys):
        pairs = ','.join('(?,?)' for _ in keys)
        args = tuple(value for pair in keys for value in pair)
        rows = self._select(
            'SELECT namespace,key,payload FROM sports_records '
            f'WHERE (namespace,key) IN (VALUES {pairs})', args)
        return {(namespace, key): json.loads(payload) for namespace, key, payload in rows}

    def _pages(self, expression, namespace):
        cursor = ''
        while True:
            predicate = " AND key GLOB 'the_odds_api_game_v2:*'" if namespace == 'source' else ''
            rows = self._select(
                f'SELECT key,{expression} FROM sports_records '
                f'WHERE namespace=? AND key>?{predicate} ORDER BY key LIMIT 200', (namespace, cursor))
            yield from rows
            if len(rows) < 200:
                return
            cursor = rows[-1][0]

    def items(self, namespace):
        return [(key, json.loads(value)) for key, value in self._pages('payload', namespace)]

    def research_forecast_items(self):
        return [(key, json.loads(value)) for key, value in self._pages(
            "json_remove(payload,'$.snapshot','$.result.roster','$.result.game_context')",
            'forecast')]

    def versions(self, *namespaces):
        return tuple((namespace, key, updated) for namespace in namespaces
                     for key, updated in self._pages('updated', namespace))

    def slate_forecast_items(self, day):
        pacific = ZoneInfo('America/Los_Angeles')
        start = date.fromisoformat(day)
        bounds = tuple(datetime.combine(d, time.min, pacific).astimezone(timezone.utc).isoformat()
                       for d in (start, start + timedelta(days=1)))
        cursor = ''
        out = []
        while True:
            rows = self._select(
                """SELECT key,json_remove(payload,'$.snapshot','$.result.roster','$.result.game_context'),
                          COALESCE(json_extract(payload,'$.result.roster.athlete.headshot'),
                                   json_extract(payload,'$.snapshot.roster.headshot'))
                   FROM sports_records WHERE namespace='forecast' AND key>?
                   AND julianday(json_extract(payload,'$.card."Start (UTC)"')) >= julianday(?)
                   AND julianday(json_extract(payload,'$.card."Start (UTC)"')) < julianday(?)
                   ORDER BY key LIMIT 200""", (cursor, *bounds))
            for key, payload, portrait in rows:
                value = json.loads(payload)
                value['portrait'] = json.loads(portrait) if portrait and portrait.startswith('{') else portrait
                out.append((key, value))
            if len(rows) < 200:
                return out
            cursor = rows[-1][0]

    def mc_v1_fantasy_items(self, keys):
        keys = list(keys)
        result = {}
        for offset in range(0, len(keys), 100):
            records = self.records([('monte_carlo_results', key) for key in keys[offset:offset + 100]])
            result.update({key: value for (_, key), value in records.items()})
        return result

    def get_many(self, namespace, keys):
        keys = list(dict.fromkeys(keys))
        result = {}
        for offset in range(0, len(keys), 100):
            records = self.records([(namespace, key) for key in keys[offset:offset + 100]])
            result.update({key: value for (_, key), value in records.items()})
        return result
