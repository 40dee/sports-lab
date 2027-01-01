"""Read-only Turso transport for the API."""

from datetime import date, datetime, time, timedelta, timezone
import json
import logging
from time import monotonic
from zoneinfo import ZoneInfo
from urllib.parse import urlsplit

import requests
from urllib3.util import Timeout

from sports_api.memory import memory_mib


LOG = logging.getLogger('uvicorn.error')
# A Results page call that has not finished in this time is slow and is retried once.
RESULTS_PAGE_TIMEOUT = 10


class UpstreamUnavailable(Exception):
    pass


class UpstreamTimeout(Exception):
    pass


def log_page(namespace, kind, page, started, rows):
    LOG.info('store_page namespace=%s kind=%s page=%d duration_ms=%d rows=%d rss_mib=%.1f',
             namespace, kind, page, round((monotonic() - started) * 1000), rows, memory_mib())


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

    def _select(self, sql, args=(), timeout=5, *, operation='query', session=None, deadline=None, label=None):
        started = monotonic()
        if label:
            # Written before the download, so a crash still shows which read was running.
            LOG.info('store_read_start %s rss_mib=%.1f', label, memory_mib())
        try:
            options = {}
            if deadline is not None:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    raise UpstreamTimeout('Results request deadline expired')
                timeout = Timeout(total=min(timeout, remaining))
                options['stream'] = True
            post = session.post if session is not None else requests.post
            response = post(
                self.endpoint, headers=self.headers, allow_redirects=False, timeout=timeout, **options,
                json={'requests': [
                    {'type': 'execute', 'stmt': {'sql': sql, 'want_rows': True,
                     'args': [{'type': 'text', 'value': arg} for arg in args]}},
                    {'type': 'close'},
                ]},
            )
            if deadline is None:
                if response.status_code != 200:
                    raise UpstreamUnavailable
                if label:
                    LOG.info('store_read_received %s bytes=%d duration_ms=%d rss_mib=%.1f', label,
                             len(getattr(response, 'content', b'')),
                             round((monotonic() - started) * 1000), memory_mib())
                body = response.json()
            else:
                with response:
                    if response.status_code != 200:
                        raise UpstreamUnavailable
                    content = bytearray()
                    for chunk in response.iter_content(chunk_size=16_384):
                        if monotonic() >= deadline:
                            raise UpstreamTimeout('Results request deadline expired')
                        content.extend(chunk)
                    if monotonic() >= deadline:
                        raise UpstreamTimeout('Results request deadline expired')
                    body = json.loads(content)
            item = body['results'][0]
            if item['type'] != 'ok' or item['response']['type'] != 'execute':
                raise UpstreamUnavailable
            return [[cell.get('value') for cell in row]
                    for row in item['response']['result']['rows']]
        except requests.Timeout:
            raise UpstreamTimeout(f'{operation} timed out after {monotonic() - started:.1f}s') from None
        except (requests.RequestException, ValueError, KeyError, IndexError, TypeError):
            if deadline is not None and monotonic() >= deadline:
                raise UpstreamTimeout('Results request deadline expired') from None
            raise UpstreamUnavailable from None

    def ping(self):
        self._select('SELECT 1', timeout=2)

    def get(self, namespace, key):
        rows = self._select(
            'SELECT payload FROM sports_records WHERE namespace=? AND key=?', (namespace, key),
            operation=f'{namespace} point read', label=f'namespace={namespace} keys=1')
        return json.loads(rows[0][0]) if rows else None

    def records(self, keys):
        if not keys:
            return {}
        pairs = ','.join('(?,?)' for _ in keys)
        args = tuple(value for pair in keys for value in pair)
        namespaces = ', '.join(sorted({ns for ns, _ in keys}))
        rows = self._select(
            f'WITH wanted(ns,k) AS (VALUES {pairs}) '
            'SELECT r.namespace,r.key,r.payload FROM wanted CROSS JOIN sports_records AS r '
            'WHERE r.namespace=wanted.ns AND r.key=wanted.k', args,
            operation=f'batch read ({namespaces})',
            label=f'namespace={namespaces.replace(", ", ",")} keys={len(keys)}')
        return {(namespace, key): json.loads(payload) for namespace, key, payload in rows}

    def _pages(self, expression, namespace):
        cursor = ''
        page = 0
        while True:
            started = monotonic()
            page += 1
            predicate = " AND key GLOB 'the_odds_api_game_v2:*'" if namespace == 'source' else ''
            rows = self._select(
                f'SELECT key,{expression} FROM sports_records '
                f'WHERE namespace=? AND key>?{predicate} ORDER BY key LIMIT 200', (namespace, cursor),
                operation=f'{namespace} page ({expression})')
            log_page(namespace, 'updated' if expression == 'updated' else 'payload', page, started,
                     len(rows))
            yield from rows
            if len(rows) < 200:
                return
            cursor = rows[-1][0]

    def items(self, namespace):
        return [(key, json.loads(value)) for key, value in self._pages('payload', namespace)]

    def _projected_pages(self, namespace, expression, size=500):
        """Page a namespace `size` keys at a time, selecting only `expression` from each record."""
        cursor = ''
        page = 0
        while True:
            started = monotonic()
            page += 1
            rows = self._select(
                f"""WITH page AS MATERIALIZED (
                       SELECT key,payload FROM sports_records
                       WHERE namespace=? AND key>? ORDER BY key LIMIT {size}
                   )
                   SELECT key,{expression} FROM page ORDER BY key""",
                (namespace, cursor), timeout=20, operation=f'{namespace} projected page')
            log_page(namespace, 'projected', page, started, len(rows))
            yield from rows
            if len(rows) < size:
                return
            cursor = rows[-1][0]

    def combo_summaries(self):
        """The only combo fields hit rates use: day, size and each leg's tier and direction."""
        expression = """json_object(
            'day', page.payload -> '$.day', 'size', page.payload -> '$.size',
            'legs', json((SELECT json_group_array(json_object(
                        'direction', leg.value -> '$.direction',
                        'card', json_object('Line Type', leg.value -> '$.card."Line Type"')))
                    FROM json_each(page.payload, '$.legs') AS leg)))"""
        for key, value in self._projected_pages('combo', expression):
            yield key, json.loads(value)

    def combo_grade_states(self):
        for key, state in self._projected_pages('combo_grade', "page.payload -> '$.state'"):
            # A grade without a state keeps the caller's own default.
            yield key, {} if state is None else {'state': json.loads(state)}

    def goblin_forecasts(self, keys):
        """Frozen card and projection only, without the saved research snapshot."""
        keys = list(dict.fromkeys(keys))
        result = {}
        for offset in range(0, len(keys), 100):
            batch = keys[offset:offset + 100]
            started = monotonic()
            rows = self._select(
                """SELECT key, json_object('card', payload -> '$.card',
                       'result', json_object('projection', payload -> '$.result.projection'))
                   FROM sports_records WHERE namespace='forecast' AND key IN ("""
                + ','.join('?' * len(batch)) + ')', tuple(batch), operation='goblin forecast read')
            log_page('forecast', 'goblin', offset // 100 + 1, started, len(rows))
            result.update((key, json.loads(value)) for key, value in rows)
        return result

    def research_forecast_items(self):
        return [(key, json.loads(value)) for key, value in self._pages(
            "json_remove(payload,'$.snapshot','$.result.roster','$.result.game_context')",
            'forecast')]

    def research_forecasts_with_grades(self):
        """Page forecasts first, then look up only the grades for that page."""
        records = []
        grades = {}
        cursor = ''
        while True:
            rows = self._select(
                """WITH page AS MATERIALIZED (
                       SELECT key,payload FROM sports_records
                       WHERE namespace='forecast' AND key>? ORDER BY key LIMIT 200
                   )
                   SELECT page.key,
                          json_remove(page.payload,'$.snapshot','$.result.roster','$.result.game_context'),
                          grade.payload
                   FROM page LEFT JOIN sports_records AS grade
                     ON grade.namespace='grade' AND grade.key=page.key
                   ORDER BY page.key""",
                (cursor,), operation='research forecast and grade page')
            for key, forecast, grade in rows:
                records.append((key, json.loads(forecast)))
                if grade is not None:
                    grades[key] = json.loads(grade)
            if len(rows) < 200:
                return records, grades
            cursor = rows[-1][0]

    def results_pages(self, deadline, *, metadata_only=False):
        """Read at most 200 indexed forecasts and their exact grade keys per call.

        deadline is the whole load's budget. A slow page is retried once, same cursor.
        """
        card_fields = (
            'Fixture ID', 'Platform', 'Player', 'Stat Key', 'Period', 'Line',
            'Line Type', 'Line type', 'Start (UTC)', 'Stat', 'Game', 'Available Sides',
        )
        result_fields = (
            'selection_allowed', 'direction', 'tie', 'forecast_model',
            'analytical_forecast', 'projection', 'estimated_hit_probability',
            'raw_p_more', 'raw_p_less', 'market',
        )
        # Field names are constants. Preserve JSON booleans and nested response fields.
        def projected(prefix, names):
            pairs = (f"""'{name}', page.payload -> '$.{prefix}."{name}"'""" for name in names)
            return 'json_object(' + ','.join(pairs) + ')'

        fields = 'page.key,page.updated,grade.key,grade.updated'
        if not metadata_only:
            fields += (
                ",page.payload ->> '$.created_at',page.payload -> '$.event_id',"
                + projected('card', card_fields) + ',' + projected('result', result_fields)
                + """,grade.payload -> '$.actual',grade.payload ->> '$.outcome',
                      grade.payload ->> '$.status', grade.payload IS NOT NULL AND grade.payload <> '{}'"""
            )
        payload = ',payload' if not metadata_only else ''
        with requests.Session() as session:
            cursor = ''
            number = 0
            while True:
                number += 1
                for attempt in (1, 2):
                    now = monotonic()
                    remaining = deadline - now
                    if remaining <= 0:
                        raise UpstreamTimeout('Results load deadline expired')
                    try:
                        rows = self._select(
                            f"""WITH page AS MATERIALIZED (
                            SELECT key,updated{payload} FROM sports_records
                            WHERE namespace='forecast' AND key>? ORDER BY key LIMIT 200
                        )
                        SELECT {fields}
                        FROM page LEFT JOIN sports_records AS grade
                          ON grade.namespace='grade' AND grade.key=page.key
                        ORDER BY page.key""", (cursor,), timeout=min(RESULTS_PAGE_TIMEOUT, remaining),
                            session=session, deadline=min(deadline, now + RESULTS_PAGE_TIMEOUT),
                            operation='Results revision page' if metadata_only else 'Results data page')
                        break
                    except UpstreamTimeout:
                        if attempt == 2 or monotonic() >= deadline:
                            raise
                        LOG.warning('results_slow_page_retry phase=%s page=%d',
                                    'revision' if metadata_only else 'data', number)
                if monotonic() >= deadline:
                    raise UpstreamTimeout('Results load deadline expired')
                yield rows
                if len(rows) < 200:
                    return
                cursor = rows[-1][0]

    # Everything combo_live_check reads from a board card; each row carries much more.
    BOARD_CARD_FIELDS = (
        'Fixture ID', 'Platform', 'Player', 'Game', 'Stat Key', 'Period', 'Line', 'Line Type',
        'Start (UTC)', 'Tier Source', 'Tier Fetched At', 'Tier Observed At', 'Odds checked (UTC)',
    )

    def prizepicks_board_cards(self):
        """PrizePicks rows of the saved board, trimmed to the fields the eligibility check uses."""
        fields = ','.join(f"""'{name}', card.value -> '$."{name}"'""" for name in self.BOARD_CARD_FIELDS)
        rows = self._select(
            f"""SELECT json_object({fields}), card.value -> '$."Available Sides"'
                FROM sports_records AS r, json_each(r.payload, '$.v4_rows') AS card
                WHERE r.namespace='board' AND r.key='board'
                      AND lower(card.value ->> '$.Platform')='prizepicks'
                ORDER BY card.key""",
            timeout=15, operation='board PrizePicks cards', label='namespace=board cards=prizepicks')
        cards = []
        for fields_json, sides in rows:
            card = json.loads(fields_json)
            # A missing list and a null one mean different things, so only add it when saved.
            if sides is not None:
                card['Available Sides'] = json.loads(sides)
            cards.append(card)
        LOG.info('store_board_cards rows=%d rss_mib=%.1f', len(cards), memory_mib())
        return cards

    # What Plays needs from a row to filter it and to compare sportsbook prices.
    SLATE_CARD_FIELDS = BOARD_CARD_FIELDS + (
        'Stat', 'Decoded', 'Available Sides', 'Direction', 'Odds', 'Market ID', 'Provider fetched at',
    )

    def board_slate(self, day):
        """Today's board rows, every platform, trimmed to SLATE_CARD_FIELDS.

        Returns (positions, rows) in board order; positions let `board_cards_at` fetch full rows.
        """
        pacific = ZoneInfo('America/Los_Angeles')
        first = date.fromisoformat(day)
        # Providers can differ by up to 15 minutes, which is the comparison's matching window.
        start, end = (datetime.combine(d, time.min, pacific).astimezone(timezone.utc)
                      for d in (first, first + timedelta(days=1)))
        bounds = ((start - timedelta(minutes=15)).isoformat(), (end + timedelta(minutes=15)).isoformat())
        paths = [f'''card.value -> '$."{name}"\'''' for name in self.SLATE_CARD_FIELDS]
        fields = ','.join(f"'{name}', {path}" for name, path in zip(self.SLATE_CARD_FIELDS, paths))
        # One character per field: 1 means the row never had it, which differs from a saved null.
        missing = ' || '.join(f'(({path}) IS NULL)' for path in paths)
        tipoff = '''card.value ->> '$."Start (UTC)"\''''
        records = self._select(
            f"""SELECT card.key, json_object({fields}), {missing}
                FROM sports_records AS r, json_each(r.payload, '$.v4_rows') AS card
                WHERE r.namespace='board' AND r.key='board' AND {tipoff} IS NOT NULL
                      AND (julianday({tipoff}) IS NULL
                           OR (julianday({tipoff}) >= julianday(?) AND julianday({tipoff}) < julianday(?)))
                ORDER BY card.key""",
            bounds, timeout=20, operation='board slate rows', label='namespace=board cards=slate')
        positions, rows = [], []
        for position, fields_json, absent in records:
            row = json.loads(fields_json)
            for name, flag in zip(self.SLATE_CARD_FIELDS, str(absent)):
                if flag == '1':
                    del row[name]
            positions.append(int(position))
            rows.append(row)
        LOG.info('store_board_slate rows=%d rss_mib=%.1f', len(rows), memory_mib())
        return positions, rows

    def board_cards_at(self, positions):
        """Complete board rows at these positions, as saved."""
        records = self._select(
            """SELECT card.key, card.value
               FROM sports_records AS r, json_each(r.payload, '$.v4_rows') AS card
               WHERE r.namespace='board' AND r.key='board'
                     AND card.key IN (SELECT value FROM json_each(?))""",
            (json.dumps(list(positions)),), timeout=20, operation='board shown cards',
            label='namespace=board cards=shown')
        return {int(position): json.loads(value) for position, value in records}

    # Large namespaces whose records are added once; counting them never opens a payload.
    COUNT_ONLY = ('combo', 'combo_grade', 'forecast', 'grade', 'monte_carlo_results')

    def change_stamp(self, *namespaces):
        """One small query to notice that saved data moved while a view was being built.

        `updated` is stored after `payload`, so reading it makes the database walk the whole
        record. The large namespaces are therefore compared by record count only.
        """
        counted = tuple(name for name in namespaces if name in self.COUNT_ONLY)
        dated = tuple(name for name in namespaces if name not in self.COUNT_ONLY)
        parts = []
        for names, latest in ((counted, "''"), (dated, 'MAX(updated)')):
            if names:
                marks = ','.join('?' * len(names))
                parts.append(f"""SELECT namespace, COUNT(*), {latest} FROM sports_records
                    WHERE namespace IN ({marks})
                          AND (namespace<>'source' OR key GLOB 'the_odds_api_game_v2:*')
                    GROUP BY namespace""")
        rows = self._select(' UNION ALL '.join(parts) + ' ORDER BY 1', counted + dated,
                            timeout=20, operation='change stamp', label='change_stamp')
        return tuple(tuple(row) for row in rows)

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
                """WITH page AS MATERIALIZED (
                       SELECT key,payload FROM sports_records
                       WHERE namespace='forecast' AND key>? ORDER BY key LIMIT 200
                   ), dated AS MATERIALIZED (
                       SELECT key,payload,
                              julianday(json_extract(payload,'$.card."Start (UTC)"')) >= julianday(?)
                              AND julianday(json_extract(payload,'$.card."Start (UTC)"')) < julianday(?)
                                  AS in_slate
                       FROM page
                   )
                   SELECT key,
                          CASE WHEN in_slate THEN
                              json_remove(payload,'$.snapshot','$.result.roster','$.result.game_context')
                          END,
                          CASE WHEN in_slate THEN
                              COALESCE(json_extract(payload,'$.result.roster.athlete.headshot'),
                                       json_extract(payload,'$.snapshot.roster.headshot'))
                          END
                   FROM dated ORDER BY key""", (cursor, *bounds), operation='slate forecast page')
            for key, payload, portrait in rows:
                if payload is None:
                    continue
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
