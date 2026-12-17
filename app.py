"""NBA workflow: durable records, forecasts, directional audits and paper ROI.
No function in this section requests OddsPAPI or places an order.
"""
from __future__ import annotations

from contextlib import contextmanager
import gc
import hashlib
import json
import math
import os
import sqlite3
import time
from datetime import datetime, timezone
from decimal import Decimal, ROUND_CEILING
from pathlib import Path

def _refresh_consensus_helpers():
    """Refresh pre-weighting helpers retained by a warm app process after deploy."""
    import importlib
    import market_compare
    if not hasattr(market_compare,'BOOK_WEIGHTS'):
        importlib.reload(market_compare)
    import line_edges
    if not hasattr(line_edges,'BOOK_WEIGHTS'):
        importlib.reload(line_edges)


_refresh_consensus_helpers()


def _refresh_settings_display():
    """Load readable Settings helpers retained by a warm process after deploy."""
    import importlib
    import audit_display
    if not hasattr(audit_display, 'render_fact_cards'):
        importlib.reload(audit_display)
    import the_odds_api
    if getattr(the_odds_api, 'READABLE_PROBE_UI', None) != 'sample-dropdown-v2':
        importlib.reload(the_odds_api)


_refresh_settings_display()


def _refresh_injury_news_helpers():
    """Reload the injury module when a warm Streamlit worker has the old API."""
    import importlib
    import injury_news

    live_helpers = ('card_news_key', 'live_status_for', 'news_warning',
                    'read_live_posts', 'LIVE_SNAPSHOT_KEY')
    if any(not hasattr(injury_news, name) for name in live_helpers):
        importlib.reload(injury_news)


_refresh_injury_news_helpers()

import numpy as np
import pandas as pd


def now():
    return datetime.now(timezone.utc).isoformat()


def json_safe(value):
    """Represent missing optional data as JSON null, never as NaN or zero."""
    if value is None or value is pd.NA or value is pd.NaT:
        return None
    if isinstance(value, dict):
        return {key: json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_safe(item) for item in value]
    if isinstance(value, np.ndarray):
        return json_safe(value.tolist())
    if isinstance(value, np.generic):
        return json_safe(value.item())
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if isinstance(value, Decimal) and not value.is_finite():
        return None
    return value


def validate_forecast_numbers(card, result):
    """Never freeze an invalid calculation as a real prediction."""
    fields = {"prop line": card.get("Line")}
    fields.update({name: result.get(name) for name in (
        "projection", "line", "gap", "minutes"
    )})
    for name, value in fields.items():
        try:
            valid = value is not None and math.isfinite(float(value))
        except (TypeError, ValueError, OverflowError):
            valid = False
        if not valid:
            raise ValueError(f"Missing or invalid {name}; forecast not saved.")


def encode(value):
    return json.dumps(
        json_safe(value),
        default=str,
        sort_keys=True,
        allow_nan=False,
    )


def identity(card):
    fields = (
        "Fixture ID",
        "Platform",
        "Player",
        "Stat Key",
        "Period",
        "Line",
        "Line Type",
    )
    values = [str(card.get(field)) for field in fields]
    return hashlib.sha256(encode(values).encode()).hexdigest()


def compact_forecast(value):
    record={k:v for k,v in value.items() if k!='snapshot'}
    record['result']={k:v for k,v in (value.get('result') or {}).items() if k not in ('game_context','roster','games')}
    context=(value.get('result') or {}).get('game_context') or {}
    if context.get('available'):
        record['combo_home_spread']=context.get('home_spread')
    record['portrait']=((value.get('result') or {}).get('roster') or {}).get('athlete',{}).get('headshot') or ((value.get('snapshot') or {}).get('roster') or {}).get('headshot')
    return record


def grading_forecast_projection(postgres, payload='payload'):
    """Keep the frozen identity verification inputs without loading the full forecast evidence."""
    fields = {
        'verified_event_id': ('verified_event_id',),
        'verified_team_id': ('verified_team_id',),
        'verified_game_roster': ('verified_game_roster',),
    }
    def value(path):
        if postgres:
            return payload + "::jsonb#>'{snapshot," + ','.join(path) + "}'"
        return "json_extract(" + payload + ",'$.snapshot." + '.'.join(path) + "')"

    make = 'jsonb_build_object' if postgres else 'json_object'
    roster = make + "('id'," + value(('roster', 'id')) + ",'displayName'," + value(('roster', 'displayName'))
    roster += ",'team'," + make + "('id'," + value(('roster', 'team', 'id')) + "))"
    identity = make + '(' + ','.join("'" + key + "'," + value(path) for key, path in fields.items())
    identity += ",'roster'," + roster + ')'
    if postgres:
        return ("jsonb_set(" + payload + "::jsonb - 'snapshot' #- '{result,game_context}' "
                "#- '{result,roster}' #- '{result,games}', '{grading_identity}', " + identity + ")::text")
    return ("json_set(json_remove(" + payload
            + ",'$.snapshot','$.result.game_context','$.result.roster','$.result.games'), '$.grading_identity', " + identity + ")")


class CompactViewStore:
    """UI-only read projection. Writes and individual reads use the full store."""
    ui_read_projection = True
    def __init__(self,store):self._store=store
    def __getattr__(self,name):return getattr(self._store,name)
    def slate_forecast_items(self,day):
        # Browsing needs only future games; Saved and Results retain all history.
        reader=getattr(self._store,'forecast_items',None)
        if callable(reader):
            after=pd.Timestamp.now(tz='UTC').floor('5min').isoformat()
            return reader(day=day,upcoming_after=after)
        return [(key,value) for key,value in self.items('forecast')
                if today_pregame((value.get('card') or {}).get('Start (UTC)'))]
    def get(self, namespace, key, default=None):
        if namespace != 'forecast':
            return self._store.get(namespace, key, default)
        reader = getattr(self._store, 'compact_forecast_get', None)
        if callable(reader):
            return reader(key, default)
        value = self._store.get(namespace, key)
        return compact_forecast(value) if value is not None else default

    def grading_forecast(self, key):
        reader = getattr(self._store, 'query', None)
        if not callable(reader):
            return self._store.get('forecast', key)
        postgres = self.remote and not getattr(self._store, 'endpoint', None)
        rows = reader("SELECT " + grading_forecast_projection(postgres)
                      + " FROM sports_records WHERE namespace='forecast' AND key=?", (key,), True)
        return json.loads(rows[0][0]) if rows else None

    def items(self,namespace):
        if namespace!='forecast':return self._store.items(namespace)
        if hasattr(self._store,'forecast_items'):return self._store.forecast_items()
        return [(key,compact_forecast(value)) for key,value in self._store.items(namespace)]


class Store:
    """Use PostgreSQL when configured; otherwise use local SQLite."""

    def __init__(
        self,
        path="sports_lab_workflow.sqlite3",
        url=None,
    ):
        self.path = str(path)
        self.url = url or os.getenv("DATABASE_URL", "")
        self.remote = bool(self.url)
        # Read-through cache is scoped to one Streamlit browser session.
        # Never persists data outside Neon and never replaces the database.
        self._read_cache = None
        if self.remote:
            try:
                st.session_state.pop("_neon_read_cache_v1",None)
                self._read_cache = st.session_state.setdefault("_neon_read_cache_v2", {})
            except Exception:
                pass

        with self.connection() as con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS sports_records ("
                "namespace TEXT NOT NULL, "
                "key TEXT NOT NULL, "
                "payload TEXT NOT NULL, "
                "updated TEXT NOT NULL, "
                "PRIMARY KEY(namespace,key))"
            )

    @contextmanager
    def connection(self):
        if self.remote:
            import psycopg

            con = psycopg.connect(
                self.url,
                connect_timeout=3,
            )
        else:
            con = sqlite3.connect(
                self.path,
                timeout=30,
            )
            con.execute("PRAGMA busy_timeout=30000")

        try:
            yield con
            con.commit()
        except Exception:
            con.rollback()
            raise
        finally:
            con.close()

    def query(self, sql, values=(), fetch=False):
        with self.connection() as con:
            statement = (
                sql.replace("?", "%s")
                if self.remote
                else sql
            )
            cursor = con.execute(statement, values)
            return cursor.fetchall() if fetch else None

    def put(
        self,
        namespace,
        key,
        value,
        immutable=False,
    ):
        # Immutable source snapshots are often shared by hundreds of props.
        # A successful earlier read/write proves this insert is unnecessary.
        if immutable and self._read_cache is not None:
            cached = self._read_cache.get(("get", namespace, key))
            listed = self._read_cache.get(("items", namespace, None))
            if (cached is not None and cached[1] is not None) or (listed is not None and key in dict(listed[1])):
                return
        suffix = (
            "DO NOTHING"
            if immutable
            else (
                "DO UPDATE SET "
                "payload=excluded.payload, "
                "updated=excluded.updated"
            )
        )

        written = self.query(
            "INSERT INTO sports_records VALUES (?,?,?,?) "
            "ON CONFLICT(namespace,key) " + suffix + " RETURNING key",
            (namespace, key, encode(value), now()), fetch=True,
        )
        if namespace=='forecast' and self._read_cache is not None:
            for cache_key in list(self._read_cache):
                if cache_key[0] in ('compact_forecast','coverage_forecast','research_forecast') and cache_key[1]=='forecast':
                    self._read_cache.pop(cache_key,None)
        # Update this record in cached lists. A single new forecast must not
        # force a download of every historic forecast on the next render.
        if self._read_cache is not None:
            import copy
            stamp = time.monotonic()
            if written:
                self._read_cache[("get", namespace, key)] = (stamp, json.loads(encode(value)))
                list_key = ("items", namespace, None)
                cached = self._read_cache.get(list_key)
                if cached is not None:
                    values = dict(cached[1])
                    values[key] = json.loads(encode(value))
                    # Preserve the original refresh deadline for other workers.
                    self._read_cache[list_key] = (cached[0], list(values.items()))
            else:
                self._read_cache.pop(("get", namespace, key), None)
                cached = self._read_cache.get(("items", namespace, None))
                if cached and key not in dict(cached[1]):
                    self._read_cache.pop(("items", namespace, None), None)
            while len(self._read_cache) > 32:
                self._read_cache.pop(next((k for k in self._read_cache if k[0] == "get"), next(iter(self._read_cache))))

    def _cached_read(self, kind, namespace, key, loader):
        large_namespaces = {'source', 'grade', 'combo', 'combo_grade'}
        if self._read_cache is None or (kind == 'items' and namespace in large_namespaces):
            return loader()
        import copy
        cache_key = (kind, namespace, key)
        cached = self._read_cache.get(cache_key)
        stamp = time.monotonic()
        if cached is not None and stamp - cached[0] < (1800 if kind in ('items', 'compact_forecast', 'research_forecast', 'combo_audit') or (kind == 'get' and namespace in {'forecast', 'combo', 'source'} and key != 'dashboard:goblin-suggestions') or (kind == 'get' and namespace == 'grade' and isinstance(cached[1], dict) and cached[1].get('status') == 'FINAL') else 120):
            return copy.deepcopy(cached[1])
        result = loader()
        self._read_cache[cache_key] = (stamp, copy.deepcopy(result))
        while len(self._read_cache) > 32:
            self._read_cache.pop(next((k for k in self._read_cache if k[0] == "get"), next(iter(self._read_cache))))
        return result

    def get(self, namespace, key, default=None):
        if self._read_cache is not None:
            snapshot = self._read_cache.get(("items", namespace, None))
            if namespace not in {'forecast', 'grade', 'combo', 'combo_grade', 'source', 'audit_error', 'grade_run'} and snapshot is not None and time.monotonic() - snapshot[0] < 120:
                import copy
                return copy.deepcopy(dict(snapshot[1]).get(key, default))
        def load():
            rows = self.query(
                "SELECT payload FROM sports_records "
                "WHERE namespace=? AND key=?",
                (namespace, key), True,
            )
            return json.loads(rows[0][0]) if rows else None
        value = self._cached_read("get", namespace, key, load)
        return value if value is not None else default

    def items(self, namespace):
        def load():
            rows = self.query(
                "SELECT key,payload FROM sports_records "
                "WHERE namespace=? AND (? <> 'combo' OR key <> 'dashboard:goblin-suggestions') ORDER BY updated,key",
                (namespace, namespace), True,
            )
            return [(key, json.loads(payload)) for key, payload in rows]
        return self._cached_read("items", namespace, None, load)

    def mc_v1_fantasy_items(self, keys):
        namespace = 'monte_carlo_results'
        keys = tuple(sorted(set(keys)))

        def load():
            records = {}
            for offset in range(0, len(keys), 100):
                batch = keys[offset:offset + 100]
                placeholders = ','.join('?' for _ in batch)
                rows = self.query(
                    'SELECT key,payload FROM sports_records WHERE namespace=? AND key IN (' + placeholders + ')',
                    (namespace, *batch), True,
                )
                records.update((key, json.loads(payload)) for key, payload in rows)
            return records

        return self._cached_read('mc_v1_fantasy', namespace, keys, load)

    def combo_audit_items(self, day=None, recent_limit=None, *, after=None):
        """UI-only joined reads; bounded HTTP pages, compact all-history summaries."""
        def load():
            pg=self.remote and not getattr(self,'endpoint',None)
            field=lambda alias,name: (f"({alias}.payload::jsonb->>'{name}')" if pg else f"json_extract({alias}.payload,'$.{name}')")
            # Keep only fields needed by the hit-rate calculation, including leg eligibility.
            if recent_limit is None:
                legs=("COALESCE((SELECT jsonb_agg(jsonb_build_object('direction',l->'direction','card',jsonb_build_object('Line Type',l->'card'->'Line Type'))) FROM jsonb_array_elements(c.payload::jsonb->'legs') l),'[]'::jsonb)" if pg else
                    "json(COALESCE((SELECT json_group_array(json_object('direction',json_extract(l.value,'$.direction'),'card',json_object('Line Type',json_extract(l.value,'$.card.\"Line Type\"')))) FROM json_each(c.payload,'$.legs') l),'[]'))")
                pairs=",".join("'"+name+"',"+field('c',name) for name in ('day','size','policy','created_at','ranking_score'))
                ranking="c.payload::jsonb->'ranking_model'" if pg else "json_extract(c.payload,'$.ranking_model')"
                expr=("jsonb_build_object("+pairs+",'ranking_model',"+ranking+",'legs',"+legs+")::text" if pg else "json_object("+pairs+",'ranking_model',"+ranking+",'legs',"+legs+")")
            else:
                expr="c.payload"
            grade="g.payload" if recent_limit is not None else field('g','state')
            sql="SELECT c.key,"+expr+","+grade+" FROM sports_records c LEFT JOIN sports_records g ON g.namespace='combo_grade' AND g.key=c.key WHERE c.namespace='combo' AND c.key <> 'dashboard:goblin-suggestions'"
            args=[]
            if day is not None:
                sql+=" AND "+field('c','day')+"=?";args.append(day)
            if after is not None:
                rows = self.query(sql + " AND c.key>? ORDER BY c.key LIMIT 50", tuple(args + [after]), True)
                out = []
                for key, payload, state in rows:
                    combo = json.loads(payload)
                    combo['size'] = int(combo['size'])
                    out.append((key, combo, {'state': state} if state else {}))
                return out
            out=[]
            if recent_limit is not None:
                # Fetch only the latest requested records, in small response batches.
                keys=self.query("SELECT c.key FROM sports_records c WHERE c.namespace='combo' AND c.key <> 'dashboard:goblin-suggestions'"+(" AND "+field('c','day')+"=?" if day is not None else "")+" ORDER BY "+field('c','created_at')+" DESC,c.key DESC LIMIT ?",tuple(args+[int(recent_limit)]),True)
                for offset in range(0,len(keys),10):
                    batch=[key for (key,) in keys[offset:offset+10]]
                    rows=self.query(sql+" AND c.key IN ("+','.join('?' for _ in batch)+")",tuple(args+batch),True)
                    out.extend((k,json.loads(p),json.loads(g) if g else {}) for k,p,g in rows)
            else:
                cursor=''
                while True:
                    rows=self.query(sql+" AND c.key>? ORDER BY c.key LIMIT 100",tuple(args+[cursor]),True)
                    for k,p,g in rows:
                        c=json.loads(p);c['size']=int(c['size'])
                        out.append((k,c,{'state':g} if g else {}))
                    if len(rows)<100:break
                    cursor=rows[-1][0]
            return out
        return self._cached_read('combo_audit','combo',(day,recent_limit),load)

    def compact_forecast_get(self, key, default=None):
        return dict(self.forecast_items(keys=(key,))).get(key, default)

    def items_by_keys(self, namespace, keys):
        keys = tuple(dict.fromkeys(keys))
        out = {}
        for offset in range(0, len(keys), 50):
            batch = keys[offset:offset + 50]
            rows = self.query('SELECT key,payload FROM sports_records WHERE namespace=? AND key IN ('
                              + ','.join('?' for _ in batch) + ')', (namespace, *batch), True)
            out.update((key, json.loads(payload)) for key, payload in rows)
        return out

    def combo_dates(self):
        field = ("payload::jsonb->>'day'" if self.remote and not getattr(self, 'endpoint', None)
                 else "json_extract(payload,'$.day')")
        rows = self.query("SELECT DISTINCT " + field + " FROM sports_records "
                          "WHERE namespace='combo' AND key <> 'dashboard:goblin-suggestions'", (), True)
        return sorted({day for day, in rows if day}, reverse=True)

    def save_moved_line_preview(self, key, preview):
        if self.remote and not getattr(self, 'endpoint', None):
            expression = "jsonb_set(payload::jsonb, '{dashboard_preview}', CAST(? AS jsonb))::text"
        else:
            expression = "json_set(payload, '$.dashboard_preview', json(?))"
        self.query("UPDATE sports_records SET payload=" + expression
                   + " WHERE namespace='moved_line_tracker' AND key=?", (encode(preview), key))

    def moved_line_previews(self, day, published_at, offset=0):
        postgres = self.remote and not getattr(self, 'endpoint', None)
        preview = ("(payload::jsonb->'dashboard_preview')::text" if postgres
                   else "json_extract(payload,'$.dashboard_preview')")
        date = ("payload::jsonb#>>'{dashboard_preview,day}'" if postgres
                else "json_extract(payload,'$.dashboard_preview.day')")
        score = ("(payload::jsonb#>>'{dashboard_preview,pick,Hit if no push}')::double precision" if postgres
                 else "CAST(json_extract(payload,'$.dashboard_preview.pick.\"Hit if no push\"') AS REAL)")
        published = ("payload::jsonb#>>'{dashboard_preview,published_at}'" if postgres
                     else "json_extract(payload,'$.dashboard_preview.published_at')")
        return [json.loads(value) for value, in self.query(
            "SELECT " + preview + " FROM sports_records WHERE namespace='moved_line_tracker' AND "
            + date + "=? AND " + published + "=? ORDER BY " + score + " DESC,key LIMIT 50 OFFSET ?",
            (day, published_at, offset), True)]

    def forecast_dates(self):
        postgres = self.remote and not getattr(self, 'endpoint', None)
        field = ("payload::jsonb#>>'{card,Start (UTC)}'" if postgres
                 else "json_extract(payload,'$.card.\"Start (UTC)\"')")
        # UTC hours map unambiguously to Pacific dates including DST transitions.
        hours = self.query('SELECT DISTINCT substr(' + field + ',1,13) FROM sports_records WHERE namespace=?',
                           ('forecast',), True)
        dates = {slate_day(stamp) for (hour,) in hours if hour
                 and pd.notna(stamp := utc_timestamp(hour + ':00:00Z'))}
        return sorted(dates, reverse=True)

    def page_items(self, namespace, page=1):
        rows = self.query(
            "SELECT key,payload FROM sports_records WHERE namespace=? "
            "ORDER BY updated DESC,key DESC LIMIT 50 OFFSET ?",
            (namespace, (page - 1) * 50), True,
        )
        return [(key, json.loads(payload)) for key, payload in rows]

    def namespace_count(self, namespace):
        return int(self.query("SELECT count(*) FROM sports_records WHERE namespace=?",
                              (namespace,), True)[0][0])

    def forecast_items(self, day=None, metadata_only=False, upcoming_after=None, research_only=False, keys=None):
        def load():
            # Strip bulky evidence inside the database, before network transfer.
            # Keyset pagination bounds each libSQL HTTP response in memory.
            postgres=self.remote and not getattr(self,'endpoint',None)
            expression=("(payload::jsonb - 'snapshot' #- '{result,game_context}' #- '{result,roster}' #- '{result,games}')::text" if postgres
                else "json_remove(payload,'$.snapshot','$.result.game_context','$.result.roster','$.result.games')")
            portrait=("COALESCE(payload::jsonb#>'{result,roster,athlete,headshot}',payload::jsonb#>'{snapshot,roster,headshot}')::text" if postgres
                else "COALESCE(json_extract(payload,'$.result.roster.athlete.headshot'),json_extract(payload,'$.snapshot.roster.headshot'))")
            spread = ("CASE WHEN payload::jsonb#>>'{result,game_context,available}'='true' THEN payload::jsonb#>>'{result,game_context,home_spread}' END" if postgres
                else "CASE WHEN json_extract(payload,'$.result.game_context.available')=1 THEN json_extract(payload,'$.result.game_context.home_spread') END")
            if metadata_only:
                expression=("jsonb_build_object('id',payload::jsonb->'id','card',payload::jsonb->'card','created_at',payload::jsonb->'created_at','event_id',payload::jsonb->'event_id')::text" if postgres
                    else "json_object('id',json_extract(payload,'$.id'),'card',json_extract(payload,'$.card'),'created_at',json_extract(payload,'$.created_at'),'event_id',json_extract(payload,'$.event_id'))")
                portrait='NULL'
                spread='NULL'
            if research_only:
                # Results need compact predictions and market quotes, not complete
                # model evidence, history windows, portraits or source snapshots.
                card_fields=('Fixture ID','Platform','Player','Stat Key','Period','Line','Line Type',
                             'Game','Start (UTC)','Stat','Available Sides')
                def projection(fields,prefix=''):
                    pairs=[]
                    for field in fields:
                        escaped=field.replace("'","''")
                        value=("payload::jsonb" + ("->'"+prefix+"'" if prefix else "")+"->'"+escaped+"'"
                               if postgres else "json_extract(payload,'$."+(prefix+"." if prefix else "")+'"'+field+'"'+ "')")
                        pairs.extend(("'"+escaped+"'",value))
                    return ('jsonb_build_object' if postgres else 'json_object')+'('+','.join(pairs)+')'
                fields=projection(('id','created_at','event_id'))
                card=projection(card_fields,'card')
                result=projection(('direction','projection','selection_allowed','tie','estimated_hit_probability','raw_p_more','raw_p_less','calibrated_probability','market','forecast_model','analytical_forecast'),'result')
                if postgres:
                    expression="("+fields+" || jsonb_build_object('card',"+card+",'result',"+result+"))::text"
                else:
                    expression="json_set("+fields+",'$.card',"+card+",'$.result',"+result+")"
                portrait='NULL'
                spread='NULL'
            where='';bounds=()
            if day is not None:
                start=pd.Timestamp(day,tz=SLATE_TIMEZONE)
                lower=start.tz_convert('UTC').isoformat()
                if upcoming_after is not None:lower=max(lower,upcoming_after)
                upper=(start+pd.DateOffset(days=1)).tz_convert('UTC').isoformat()
                field=("payload::jsonb#>>'{card,Start (UTC)}'" if postgres
                    else "json_extract(payload,'$.card.\"Start (UTC)\"')")
                where=' AND '+field+'>=? AND '+field+'<?'
                bounds=(lower,upper)
            if keys is not None:
                if not keys:
                    return []
                where += ' AND key IN (' + ','.join('?' for _ in keys) + ')'
                bounds += tuple(keys)
            result=[];after=''
            page_size=50
            while True:
                page=self.query('SELECT key,'+expression+','+portrait+','+spread+' FROM sports_records '
                    'WHERE namespace=? AND key>?'+where+' ORDER BY key LIMIT '+str(page_size),('forecast',after)+bounds,True)
                for key,payload,photo,home_spread in page:
                    record=json.loads(payload)
                    if home_spread is not None:
                        record['combo_home_spread']=home_spread
                    if photo:
                        try:record['portrait']=json.loads(photo)
                        except (ValueError,TypeError):record['portrait']=photo
                    result.append((key,record))
                if len(page)<page_size:return result
                after=page[-1][0]
        if keys is not None or (research_only and day is not None):
            return load()
        return self._cached_read('research_forecast' if research_only else 'coverage_forecast' if metadata_only else 'compact_forecast','forecast',(day,upcoming_after) if upcoming_after is not None else day,load)

    def research_forecast_items(self, day=None):
        return self.forecast_items(day=day, research_only=True)

    def slate_forecast_items(self, day):
        return self.forecast_items(day=day)

    def coverage_forecast_items(self, day):
        return self.forecast_items(day=day,metadata_only=True)

    def export(self):
        rows = self.query(
            "SELECT namespace,key,payload,updated "
            "FROM sports_records ORDER BY namespace,key",
            fetch=True,
        )

        return encode({
            "format": "sports-lab-workspace-v2",
            "records": [list(row) for row in rows],
        })

    def restore(self, value):
        if (
            value.get("format") != "sports-lab-workspace-v2"
            or not isinstance(value.get("records"), list)
        ):
            raise ValueError("Unsupported workspace backup.")

        allowed = {
            "watchlist",
            "board",
            "forecast",
            "grade",
            "model",
            "model_review",
            "ticket",
            "maintenance",
            "legacy",
            "source",
            "paper_forecast",
            "paper_settlement",
            "preparation",
            "calculation_status",
            "grade_run",
            "automation",
            "audit_error",
            "health",
            "coverage",
            "board_run", "board_run_history", "board_download",
            "input_health",
            "request_budget",
            "odds_cache", "odds_lock", "odds_fixture", "odds_refresh", "odds_status",
            "combo", "combo_grade", "combo_suggestions", "combo_actual", "combo_played",
            "combo_cohort", "combo_model", "combo_review", "combo_ranking", "goblin_combo",
            "pick_reliability_model", "pick_reliability_evaluation", "model_daily_evaluation",
        }

        checked = []

        for row in value["records"]:
            if (
                not isinstance(row, list)
                or len(row) != 4
                or row[0] not in allowed
            ):
                raise ValueError("Invalid backup row.")

            namespace, key, payload, stamp = row

            if (
                not all(isinstance(item, str) for item in row)
                or len(key) > 300
            ):
                raise ValueError("Invalid backup fields.")

            parsed = json.loads(payload)

            if not isinstance(parsed, dict) and not (
                namespace == 'request_budget' and type(parsed) is int and parsed >= 0
            ):
                raise ValueError("Invalid record payload.")

            pd.to_datetime(
                stamp,
                utc=True,
                errors="raise",
            )

            checked.append((
                namespace,
                key,
                encode(parsed),
                stamp,
            ))

        with self.connection() as con:
            sql = (
                "INSERT INTO sports_records VALUES (?,?,?,?) "
                "ON CONFLICT(namespace,key) DO NOTHING"
            )

            if self.remote:
                sql = sql.replace("?", "%s")

            for row in checked:
                con.execute(sql, row)

        return len(checked)


def fee_estimate(
    price,
    count,
    multiplier,
    precision="0.0001",
):
    """Estimate one all-taker fill with explicit balance rounding."""

    price = Decimal(str(price))
    count = Decimal(str(count))
    multiplier = Decimal(str(multiplier))
    grid = Decimal(precision)

    if not all(
        value.is_finite()
        for value in (price, count, multiplier, grid)
    ):
        raise ValueError("Fee inputs must be finite.")

    if (
        not 0 < price < 1
        or count <= 0
        or count != count.to_integral_value()
        or multiplier < 0
        or grid not in (Decimal(".0001"), Decimal(".01"))
    ):
        raise ValueError("Invalid fee inputs.")

    trade_fee = (
        multiplier
        * Decimal(".07")
        * count
        * price
        * (1 - price)
    ).quantize(
        Decimal(".000001"),
        rounding=ROUND_CEILING,
    )

    cost = count * price

    total = (
        ((cost + trade_fee) / grid)
        .to_integral_value(rounding=ROUND_CEILING)
        * grid
    )

    return {
        "fee": float(total - cost),
        "total": float(total),
        "break_even": float(total / count),
    }


def kalshi_fee_metadata(fetch, ticker):
    market = fetch("markets/" + ticker).get("market", {})

    if (
        market.get("ticker") != ticker
        or not market.get("event_ticker")
    ):
        raise ValueError(
            "Exact contract event could not be verified."
        )

    event_ticker = market["event_ticker"]
    series_ticker = ticker.split("-", 1)[0]

    metadata = fetch(
        "series/" + series_ticker
    ).get("series", {})

    if metadata.get("ticker") != series_ticker:
        raise ValueError(
            "Series fees could not be verified."
        )

    kind = metadata.get("fee_type")
    multiplier = metadata.get("fee_multiplier")
    changes = []
    cursor = ""

    for _ in range(20):
        params = {
            "event_ticker": event_ticker,
            "limit": 1000,
        }

        if cursor:
            params["cursor"] = cursor

        page = fetch("events/fee_changes", params)

        if not isinstance(
            page.get("event_fee_changes"),
            list,
        ):
            raise ValueError(
                "Event fee overrides could not be verified."
            )

        changes.extend(
            change
            for change in page["event_fee_changes"]
            if change.get("event_ticker") == event_ticker
        )

        cursor = page.get("cursor", "")

        if not cursor:
            break

    if cursor:
        raise ValueError(
            "Event fee pagination incomplete."
        )

    effective = [
        change
        for change in changes
        if pd.to_datetime(
            change["scheduled_ts"],
            utc=True,
        ) <= pd.Timestamp.now(tz="UTC")
    ]

    if effective:
        latest = max(
            effective,
            key=lambda change: pd.to_datetime(
                change["scheduled_ts"],
                utc=True,
            ),
        )

        kind = latest.get("fee_type_override") or kind

        if latest.get("fee_multiplier_override") is not None:
            multiplier = latest["fee_multiplier_override"]

    if (
        kind not in (
            "quadratic",
            "quadratic_with_maker_fees",
        )
        or multiplier is None
    ):
        raise ValueError("This fee model is not mapped.")

    if (
        not math.isfinite(float(multiplier))
        or float(multiplier) < 0
    ):
        raise ValueError("Invalid fee multiplier.")

    return {
        "type": kind,
        "multiplier": float(multiplier),
        "checked_at": now(),
    }


def confirmed_recap_dnp(summary, player_id):
    """Resolve explicit same-game absence, with an exact ID-to-name association."""
    import re
    from html import unescape
    article = summary.get('article') or {}
    event_id = str(summary.get('header', {}).get('id', ''))
    if not event_id or str(article.get('gameId', '')) != event_id or article.get('type') != 'Recap':
        return None
    story = str(article.get('story', ''))
    names = set()
    for group in summary.get('injuries', []):
        for injury in group.get('injuries', []):
            athlete = injury.get('athlete', {})
            if str(athlete.get('id', '')) == str(player_id):
                names.update(str(athlete.get(k) or '') for k in ('displayName', 'fullName'))
    anchor = (r'<a\b[^>]*href=["\'][^"\']*/player/_/id/' + re.escape(str(player_id)) +
              r'(?:/[^"\']*)?["\'][^>]*>([^<]+)</a>')
    names.update(unescape(n) for n in re.findall(anchor, story, flags=re.I))
    names.discard('')
    plain = unescape(re.sub(r'<[^>]+>', ' ', story))
    plain = re.split(r'Up next', plain, flags=re.I)[0]
    plain = re.sub(r'\s+', ' ', plain)
    evidence = None
    for name in sorted(names):
        who = r'\b' + re.escape(name) + r'\b'
        # Explicit retrospective absence only. Injury status alone, a missing
        # boxscore row, a missed shot, or a future absence never establish DNP.
        patterns = [
            who + r'\s+did not play\b',
            who + r'\s+(?:\([^)]*\)\s*)?(?:also\s+)?sat out\b',
            who + r'\s+(?:\([^)]*\)\s*)?missed (?:the|his \w+(?: straight)?) game\b',
            r'\b(?:were|was|played|playing)(?:\s+(?:also|Sunday|Monday|Tuesday|Wednesday|Thursday|Friday|Saturday)){0,2} without\b[^.!?]{0,180}?' + who,
            r'\brested\s+' + who,
            who + r'\s*(?:\([^)]*\))?\s+and\s+[^.!?]{1,100}?\s+each sat\b',
            who + r'\s*(?:\([^)]*\))?\s+each sat\b',
        ]
        for pattern in patterns:
            match = re.search(pattern, plain, flags=re.I)
            if match:
                prefix = plain[max(0, plain.rfind('.', 0, match.start()) + 1):match.start()]
                if re.search(r'\b(?:will|would|could|might|expected to)\b', prefix, re.I):
                    continue
                evidence = match.group(0)
                break
        if evidence:
            break
    if not evidence:
        return None
    return {'status': 'DNP', 'actual': None,
            'verification': 'Same-game ESPN recap explicitly states this player did not play.',
            'source': 'ESPN game recap', 'source_event_id': event_id,
            'source_article_id': str(article.get('id', '')), 'evidence': evidence}


def missing_actual_reason(summary, player_id, columns):
    """Distinguish identity/appearance gaps from incomplete statistic fields."""
    rows = [(section.get('labels', []), athlete)
            for group in summary.get('boxscore', {}).get('players', [])
            for section in group.get('statistics', [])
            for athlete in section.get('athletes', [])
            if str(athlete.get('athlete', {}).get('id', '')) == str(player_id)]
    if not rows:
        statuses = {str(injury.get('status', ''))
                    for group in summary.get('injuries', [])
                    for injury in group.get('injuries', [])
                    if str(injury.get('athlete', {}).get('id', '')) == str(player_id)}
        if 'Out' in statuses:
            return 'Final game: player listed Out, absent from boxscore; DNP not explicitly confirmed'
        return 'Final game: exact player ID absent from boxscore; appearance or identity needs verification'
    missing = set()
    for labels, athlete in rows:
        values = athlete.get('stats', [])
        if len(labels) != len(values):
            return 'Final game: player boxscore labels and values are incomplete'
        stats = dict(zip(labels, values))
        for column in ['MIN'] + list(columns or []):
            label = {'TOV': 'TO', 'FG3M': '3PT'}.get(column, column)
            if stats.get(label) in (None, '', '--', '-'):
                missing.add(label)
    if missing:
        return 'Final game: player row missing fields: ' + ', '.join(sorted(missing))
    return 'Final game: conflicting or invalid player boxscore values; review required'


def completed_actual(summary, player_id, columns):
    header = summary.get("header", {})
    competitions = header.get("competitions", [])

    if (
        len(competitions) != 1
        or not competitions[0]
        .get("status", {})
        .get("type", {})
        .get("completed")
    ):
        return None

    appearances = []

    for group in summary.get("boxscore", {}).get("players", []):
        for section in group.get("statistics", []):
            labels = section.get("labels", [])

            for athlete in section.get("athletes", []):
                returned_id = (
                    athlete.get("athlete", {}).get("id")
                )

                if str(returned_id) != str(player_id):
                    continue

                if athlete.get("didNotPlay") is True:
                    appearances.append({
                        "status": "DNP",
                        "actual": None,
                    })
                    continue

                values = athlete.get("stats", [])

                if len(labels) != len(values):
                    continue

                stats = dict(zip(labels, values))
                minute_parts = str(
                    stats.get("MIN", "")
                ).split(":")

                try:
                    minutes = float(minute_parts[0])

                    if len(minute_parts) == 2:
                        minutes += float(minute_parts[1]) / 60

                    if minutes <= 0:
                        appearances.append({
                            "status": "DNP",
                            "actual": None,
                        })
                        continue

                    numeric = {}

                    for column in columns:
                        source_column = {
                            "TOV": "TO",
                            "FG3M": "3PT",
                        }.get(column, column)

                        raw = stats.get(source_column)

                        if column == "FG3M":
                            raw = str(raw).split("-")[0]

                        number = float(raw)

                        if (
                            not math.isfinite(number)
                            or number < 0
                        ):
                            raise ValueError("Missing stat.")

                        numeric[column] = number

                    appearances.append({
                        "status": "FINAL",
                        "actual": sum(numeric.values()),
                        "minutes": minutes,
                        "stats": numeric,
                    })

                except (ValueError, TypeError):
                    continue

    matching_rows = any(str(athlete.get('athlete', {}).get('id', '')) == str(player_id)
                        for group in summary.get('boxscore', {}).get('players', [])
                        for section in group.get('statistics', [])
                        for athlete in section.get('athletes', []))
    if not matching_rows:
        # Summary injury feeds can reflect current rather than historical status.
        # An Out listing alone never establishes absence from this specific game.
        # Require explicit event-specific retrospective evidence instead.
        verified = confirmed_recap_dnp(summary, player_id)
        if verified:
            return verified

    unique = {
        encode(appearance): appearance
        for appearance in appearances
    }

    return (
        next(iter(unique.values()))
        if len(unique) == 1
        else None
    )


def espn_injury_player_id(athlete):
    """ESPN injuries may expose identity only in official player links."""
    import re
    from urllib.parse import urlparse
    if athlete.get('id') is not None:
        return str(athlete['id'])
    ids = set()
    for link in athlete.get('links') or []:
        parsed = urlparse(str(link.get('href') or ''))
        if parsed.hostname not in ('espn.com', 'www.espn.com'):
            continue
        match = re.search(r'/nba/player/(?:[^/]+/)*id/(\d+)(?:/|$)', parsed.path)
        if match:
            ids.add(match.group(1))
    return next(iter(ids)) if len(ids) == 1 else None


def roster_name_key(name):
    """Allow missing generational suffixes only inside a verified matchup."""
    import re
    import unicodedata
    name = str(name or '').strip()
    if ',' in name:
        last, first = name.split(',', 1)
        name = first.strip() + ' ' + last.strip()
    name = re.sub(r'\s+(?:jr\.?|sr\.?|ii|iii|iv)\s*$', '', name, flags=re.I)
    name = unicodedata.normalize('NFKD', name).encode('ascii', 'ignore').decode().lower()
    return re.sub(r'[^a-z0-9]', '', name)


def pick_offered_sides(card):
    if 'Available Sides' in card:
        raw = card.get('Available Sides')
        if not isinstance(raw, (list, tuple, set)):
            return None
        sides = {str(value).strip().upper() for value in raw}
        if sides - {'MORE','LESS'}:
            return None
        return tuple(sorted(sides))
    if str(card.get('Platform','')).strip().lower() != 'prizepicks':
        return ('MORE','LESS')
    # Do not infer two-sided availability for a special or unknown line.
    if str(card.get('Line Type','')).strip().lower() in ('standard','regular'):
        return ('MORE','LESS')
    return None


def pick_is_selectable(card, result):
    # selection_allowed in an old forecast describes its original metadata.
    # Re-check the unchanged model direction against the current exact line.
    if not result or result.get('tie'):
        return False
    sides = pick_offered_sides(card)
    return sides is not None and str(result.get('direction','')).upper() in sides


def pick_side_note(card, result):
    if pick_is_selectable(card, result):
        sides = pick_offered_sides(card)
        return sides[0] + ' only' if len(sides) == 1 else 'MORE and LESS offered'
    if result.get('tie'):
        return 'Projection equals the line. Pass.'
    sides = pick_offered_sides(card)
    if sides is None:
        return 'Offered sides are unverified. No selectable pick.'
    direction = str(result.get('direction','')).upper()
    if direction and direction not in sides:
        offered = ' and '.join(sides) + ' only' if sides else 'No offered side'
        return offered + ' · Model estimate: ' + direction + '. Pass; the direction is not flipped.'
    return 'Original forecast was not entry-eligible. Retained for the model audit only.'


def pick_display_label(card, result):
    if not pick_is_selectable(card, result):
        return 'VERIFY SIDES' if pick_offered_sides(card) is None else 'PASS'
    return '↑ MORE' if str(result.get('direction')).upper() == 'MORE' else '↓ LESS'


def model_direction_label(result):
    """The model output and platform eligibility are separate facts."""
    if not result:return 'Not calculated'
    if result.get('tie'):return 'PASS · equal to line'
    try:
        if not math.isfinite(float(result.get('projection'))):return 'Not calculated'
    except (ValueError,TypeError,OverflowError):return 'Not calculated'
    return {'MORE':'↑ MORE','LESS':'↓ LESS'}.get(str(result.get('direction','')).upper(),'Not calculated')


# Combo snapshots are paper research, never platform orders or inferred payouts.
COMBO_POLICIES = ('balanced-v1', 'diverse-v1')
COMBO_RULES_URL = 'https://www.prizepicks.com/help-center/payouts'


def combo_clock(reference=None):
    return pd.Timestamp.now(tz='UTC') if reference is None else pd.to_datetime(reference, utc=True)


def saved_forecast_records(store, reference=None, coverage=False):
    """Paged compact reads keep bulky evidence out of board preparation."""
    if reference is not None:
        metadata=getattr(store,'coverage_forecast_items',None)
        if coverage and callable(metadata):return metadata(slate_day(reference))
        scoped=getattr(store,'slate_forecast_items',None)
        if callable(scoped):return scoped(slate_day(reference))
    reader=getattr(store,'forecast_items',None)
    return reader() if callable(reader) else store.items('forecast')


def ui_number(value, default=None):
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default



def combo_stat_key(card):
    return ('FANTASY',) if fantasy_weights(card) else tuple(sorted(set(market_columns(card) or ())))


def combo_saved_spread(frozen):
    if 'combo_home_spread' in frozen:
        return ui_number(frozen['combo_home_spread'])
    context = (frozen.get('result') or {}).get('game_context') or {}
    return ui_number(context.get('home_spread')) if context.get('available') else None


def combo_spread_allowed(value):
    spread = ui_number(value)
    return spread is not None and abs(spread) < 10


def combo_leg_eligible(card, probability):
    tier = str(card.get('Line Type', '')).strip().lower()
    p = ui_number(probability)
    return bool(tier in ('standard', 'regular') and p is not None and .50 <= p <= .60
                and combo_stat_key(card))


def combo_edge_evidence(card, result):
    p = ui_number(result.get('estimated_hit_probability'))
    if not combo_leg_eligible(card, p) or not pick_is_selectable(card, result):
        return None
    return {'group': '+'.join(combo_stat_key(card)), 'probability': p,
            'model': result.get('forecast_model') or 'Analytical'}


def combo_event_id(leg):
    value = str(leg.get('event_id') or '').strip()
    return value if value.lower() not in ('none', 'null', 'nan', 'unknown') else ''


def combo_edge_pair_allowed(a, b):
    key_a = str(a['card'].get('Stat Key') or '').strip().lower()
    key_b = str(b['card'].get('Stat Key') or '').strip().lower()
    return (combo_event_id(a) != combo_event_id(b)
            and not (key_a and key_a == key_b)
            and combo_stat_key(a['card']) != combo_stat_key(b['card']))


def combo_pool(store, reference=None, tier_mode="mixed", quote_mode="verified"):
    current = combo_clock(reference)
    board = store.get('board', 'board') or {}
    health = (store.get('health', slate_day(current)) or {}).get('players') or {}
    index = forecast_index(saved_forecast_records(store,current))
    line_checks=dict(store.items('odds_refresh'))
    ranking_context={'version':combo_rules_version(),'basis':'Product of saved leg probabilities'}
    from injury_news import card_news_key, live_status_for, read_live_posts
    news_posts = read_live_posts(store)
    pool, excluded, seen = [], {}, set()
    def reject(reason): excluded[reason] = excluded.get(reason, 0) + 1
    for card in board.get('v4_rows') or []:
        if str(card.get('Platform', '')).lower() != 'prizepicks':
            reject('Not a PrizePicks line'); continue
        if tier_mode != 'mixed' and str(card.get('Line Type','')).strip().lower() not in (('standard','regular') if tier_mode=='standard' else (tier_mode,)):
            reject('Different or unverified tier excluded from '+tier_mode+'-only'); continue
        signature = market_signature(card)
        # Only a qualifying row may claim a market. A stale duplicate must not
        # hide a later fresh, verified row for the same player/stat/line.
        if signature in seen:
            reject('Duplicate eligible market'); continue
        if not today_pregame(card.get('Start (UTC)'), current):
            reject('Game not upcoming today (Pacific time)'); continue
        if live_status_for(news_posts, *card_news_key(card), current) == 'OUT':
            reject('Ruled out by news feed.'); continue
        frozen = saved_prediction(index, card)
        result = (frozen or {}).get('result') or {}
        start = utc_timestamp(card.get('Start (UTC)'))
        created = utc_timestamp((frozen or {}).get('created_at'))
        if not frozen or pd.isna(created) or created > current or created >= start:
            reject('No valid frozen pregame projection'); continue
        if (start-current).total_seconds() < 300:
            reject('Within five minutes of recorded start'); continue
        if quote_mode!='research' and not line_freshness(card,current,line_checks)[0]:
            reject('Line source missing or stale'); continue
        if not pick_is_selectable(card, result):
            reject('Direction unavailable or unverified'); continue
        if str(card.get('Line Type', '')).strip().lower() not in ('standard','regular'):
            reject('Excluded or unverified line tier'); continue
        h = health.get(player_health_key(card)) or {}
        checked = utc_timestamp(h.get('checked_at'))
        if (pd.isna(checked) or not 0 <= (current-checked).total_seconds() <= 3600
                or not h.get('injuries_available') or not h.get('player_id') or not h.get('team_id')):
            reject('Roster or injury check missing/stale'); continue
        statuses = {str(v).lower().strip() for v in h.get('statuses') or []}
        if h.get('blocked') or statuses & {'out','suspended','doubtful','questionable','day-to-day','day to day'}:
            reject('Player status needs review'); continue
        if str(h['player_id']) != str(result.get('player_id')):
            reject('Player identity changed'); continue
        try:
            score = float(result['standardized_gap'])
            projection = float(result['projection'])
            games = int(result.get('ranking_games') or 0)
            line = float(card['Line'])
            if not all(math.isfinite(v) for v in (score,projection,line)) or score < 0 or games < 5:
                raise ValueError('weak or insufficient history')
        except (KeyError,ValueError,TypeError,OverflowError):
            reject('Insufficient history or invalid projection'); continue
        edge=combo_edge_evidence(card,result)
        if edge is None:
            reject('Outside Proven Edges combo criteria'); continue
        event_id = combo_event_id(frozen)
        if not event_id:
            reject('Missing verified game ID'); continue
        spread = combo_saved_spread(frozen)
        if spread is None:
            reject('No verified saved game spread'); continue
        if not combo_spread_allowed(spread):
            reject('Game spread is 10 points or more'); continue
        raw_score=score
        score,rank_adjustment=edge['probability'],0.0
        seen.add(signature)
        pool.append({'forecast_id': frozen['id'], 'card': dict(card),
            'player_id': str(h['player_id']), 'team_id': str(h['team_id']),
            'event_id': event_id, 'direction': result['direction'],
            'home_spread': spread,
            'projection': projection, 'score': score, 'projected_gap_score':raw_score,
            'proven_edge':edge, 'model_probability':edge['probability'],
            'reliability_adjustment':rank_adjustment,'ranking_model':ranking_context, 'games': games,
            'stat_group': result.get('stat_group') or str(card.get('Stat Key')),
            'health_checked_at': h['checked_at'], 'forecast_created_at': frozen['created_at']})
    pool.sort(key=lambda x:(-min(x['score'],1.5),-x['games'],x['forecast_id']))
    # One exact line per player. Huge raw gaps cannot dominate all candidates.
    players, kept = set(), []
    for leg in pool:
        if leg['player_id'] in players: continue
        players.add(leg['player_id']); kept.append(leg)
    return kept, excluded


def combo_pair_pattern(leg_a, leg_b):
    """Classify opponent stat/direction pairs; unknown identities never earn a bonus."""
    event_a,event_b=leg_a.get('event_id'),leg_b.get('event_id')
    if event_a in (None,'') or event_b in (None,'') or str(event_a)!=str(event_b):return None,None
    team_a,team_b=leg_a.get('team_id'),leg_b.get('team_id')
    directions=(leg_a.get('direction'),leg_b.get('direction'))
    if (team_a in (None,'') or team_b in (None,'') or str(team_a)==str(team_b)
            or any(value not in ('MORE','LESS') for value in directions)):
        return 'fallback',None
    def stat(leg):
        value=str(leg.get('stat_group') or '').strip().upper()
        return '+'.join(sorted(part.strip() for part in value.split('+')))
    a,b=stat(leg_a),stat(leg_b)
    volume={'PTS','AST','FG3M','AST+PTS','PTS+REB','AST+REB','AST+PTS+REB','PRIZEPICKS FANTASY'}
    same=directions[0]==directions[1]
    if a in volume and b in volume:return 'volume',same
    if (a in ('PTS','FG3M') and b=='REB') or (b in ('PTS','FG3M') and a=='REB'):
        return 'scoring-rebound',same
    if (a=='TOV' and b in ('STL','BLK+STL')) or (b=='TOV' and a in ('STL','BLK+STL')):
        return 'turnover-steal',same
    return 'fallback',None


def combo_pair_correlation(leg_a, leg_b, policy):
    """User-specified heuristic rank adjustment, not a measured correlation coefficient."""
    pattern,same=combo_pair_pattern(leg_a,leg_b)
    if pattern is None:return 0.
    diverse=policy=='diverse-v1'
    if pattern=='volume':return (-.04 if same else -.22) if diverse else (.03 if same else -.14)
    if pattern=='scoring-rebound':return (-.12 if same else -.04) if diverse else (-.06 if same else .02)
    if pattern=='turnover-steal':return (-.03 if same else -.18) if diverse else (.04 if same else -.12)
    return -.16 if diverse else -.08


def combo_same_game_note(combo):
    if combo.get('rules_version') not in ('distinct-teams-exposure-v5','proven-edges-v1',combo_rules_version()):
        return 'Historical combo: same-game adjustments follow its original saved rules.'
    contexts=set()
    legs=combo.get('legs') or []
    for i,a in enumerate(legs):
        for b in legs[i+1:]:
            pattern,same=combo_pair_pattern(a,b)
            if pattern is None:continue
            if pattern=='fallback':contexts.add('unclassified')
            elif (not same if pattern=='scoring-rebound' else same):contexts.add('positively aligned')
            else:contexts.add('opposing')
    return 'Same-game pair context (heuristic): '+', '.join(sorted(contexts))+'.' if contexts else ''


def combo_rank(legs, policy):
    """Joint hit estimate under the independence assumption."""
    return math.prod(float(leg['model_probability']) for leg in legs)


def combo_player_exposure(store, tier_mode, quote_mode, size, reference=None):
    """Count peers in other visible sizes and user-marked entries, once per combo."""
    day=slate_day(combo_clock(reference))
    suffix=(':'+tier_mode if tier_mode!='mixed' else '')+(':research' if quote_mode=='research' else '')
    saved=store.get('combo_suggestions',day+suffix) or {}
    keys={key for count,ids in (saved.get('sizes') or {}).items() if str(count)!=str(size) for key in ids}
    keys.update(v.get('combo_id') for _,v in store.items('combo_played') if v.get('active'))
    keys.update(v.get('combo_id') for _,v in store.items('combo_actual'))
    counts={}
    for key in keys:
        combo=store.get('combo',key) or {}
        if combo.get('day')!=day:continue
        for player in {str(leg['player_id']) for leg in combo.get('legs',[]) if leg.get('player_id') is not None}:
            counts[player]=counts.get(player,0)+1
    return counts


def combo_candidates(pool, size, policy, exposure=None, *, tier_mode="mixed"):
    import heapq
    if tier_mode not in ('standard', 'mixed', 'goblin', 'demon'):
        raise ValueError('Unknown combo tier mode')
    if tier_mode in ('goblin', 'demon'):
        return []
    pool = [leg for leg in pool
            if combo_event_id(leg) and leg.get('team_id')
            and combo_leg_eligible(leg['card'], leg.get('model_probability'))
            and combo_spread_allowed(leg.get('home_spread'))]
    # Re-run a bounded beam for each option so new players are not discarded
    # before alternatives can account for the players already selected.
    exposure=dict(exposure or {})
    selected=[]
    ranks={}
    def rank(indexes):
        if indexes not in ranks:ranks[indexes]=(-combo_rank([pool[j] for j in indexes],policy),indexes)
        return ranks[indexes]
    for option in range(3):
        counts=dict(exposure)
        for old in selected:
            for j in old:
                player=str(pool[j]['player_id'])
                counts[player]=counts.get(player,0)+1
        team_counts={}
        for leg in pool:
            team=str(leg['team_id'])
            team_counts[team]=team_counts.get(team,0)+counts.get(str(leg['player_id']),0)
        def reuse(indexes):
            return (sum(counts.get(str(pool[j]['player_id']),0) for j in indexes),
                    sum(team_counts.get(str(pool[j]['team_id']),0) for j in indexes))
        beam=[()]
        for _ in range(size):
            next_beam=[]
            for chosen in beam:
                for i in range(chosen[-1]+1 if chosen else 0,len(pool)):
                    indexes=chosen+(i,)
                    legs=[pool[j] for j in indexes]
                    if len({str(x['team_id']) for x in legs})!=len(legs):continue
                    if any(not combo_edge_pair_allowed(a,b) for j,a in enumerate(legs) for b in legs[j+1:]):continue
                    next_beam.append(indexes)
            if not next_beam:
                beam=[];break
            leaders=heapq.nsmallest(128,next_beam,key=rank)
            if counts:
                best=-rank(leaders[0])[0]
                comparable=[indexes for indexes in next_beam if math.isclose(-rank(indexes)[0],best)]
                leaders+=heapq.nsmallest(128,comparable,key=lambda indexes:(reuse(indexes),rank(indexes)))
            by_game={}
            for indexes in next_beam:
                game=pool[indexes[-1]]['event_id']
                prior=by_game.get(game)
                if prior is None or rank(indexes)<rank(prior):by_game[game]=indexes
            beam=list(dict.fromkeys(leaders+list(by_game.values())))
        eligible=[indexes for indexes in beam if len({pool[j]['team_id'] for j in indexes})>=2
            and indexes not in selected and not any(
                len(set(indexes)&set(old))>max(1,size-2) for old in selected)]
        if not eligible:break
        best=max(-rank(indexes)[0] for indexes in eligible)
        comparable=[indexes for indexes in eligible if math.isclose(-rank(indexes)[0],best)]
        chosen=min(comparable,key=lambda indexes:(reuse(indexes),rank(indexes)))
        selected.append(chosen)
    return [[pool[j] for j in indexes] for indexes in selected]


def combo_rules_version():
    return 'proven-edges-v3'


def combo_selection_revision():
    return 'cross-game-unique-stat-50-to-60-spread-under-10'


def combo_selection_valid(legs):
    return (all(combo_event_id(leg) and leg.get('team_id')
                and combo_leg_eligible(leg['card'], leg.get('model_probability'))
                and combo_spread_allowed(leg.get('home_spread')) for leg in legs)
            and len({str(leg['team_id']) for leg in legs}) == len(legs)
            and all(combo_edge_pair_allowed(a, b) for i, a in enumerate(legs) for b in legs[i+1:]))


def combo_snapshot(legs, policy, reference=None):
    stamp = combo_clock(reference)
    if not 2 <= len(legs) <= 6 or len({x['player_id'] for x in legs}) != len(legs):
        raise ValueError('A combo needs 2–6 different players.')
    if len({str(x['team_id']) for x in legs}) != len(legs):
        raise ValueError('Each player must be from a different team.')
    for leg in legs:
        start = utc_timestamp(leg['card'].get('Start (UTC)'))
        if pd.isna(start) or stamp >= start or not utc_timestamp(leg['forecast_created_at']) <= stamp < start:
            raise ValueError('Combo snapshots must be saved before every leg starts.')
    if not combo_selection_valid(legs):
        raise ValueError('Combos require different games and stats, Standard lines, saved probabilities of 50–60%, and a saved spread under 10 points.')
    ranking_context=next((leg.get('ranking_model') for leg in legs if leg.get('ranking_model')),None)
    key_data=[slate_day(stamp),policy,combo_rules_version(),combo_selection_revision(),
        sorted([x['forecast_id'],identity(x['card']),x['direction']] for x in legs)]
    if ranking_context:key_data.append(ranking_context)
    key=hashlib.sha256(encode(key_data).encode()).hexdigest()
    return {'id': key, 'created_at': stamp.isoformat(), 'day': slate_day(stamp),
        'size': len(legs), 'policy':policy, 'platform':'prizepicks', 'kind':'paper',
        'legs':json_safe(legs), 'ranking_score':combo_rank(legs,policy),
        'rules_version':combo_rules_version(), 'selection_revision':combo_selection_revision(),
        'ranking_model':ranking_context or {'version':'eligibility-diversity-v1'}, 'payout_terms':None,
        'note':'Directional paper result. The joint estimate multiplies saved leg probabilities and assumes independence.'}


def combo_directional_grade(combo, grades, reference=None):
    outcomes = []
    for leg in combo['legs']:
        grade = grades.get(leg['forecast_id']) or {}
        outcome = grade.get('outcome','PENDING')
        # Never turn unresolved data into a loss or guess a platform reboot.
        if outcome not in ('WIN','LOSS','TIE','DNP'): outcome = 'PENDING'
        outcomes.append({'forecast_id':leg['forecast_id'],'outcome':outcome,
            'actual':grade.get('actual') if outcome in ('WIN','LOSS','TIE') else None})
    pending = sum(x['outcome']=='PENDING' for x in outcomes)
    voids = sum(x['outcome'] in ('DNP','TIE') for x in outcomes)
    losses = sum(x['outcome']=='LOSS' for x in outcomes)
    state = 'PENDING' if pending else 'VOID_REVIEW' if voids else 'ALL_HIT' if not losses else 'MISSED'
    return {'state':state,'wins':sum(x['outcome']=='WIN' for x in outcomes),
        'losses':losses,'pending':pending,'voids':voids,'legs':outcomes,
        'graded_at':combo_clock(reference).isoformat(),
        'note':'Model direction results; PrizePicks DNP, reboot and payout settlement can differ.'}


def combo_inputs_version(store, reference=None):
    current=combo_clock(reference)
    board=store.get('board','board') or {}
    health=store.get('health',slate_day(current)) or {}
    prep=store.get('preparation','last') or {}
    return [combo_rules_version(),store.get('combo_ranking','mode','original'),(store.get('pick_reliability_evaluation','latest') or {}).get('input_digest'),board.get('v4_scan_at'),health.get('checked_at'),prep.get('updated_at') or prep.get('run_at'),
            prep.get('ready'),int(current.timestamp()//300),board.get('_side_metadata_revision'),combo_selection_revision()]


def refresh_combo_health(wf, board=None, reference=None):
    """Refresh only due ESPN eligibility checks; never request line providers."""
    current=combo_clock(reference)
    board=board if board is not None else (wf.store.get('board','board') or {})
    health=wf.store.get('health',slate_day(current)) or {}
    players=health.get('players') or {};due={}
    for card in board.get('v4_rows') or []:
        if str(card.get('Platform','')).lower()!='prizepicks' or not today_pregame(card.get('Start (UTC)'),current):continue
        key=player_health_key(card);checked=utc_timestamp((players.get(key) or {}).get('checked_at'))
        if pd.isna(checked) or not 0<=(current-checked).total_seconds()<900:
            due.setdefault(key,card)
    if due:
        return refresh_board_health(wf,{'v4_rows':list(due.values())})
    return health


def combo_research_suggestions(store, tier_mode, size, reference=None):
    """Build only the requested paper view; never spend odds credits or alter live suggestions."""
    if tier_mode not in ('standard','goblin','demon','mixed') or size not in range(2,7):
        raise ValueError('Choose a supported combo tier and 2–6 players.')
    current=combo_clock(reference)
    pool,excluded=combo_pool(store,current,tier_mode=tier_mode,quote_mode='research')
    key=slate_day(current)+(':'+tier_mode if tier_mode!='mixed' else '')+':research'
    prior=store.get('combo_suggestions',key) or {}
    sizes=dict(prior.get('sizes') or {}) if prior.get('input_version')==combo_inputs_version(store,current) else {}
    policy=(store.get('combo_model',str(size)) or {}).get('policy','balanced-v1')
    if policy not in COMBO_POLICIES:policy='balanced-v1'
    keys=[]
    for legs in combo_candidates(pool,size,policy,combo_player_exposure(store,tier_mode,'research',size,current),tier_mode=tier_mode):
        combo=combo_snapshot(legs,policy,current)
        combo['quote_mode']='research'
        store.put('combo',combo['id'],combo,immutable=True)
        keys.append(combo['id'])
    sizes[str(size)]=keys
    snapshot={'created_at':current.isoformat(),'day':slate_day(current),'eligible_players':len(pool),
              'excluded':excluded,'sizes':sizes,'tier_mode':tier_mode,'quote_mode':'research',
              'input_version':combo_inputs_version(store,current)}
    store.put('combo_suggestions',key,snapshot)
    return snapshot


def combo_live_check(store, combo, reference=None):
    from injury_news import card_news_key, live_status_for, read_live_posts

    if (combo.get('rules_version') != combo_rules_version()
            or combo.get('selection_revision') != combo_selection_revision()
            or not combo_selection_valid(combo['legs'])):
        return False, 'Rebuild needed under the current Proven Edges combo rules.'
    allowed,note=combo_board_ready(store,reference)
    if not allowed:return False,note
    current = combo_clock(reference)
    news_posts = read_live_posts(store)
    if any(live_status_for(news_posts, *card_news_key(leg['card']), current) == 'OUT'
           for leg in combo['legs']):
        return False, 'A player was ruled out by Bluesky injury news.'
    board = store.get('board','board') or {}
    if len({str(leg['team_id']) for leg in combo['legs']}) != len(combo['legs']):
        return False,'Rebuild needed: each player must be from a different team.'
    cards = {identity(c):c for c in board.get('v4_rows') or []}
    health = (store.get('health',slate_day(current)) or {}).get('players') or {}
    line_checks=dict(store.items('odds_refresh'))
    for leg in combo['legs']:
        old = leg['card']
        start = utc_timestamp(old.get('Start (UTC)'))
        if pd.isna(start) or (start-current).total_seconds() < 300:
            return False, 'Locked: a recorded game has started or is within five minutes.'
        card = cards.get(identity(old))
        if card is None or card.get('Start (UTC)') != old.get('Start (UTC)'):
            return False, 'Review needed: line, tier, schedule or board presence changed.'
        if not line_freshness(card,current,line_checks)[0]:return False,'Review needed: line source is missing or stale.'
        if not pick_is_selectable(card, {'direction':leg['direction']}):
            return False, 'Review needed: the selected direction is no longer verified.'
        h = health.get(player_health_key(card)) or {}
        checked = utc_timestamp(h.get('checked_at'))
        if (pd.isna(checked) or not 0 <= (current-checked).total_seconds()<=3600
                or not h.get('injuries_available') or h.get('blocked')
                or str(h.get('player_id')) != leg['player_id']
                or str(h.get('team_id')) != leg['team_id']
                or any(str(s).lower() in ('out','suspended','doubtful','questionable','day-to-day','day to day') for s in h.get('statuses') or [])):
            return False, 'Review needed: player availability check changed or expired.'
    return True, 'Saved board and recent roster/injury checks match. Confirm the live entry in PrizePicks.'


def combo_learning(store, reference=None):
    """Paired daily paper cohorts; never add repeated legs to singles training."""
    from collections import defaultdict
    settled = dict(store.items('combo_grade'))
    combos = dict(store.items('combo'))
    cohorts = store.items('combo_cohort')
    models, reports = dict(store.items('combo_model')), []
    for size in range(2,7):
        days = {}
        for _, cohort in cohorts:
            if cohort.get('size') != size: continue
            values = {}
            for policy in COMBO_POLICIES:
                keys = cohort.get('policies',{}).get(policy,[])
                usable = [settled.get(k,{}) for k in keys]
                if len(keys)!=3 or any(g.get('state') not in ('ALL_HIT','MISSED') for g in usable): break
                values[policy]=sum(g['state']=='ALL_HIT' for g in usable)/3
            if len(values)==2: days[cohort['day']]=(values,cohort)
        ordered = sorted(days)
        active = models.get(str(size)) or {'policy':'balanced-v1','version':'initial-v1'}
        report = {'size':size,'active_policy':active['policy'],'paired_days':len(ordered),
                  'required_days':14,'status':'Collecting paired settled days','reviewed_at':combo_clock(reference).isoformat()}
        previous = [v for _,v in store.items('combo_review') if v.get('size')==size and v.get('holdout_end')]
        fresh = [d for d in ordered if not previous or d>max(v['holdout_end'] for v in previous)]
        if len(ordered)>=14 and (not previous or len(fresh)>=4):
            split = fresh[0] if previous else ordered[-4]
            train,test = [d for d in ordered if d<split],[d for d in ordered if d>=split]
            legs = {leg['forecast_id']:leg for d in ordered for keys in days[d][1]['policies'].values()
                    for key in keys for leg in combos[key]['legs']}
            report.update(unique_legs=len(legs), unique_games=len({v['event_id'] for v in legs.values()}))
            if len(train)>=10 and len(test)>=4 and len(legs)>=120 and report['unique_games']>=40:
                mean=lambda dates,p:sum(days[d][0][p] for d in dates)/len(dates)
                candidate=max(COMBO_POLICIES,key=lambda p:(mean(train,p),p==active['policy']))
                old,new=mean(test,active['policy']),mean(test,candidate)
                promoted=candidate!=active['policy'] and new>=old+.02
                report.update(status='Activated for future combos' if promoted else 'Reviewed; current policy retained',
                    candidate=candidate,train_days=len(train),holdout_days=len(test),
                    holdout_start=split,holdout_end=ordered[-1],candidate_accuracy=new,
                    incumbent_accuracy=old,promoted=promoted,
                    method='Equal-weight daily all-hit rate; paired paper cohorts, not independent legs or payout optimization.')
                review_key=str(size)+':'+ordered[-1]
                if not store.get('combo_review',review_key):
                    store.put('combo_review',review_key,report,immutable=True)
                    if promoted:
                        store.put('combo_model',str(size),{'policy':candidate,'version':review_key,'activated_at':report['reviewed_at']})
        reports.append(report)
    return reports


def board_download_progress(store, **values):
    day=slate_day()
    record=store.get('board_download',day) or {}
    record.update(values,updated_at=now(),day=day)
    store.put('board_download',day,record)


def render_live_board_status(store, st, detailed=True):
    # Fragment refreshes must see other workers, not the browser's read cache.
    cache=getattr(store,'_read_cache',None)
    if isinstance(cache,dict):
        for namespace,key in (('board_run',slate_day()),('board_download',slate_day()),('preparation','last')):
            cache.pop(('get',namespace,key),None)
            cache.pop(('items',namespace,None),None)
    if detailed:
        render_board_run_status(store,st)
    else:
        render_board_status_pill(store,st)
    run=store.get('board_run',slate_day()) or {}
    token=(run.get('stage'),run.get('finished_at'))
    prior=st.session_state.get('_board_live_stage')
    st.session_state['_board_live_stage']=token
    if prior is not None and token!=prior and token[0]=='finished' and isinstance(cache,dict):
        for key in list(cache):
            if key[1] in {'board','coverage','health','combo_suggestions','automation'} or (
                    key[1]=='forecast' and key[0] in ('compact_forecast','coverage_forecast','research_forecast')):
                cache.pop(key,None)


NO_NBA_GAMES = 'No NBA games scheduled today.'

def empty_nba_slate(store, day):
    schedule = store.get('nba_schedule_status', day) or {}
    if schedule.get('day') == day and schedule.get('verified') is True:
        return schedule.get('games_total') == 0
    run = store.get('board_run', day) or {}
    download = store.get('board_download', day) or {}
    return (run.get('stage') == 'finished' and run.get('import_complete') is True
            and download.get('day') == day and download.get('games_total') == 0
            and download.get('state') in ('received', 'saved snapshot', 'complete'))

def render_board_status_pill(store, st):
    """Read-only summary; worker completion never certifies pick eligibility."""
    from html import escape
    run=store.get('board_run',slate_day()) or {}
    stage=run.get('stage')
    coverage=store.get('coverage',slate_day()) or {}
    if stage=='importing':
        progress=store.get('board_download',slate_day()) or {}
        total=progress.get('games_total')
        label='Importing board'+(f" · {progress.get('games_done',0)}/{total} games" if total else '')
    elif stage=='preparing':
        progress=store.get('preparation','last') or {}
        began,started=utc_timestamp(progress.get('run_at')),utc_timestamp(run.get('started_at'))
        current=pd.notna(began) and pd.notna(started) and began>=started
        label='Preparing picks'+(f" · {progress.get('ready',0)}/{progress['total']}" if current and progress.get('total') else '')
    elif stage=='finished':
        label='Saved board'
        if coverage.get('board_scan_at')==run.get('board_scan_at') and coverage.get('ready') is not None:
            label+=f" · {coverage['ready']} projections"
        if not run.get('import_complete'):label+=' · Partial feed'
        stamp=utc_timestamp(run.get('finished_at'))
        if pd.notna(stamp):label+=' · '+stamp.tz_convert(SLATE_TIMEZONE).strftime('%I:%M %p PT')
    elif stage=='failed':label='Worker interrupted · See Settings'
    else:label='Waiting for saved board'
    st.markdown('<div class="sl-status" role="status">● '+escape(label)+'</div>',unsafe_allow_html=True)


def board_run_stage(store, stage, import_complete=None):
    """Persist stage clocks independently of the worker's final summary."""
    day=slate_day()
    record=store.get('board_run',day) or {}
    stamp=now()
    if stage=='importing':
        record={'day':day,'started_at':stamp,'stage':stage,'import_complete':False}
        store.put('board_download',day,{'day':day,'updated_at':stamp,'state':'discovering','games_total':None,'games_done':0,'games_with_lines':0,'lines':0})
    else:
        record['stage']=stage
        if stage=='preparing':record['import_finished_at']=stamp
        if stage=='finished':record['finished_at']=stamp
    if import_complete is not None:record['import_complete']=bool(import_complete)
    board=store.get('board','board') or {}
    record['board_scan_at']=board.get('v4_scan_at')
    store.put('board_run',day,record)
    if record.get('started_at'):
        store.put('board_run_history',day+':'+record['started_at'],record)
    return record


def combo_board_ready(store, reference=None):
    """Release frozen rows independently; individual pick checks remain mandatory."""
    current=combo_clock(reference)
    run=store.get('board_run',slate_day(current)) or {}
    if run.get('stage') not in ('importing','preparing','finished','failed'):
        return False,'Waiting for a recorded board worker pass.'
    board=store.get('board','board') or {}
    from types import SimpleNamespace
    # Recompute against the current board, never an older completion snapshot.
    # This only reads saved projections; it makes no provider requests.
    coverage=(store.get('coverage',slate_day(current)) or {}) if getattr(store,'ui_read_projection',False) else {}
    verified=utc_timestamp(coverage.get('checked_at'))
    finished=utc_timestamp(run.get('finished_at'))
    if (coverage.get('board_scan_at')!=board.get('v4_scan_at') or pd.isna(verified)
            or (run.get('stage')=='finished' and (pd.isna(finished) or verified<finished))):
        coverage=board_coverage(SimpleNamespace(store=store),board,reference=current)
    if not coverage.get('imported') or not coverage.get('ready'):
        return False,'Waiting for a usable frozen pregame projection.'
    unfinished=coverage.get('upcoming_pending',0)+coverage.get('missed_start',0)
    if unfinished or not run.get('import_complete') or run.get('stage')!='finished':
        return True,('Showing ready projections; unfinished games and lines are excluded '
                     'while background preparation continues. Board coverage: '
                     +str(coverage['ready'])+'/'+str(coverage['imported'])+' ready.')
    return True,'Ready projections available; unavailable projections excluded.'


def recent_board_passes(store, record):
    query=getattr(store,'query',None)
    if callable(query):
        values=query('SELECT payload FROM sports_records WHERE namespace=? AND key LIKE ? AND key<>? ORDER BY key DESC LIMIT 5',
            ('board_run_history',str(record.get('day'))+':%',str(record.get('day'))+':'+str(record.get('started_at'))),True)
        return [json.loads(value[0]) for value in values]
    return sorted([value for _,value in store.items('board_run_history')
                   if value.get('day')==record.get('day') and value.get('started_at')!=record.get('started_at')],
                  key=lambda value:value.get('started_at',''),reverse=True)[:5]


def render_board_run_status(store, st):
    record=store.get('board_run',slate_day()) or {}
    if not record:
        st.caption('Board timing: awaiting the next updated worker run.')
        return
    def elapsed(start,end):
        first,last=utc_timestamp(start),utc_timestamp(end)
        if pd.isna(first) or pd.isna(last):return '—'
        seconds=max(0,int((last-first).total_seconds()))
        return str(seconds//60)+'m '+str(seconds%60)+'s'
    end=record.get('finished_at') or now()
    stage=record.get('stage','unknown')
    st.caption('Board: '+stage+' · Total '+elapsed(record.get('started_at'),end)+
        ' · Import '+elapsed(record.get('started_at'),record.get('import_finished_at') or end)+
        ' · Projections '+(elapsed(record.get('import_finished_at'),end) if record.get('import_finished_at') else 'waiting'))
    download=store.get('board_download',slate_day()) or {}
    total=download.get('games_total')
    done=download.get('games_done',0)
    if total:
        st.progress(min(1.,done/total),text=f"Games downloaded: {done}/{total} ({min(100,int(100*done/total))}%)")
        st.caption(f"{download.get('games_with_lines',0)} games returned lines · {download.get('lines',0)} decoded lines · {download.get('state','unknown')}")
    else:
        st.caption('Games downloaded: discovering schedule; total not verified yet.' if stage=='importing' else 'Game download total unavailable for this pass.')
    if download.get('current_game'):st.caption('Current game: '+str(download['current_game']))
    for missing in download.get('missing_markets') or []:
        st.caption('Unresolved provider markets: '+missing)
    if download.get('skipped_markets'):
        st.caption('Unavailable provider markets skipped; details are in Board timing and completion.')
    if download.get('pages') is not None:
        st.caption(f"PrizePicks feed: {download['pages']} saved pages · {download.get('feed_rows',0)} rows · "+('pagination complete' if download.get('pagination_complete') else 'pagination incomplete'))
    preparation=store.get('preparation','last') or {}
    began,run_start=utc_timestamp(preparation.get('run_at')),utc_timestamp(record.get('started_at'))
    if pd.notna(began) and pd.notna(run_start) and began>=run_start and preparation.get('total'):
        count=preparation['total'];ready=preparation.get('ready',0)
        st.progress(min(1.,ready/count),text=f"Projections ready: {ready}/{count} ({min(100,int(100*ready/count))}%)")
        st.caption(f"{preparation.get('unavailable',0)} unavailable · {preparation.get('pending',max(0,count-ready))} pending · {preparation.get('state','running')}")
        st.caption('Last calculation update: '+str(preparation.get('updated_at') or preparation.get('finished_at') or preparation.get('run_at'))+' UTC')
        if preparation.get('current'):st.caption('Calculating: '+str(preparation['current']))
    else:st.caption('Projections: waiting for this pass to finish importing and checking inputs.')
    with st.expander('Board timing and completion'):
        for skipped in download.get('skipped_markets') or []:
            st.caption('Skipped — not supplied by the provider at capture: '+skipped)
        for label,key in (('Started','started_at'),('Import finished','import_finished_at'),('Board prepared','finished_at')):
            value=utc_timestamp(record.get(key))
            st.write(label+': '+('pending' if pd.isna(value) else value.tz_convert(SLATE_TIMEZONE).strftime('%b %d, %I:%M:%S %p Pacific')))
        # This runs every five seconds, before the page body is rendered.
        # Never load and revalidate every forecast here. The actual pick views
        # still run combo_board_ready before showing selectable plays.
        if stage == 'finished':
            st.caption('Worker finished. Pick eligibility is checked in the selected view.')
        else:
            st.info('Board worker is ' + str(stage) + '.')
        if st.button('Load earlier worker passes',key='load_board_run_history'):
            history=recent_board_passes(store,record)
            for prior in sorted(history,key=lambda v:v.get('started_at',''),reverse=True)[:5]:
                st.caption('Earlier pass · '+str(prior.get('started_at'))+' UTC · '+str(prior.get('stage'))+
                    ' · Import '+elapsed(prior.get('started_at'),prior.get('import_finished_at'))+
                    ' · Total '+elapsed(prior.get('started_at'),prior.get('finished_at')))
        st.caption('Times measure this worker pass, including saved-cache reuse. A finished worker can still have incomplete coverage. If the worker stops unexpectedly, its last stage remains visible; no finish time is invented.')


def update_combos(store, generate=False, reference=None, quote_mode="verified"):
    current=combo_clock(reference)
    generated=0
    held_reason=None
    if generate and getattr(store, 'ui_read_projection', False):
        return {'generated': 0, 'held_reason': 'Waiting for the background combo worker.'}
    if generate:
        allowed,held_reason=combo_board_ready(store,current)
        generate=allowed
    if generate:
        for tier_mode in ('mixed','standard'):
            pool, excluded=combo_pool(store,current,tier_mode=tier_mode,quote_mode=quote_mode)
            suggestions={'created_at':current.isoformat(),'day':slate_day(current),
                         'eligible_players':len(pool),'excluded':excluded,'sizes':{},'tier_mode':tier_mode,'quote_mode':quote_mode,
                         'input_version':combo_inputs_version(store,current)}
            for size in range(2,7):
                models=store.get('combo_model',str(size)) or {'policy':'balanced-v1'}
                policies={}
                for policy in COMBO_POLICIES:
                    snapshots=[combo_snapshot(legs,policy,current) for legs in combo_candidates(pool,size,policy,combo_player_exposure(store,tier_mode,quote_mode,size,current),tier_mode=tier_mode)]
                    for snapshot in snapshots:
                        store.put('combo',snapshot['id'],snapshot,immutable=True)
                        generated+=1
                    policies[policy]=[s['id'] for s in snapshots]
                suggestions['sizes'][str(size)]=policies[models['policy']]
                # Subsequent sizes must see this pass's selections, not only the prior pass.
                store.put('combo_suggestions',slate_day(current)+(':'+tier_mode if tier_mode!='mixed' else '')+(':research' if quote_mode=='research' else ''),suggestions)
                # First complete paired daily cohort is frozen, never cherry-picked later.
                if quote_mode=='verified' and tier_mode=='mixed' and all(len(v)==3 for v in policies.values()):
                    store.put('combo_cohort',slate_day(current)+':'+str(size),
                        {'day':slate_day(current),'size':size,'created_at':current.isoformat(),'policies':policies},immutable=True)
            store.put('combo_suggestions',slate_day(current)+(':'+tier_mode if tier_mode!='mixed' else '')+(':research' if quote_mode=='research' else ''),suggestions)
    grades=dict(store.items('grade'))
    prior=dict(store.items('combo_grade'))
    for key,combo in store.items('combo'):
        grade=combo_directional_grade(combo,grades,current)
        if {k:v for k,v in grade.items() if k!='graded_at'} != {k:v for k,v in prior.get(key,{}).items() if k!='graded_at'}:
            store.put('combo_grade',key,grade)
    reviews=combo_learning(store,current)
    return {'generated':generated,'reviewed_at':current.isoformat(),'learning':reviews,'held_reason':held_reason if not generate else None}


def combo_results_rows(store):
    combos,grades=dict(store.items('combo')),dict(store.items('combo_grade'))
    cohorts=store.items('combo_cohort')
    rows=[]
    for _,cohort in cohorts:
        for policy,keys in cohort['policies'].items():
            for key in keys:
                c=combos.get(key); g=grades.get(key,{})
                if c: rows.append({'Day':c['day'],'Size':c['size'],'Policy':policy,
                    'Result':g.get('state','PENDING'),'Wins':g.get('wins',0),
                    'Legs':len(c['legs']),'Combo ID':key})
    return rows


def combo_legs_html(legs, forecasts=None):
    from html import escape
    text=lambda value:escape(str(value))
    rows=[]
    for leg in legs:
        card=leg['card'];side=leg['direction']
        edge=leg.get('proven_edge') or {}
        edge_tag = ''
        if edge and edge.get('probability') is not None:
            edge_tag = f'<span class="sl-badge">MC V1 · {edge["probability"]:.1%}</span>'
        elif edge and edge.get('calibrated_probability') is not None:
            edge_tag = ('<span class="sl-badge">Proven Edges · '+text(edge.get('reason'))
                        +' · '+format(edge['calibrated_probability'],'.1%')+'</span>')
        evidence=((forecasts or {}).get(leg.get('forecast_id')) or {}).get('result') or leg.get('result') or {}
        direction_class='more' if side=='MORE' else 'less'
        rows.append('<div class="combo-leg"><div class="combo-player"><strong>'+text(ui_name(card['Player']))+' '+ui_tier_marker(card)+
            '</strong>'+edge_tag+ui_card_badges(evidence,side)+'<span>'+text(ui_stat(card))+' · '+text(card.get('Line Type') or 'Unverified')+
            ' · '+text(leg['games'])+' history games</span></div><div class="combo-choice '+direction_class+'">'+
            ('↑ ' if side=='MORE' else '↓ ')+text(side)+'<strong>'+text(card['Line'])+
            '</strong></div><div class="combo-projection"><span>Projection</span><strong>'+format(leg['projection'],'.2f')+
            '</strong></div></div>')
    return '<div class="combo-legs">'+''.join(rows)+'</div>'


def mark_combo_played(store, combo_id, active=True, reference=None):
    """Self-reported played marker; never submits an entry or assumes payouts."""
    combo=store.get('combo',combo_id)
    if not combo:raise ValueError('Saved combo not found.')
    if type(active) is not bool:raise ValueError('Played status must be true or false.')
    prior=store.get('combo_played',combo_id) or {}
    stamp=combo_clock(reference).isoformat()
    record=dict(prior,combo_id=combo_id,active=active,
        marked_at=prior.get('marked_at') or stamp,updated_at=stamp,
        source='user_reported',payout_status='not_recorded')
    store.put('combo_played',combo_id,record)
    return record


def combo_played_button(store, combo, st, context):
    marked=bool((store.get('combo_played',combo['id']) or {}).get('active'))
    if marked:
        st.caption('✓ Played')
    elif st.button('I played this',key='quick_played_'+context+'_'+combo['id']):
        mark_combo_played(store,combo['id'],True)
        st.rerun()


def render_combo_research_history(wf, st):
    st.caption('Learning uses the first complete daily paper cohort for both policies. Later rebuilds cannot replace that cohort. Repeated legs do not add samples to single-pick learning.')
    rows=combo_results_rows(wf.store)
    if rows:
        df=pd.DataFrame(rows)
        settled=df[df['Result'].isin(['ALL_HIT','MISSED'])]
        summary=[]
        for (size,policy),group in df.groupby(['Size','Policy']):
            final=group[group['Result'].isin(['ALL_HIT','MISSED'])]
            summary.append({'Players':int(size),'Policy':policy,'All hit':int((final['Result']=='ALL_HIT').sum()),
                'Missed':int((final['Result']=='MISSED').sum()),'Pending / void review':len(group)-len(final),
                'All-hit rate':None if final.empty else float((final['Result']=='ALL_HIT').mean()),'Days':group['Day'].nunique()})
        st.dataframe(pd.DataFrame(summary),hide_index=True,use_container_width=True)
        if not settled.empty:
            chart=settled.assign(hit=settled['Result'].eq('ALL_HIT').astype(float)).groupby(['Size','Policy'],as_index=False)['hit'].mean()
            st.bar_chart(chart,x='Size',y='hit',color='Policy',height=220)
        with st.expander('Patterns: direction, stat, tier and shared-game exposure'):
            st.dataframe(pd.DataFrame(combo_pattern_rows(wf.store,rows)),hide_index=True,use_container_width=True)
        with st.expander('Frozen paper entry history and individual legs'):
            history=df.sort_values('Day',ascending=False).head(100)
            st.dataframe(history,hide_index=True,use_container_width=True)
            labels={row['Combo ID']:f"{row['Day']} · {row['Size']} players · {row['Policy']} · {row['Result']} · {row['Combo ID'][:7]}" for row in history.to_dict('records')}
            selected=st.selectbox('Inspect a frozen combo',list(labels),format_func=lambda key:labels[key],key='combo_history_detail')
            combo=wf.store.get('combo',selected)
            grade=wf.store.get('combo_grade',selected) or {}
            leg_grades={item['forecast_id']:item for item in grade.get('legs',[])}
            st.dataframe(pd.DataFrame([{'Player':ui_name(leg['card']['Player']),
                'Stat':ui_stat(leg['card']),'Line':leg['card']['Line'],'Pick':leg['direction'],
                'Projection':leg['projection'],'Actual':leg_grades.get(leg['forecast_id'],{}).get('actual'),
                'Result':leg_grades.get(leg['forecast_id'],{}).get('outcome','PENDING')}
                for leg in combo['legs']]),hide_index=True,use_container_width=True)
            st.caption('Frozen '+combo['created_at']+' UTC · Research outcomes do not establish platform payout or reboot settlement.')
    else:st.info('No complete daily learning cohorts yet. Historical singles are not backfilled into successful combos.')
    with st.expander('All saved suggestions — graded legs'):
        reader=getattr(wf.store,'combo_audit_items',None)
        if callable(reader):
            recent=reader(recent_limit=50)
            all_combos={k:c for k,c,g in recent};all_grades={k:g for k,c,g in recent}
        else:
            all_combos=dict(wf.store.items('combo'));all_grades=dict(wf.store.items('combo_grade'))
        ordered=sorted(all_combos,key=lambda key:all_combos[key]['created_at'],reverse=True)[:50]
        if ordered:
            chosen=st.selectbox('Saved paper combo',ordered,format_func=lambda key:
                f"{all_combos[key]['day']} · {all_combos[key]['size']} players · {all_grades.get(key,{}).get('state','PENDING')} · {key[:7]}",key='combo_all_history')
            combo=all_combos[chosen];grade=all_grades.get(chosen,{})
            results={leg['forecast_id']:leg for leg in grade.get('legs',[])}
            st.dataframe(pd.DataFrame([{'Player':ui_name(leg['card']['Player']),
                'Stat':ui_stat(leg['card']),'Line':leg['card']['Line'],'Pick':leg['direction'],
                'Projection':leg['projection'],'Actual':results.get(leg['forecast_id'],{}).get('actual'),
                'Result':results.get(leg['forecast_id'],{}).get('outcome','PENDING')}
                for leg in combo['legs']]),hide_index=True,use_container_width=True)
            combo_played_button(wf.store,combo,st,'history')
            st.caption('Frozen '+combo['created_at']+' UTC · '+grade.get('state','PENDING')+' · Paper direction results; no payout assumed.')
        else:st.caption('No saved suggestions yet.')
    st.markdown('**Learning status**')
    # Display-only: browsing does not promote a model or grade games.
    reviews=wf.store.items('combo_review')
    for size in range(2,7):
        model=wf.store.get('combo_model',str(size)) or {'policy':'balanced-v1'}
        latest=sorted([v for _,v in reviews if v.get('size')==size],key=lambda v:v.get('reviewed_at',''))
        if latest:
            r=latest[-1]
            st.caption(f"{size} players · {model['policy']} · {r['status']} · test {r['candidate_accuracy']:.1%} versus prior {r['incumbent_accuracy']:.1%} across {r['holdout_days']} later days")
        else:
            days={}
            for row in rows:
                if row['Size']==size:
                    days.setdefault(row['Day'],{}).setdefault(row['Policy'],[]).append(row['Result'])
            paired=sum(all(len(values.get(p,[]))==3 and all(v in ('ALL_HIT','MISSED') for v in values[p])
                for p in COMBO_POLICIES) for values in days.values())
            st.caption(f'{size} players · {model["policy"]} · {paired}/14 paired settled days · No completed policy comparison yet.')
    st.caption('Activation requires ≥14 paired settled days (10 earlier +4 later), ≥120 distinct legs and ≥40 games; challenger must improve later-day all-hit rate by ≥2 percentage points. Overlapping combos are not independent. This learns selection diversity, not profitability or calibrated probabilities.')


def render_combos(wf, st):
    st.subheader('Combos')
    st.caption('MC V1 picks for Fantasy Score, Assists, 3-Pointers, and PRA. No repeated stat groups within a game.')
    st.markdown(ui_html("""<style>
    [class*="st-key-combo_option_"]{background:radial-gradient(ellipse at 100% 0%,#8b5cf614,transparent 65%),#0d1822;border:1px solid #1d3242!important;border-radius:16px!important;padding:18px!important;box-shadow:0 8px 24px #00000024;}
    [class*="st-key-combo_option_"] [data-testid="stExpander"] details{background:#0d1822!important;border:1px solid #1d3242!important;border-radius:10px!important;overflow:hidden;}
    [class*="st-key-combo_option_"] [data-testid="stExpander"] summary{background:#102431!important;color:#cbd9e2!important;}
    .combo-legs{margin:4px 0 10px;display:grid;gap:8px;}
    .combo-leg{display:grid;grid-template-columns:minmax(0,1fr) 88px 88px;gap:12px;align-items:center;padding:13px 14px;background:#07121b;border:1px solid #1d3242;border-radius:11px;color:#f4f1ff;}
    .combo-player strong{font-size:14px;display:block;}.combo-player span{display:block;margin-top:4px;font-size:11px;color:#9db1c0;}
    .combo-choice{font-size:11px;text-align:center;font-weight:700;}.combo-choice strong{display:block;font-size:18px;margin-top:3px;color:#f4f1ff;}
    .combo-choice.more{color:#64e4b0;}.combo-choice.less{color:#ff8caa;}
    .combo-projection{text-align:right;}.combo-projection span{display:block;font-size:10px;color:#9db1c0;}.combo-projection strong{display:block;margin-top:3px;font-size:18px;color:#23e689;}
    @media(max-width:600px){.combo-leg{grid-template-columns:minmax(0,1fr) 66px 68px;gap:7px;padding:11px 9px;}.combo-player strong{font-size:12px;}.combo-player span{font-size:10px;}[class*="st-key-combo_option_"]{padding:12px!important;}}
    </style>"""),unsafe_allow_html=True)
    st.markdown(ui_html("""<style>[class*="st-key-played_combo_"]{padding:8px!important;gap:4px!important;}[class*="st-key-played_combo_"] button{min-height:28px!important;padding:2px 8px!important;font-size:12px!important;}</style>"""),unsafe_allow_html=True)
    combo_views = {
        'Suggestions': 'Suggestions',
        'Goblin Combos': 'Goblin',
        'Played entries': 'Played',
        'Hit rates': 'Hit rates',
    }
    if st.session_state.get('combo_mode') is not None and st.session_state['combo_mode'] not in combo_views:
        st.session_state.pop('combo_mode', None)
    mode = st.segmented_control(
        'Combo view', list(combo_views), default='Suggestions', key='combo_mode',
        format_func=combo_views.__getitem__, width='stretch',
    ) or 'Suggestions'
    if mode=='Goblin Combos':
        render_goblin_tracker(wf, st, allow_save=True)
        return
    if mode=='Hit rates':
        render_combo_hit_rates(wf.store,st)
        return
    if mode=='Suggestions':
        allowed,note=combo_board_ready(wf.store)
        if not allowed:
            st.info(note if note == NO_NBA_GAMES else 'Today’s picks are waiting for the complete board. '+note)
            st.caption('Saved combo history is preserved. New suggestions wait for the complete board; no extra odds requests are made.')
            return
        size=st.segmented_control('Players',[2,3,4,5,6],default=2,key='combo_size') or 2
        tier_mode='standard'
        with st.expander('Builder tools & exclusions', expanded=False):
            basis=st.segmented_control('Combo inputs',['Saved projections','Verified current lines'],default='Saved projections',key='combo_quote_basis') or 'Saved projections'
            quote_mode='research' if basis=='Saved projections' else 'verified'
            if quote_mode=='research':
                st.warning('Saved-projection paper combos: quoted lines may be stale. Verify each live line, tier and offered side before using an entry. Injury, history, player identity and model direction checks still apply.')
            snapshot=wf.store.get('combo_suggestions',slate_day()+(':'+tier_mode if tier_mode!='mixed' else '')+(':research' if quote_mode=='research' else '')) or {}
            st.caption('Standard or Regular lines, different games, teams and stats, saved probabilities of 50–60%, and an absolute saved spread below 10 points.')
            if not snapshot:
                st.info('Waiting for the board worker to save Standard suggestions.')
                return
            st.caption(f"Prepared {snapshot['created_at']} UTC · {snapshot['eligible_players']} eligible players")
            if not snapshot['eligible_players']:
                worker=wf.store.get('automation',slate_day()) or {}
                if worker.get('feed_partial') or worker.get('fantasy_partial'):
                    st.warning('The PrizePicks feed is incomplete for this slate. The main board can have prepared projections while Combos has zero verified, entry-ready PrizePicks lines. Saved projections are retained; no unverified combo will be labeled playable.')
                    st.caption(f"PrizePicks feed requests: {worker.get('feed_requests',0)} / {worker.get('feed_cap','?')} daily cap · Board ready: {(worker.get('coverage') or {}).get('ready','?')} · Combos generated: {(worker.get('combos') or {}).get('generated',0)}")
                else:
                    st.warning('No verified combo candidates passed all pregame checks. See the exclusion breakdown; rebuilding alone does not refresh provider lines or injury checks.')
            with st.container():
                st.markdown('**Selection checks and exclusion reasons**')
                st.write('Requires at least five history games, an availability check within one hour, and a different team for each leg.')
                if snapshot.get('excluded'):
                    st.dataframe(pd.DataFrame([{'Reason':k,'Lines excluded':v} for k,v in sorted(snapshot['excluded'].items(),key=lambda item:-item[1])]),hide_index=True,width='stretch')
                else:
                    st.caption('No rejection reasons recorded. The saved board may be empty; check the Plays tab and board storage.')
        keys=(snapshot.get('sizes') or {}).get(str(size),[])
        if not keys:
            st.info(f'No saved {size}-player combo passed the builder checks.')
            available=[str(n) for n in range(2,7) if (snapshot.get('sizes') or {}).get(str(n))]
            if available:st.caption('Saved suggestions exist for these player counts: '+', '.join(available)+'. Each entry is rechecked before use.')
            st.caption('A larger combo needs additional eligible players and games. Stale lines cannot be made current by rebuilding. Current lines can be confirmed in Settings → Enter current PrizePicks lines without API credits.')
        from injury_news import card_news_key, live_status_for, news_warning, read_live_posts
        news_posts = read_live_posts(wf.store)
        reference = combo_clock()
        hidden_out = 0
        exposure=combo_player_exposure(wf.store,tier_mode,quote_mode,size) if keys else {}
        for number,key in enumerate(plays_page(keys, "combo_suggestions"),1):
            combo=wf.store.get('combo',key)
            if (not combo or combo.get('selection_revision')!=combo_selection_revision()
                    or not combo_selection_valid(combo['legs'])):
                continue
            statuses = [(leg['card']['Player'], live_status_for(news_posts, *card_news_key(leg['card']), reference))
                        for leg in combo['legs']]
            if any(status == 'OUT' for _, status in statuses):
                hidden_out += 1
                continue
            valid,note=combo_live_check(wf.store,combo)
            with st.container(border=True,key='combo_option_'+key):
                st.markdown(f'**Option {number} · {size} players**')
                for player, status in statuses:
                    if warning := news_warning(status):
                        st.warning(f'{player} · {warning}')
                st.caption(('Ready for platform review · ' if valid else 'Needs review · ')+note)
                games=len({leg['event_id'] for leg in combo['legs']})
                st.caption(f'{games} different games · {size} different stats')
                shared=sum(exposure.get(str(leg['player_id']),0)>0 for leg in combo['legs'])
                if shared:
                    st.caption(f'Player overlap: {shared} of {size} also appear in other saved sizes or played entries. These slips share outcomes.')
                st.markdown(ui_html(combo_legs_html(combo['legs'],{leg['forecast_id']:wf.store.get('forecast',leg['forecast_id']) for leg in combo['legs']})),unsafe_allow_html=True)
                ranking_version=(combo.get('ranking_model') or {}).get('version','original-gap-v1')
                st.caption(f"Ranking: {ranking_version} · Estimated joint hit probability {combo['ranking_score']:.2%}, assuming independence.")
                combo_played_button(wf.store,combo,st,'suggestion')
                with st.expander('Optional: entry ID, stake and payout details'):
                    st.caption('Only record after submitting in PrizePicks and before the first game. Copy the entry’s actual payout schedule; no standard rates are assumed.')
                    with st.form('played_'+key):
                        entry_id=st.text_input('PrizePicks entry ID',key='entryid_'+key)
                        entry_type=st.segmented_control('Entry type',['Power','Flex'],default='Power',key='entrytype_'+key)
                        stake=st.number_input('Stake ($)',min_value=0.0,step=1.0,key='stake_'+key)
                        st.caption('Total-return multipliers from your entry. Enter 0 for outcomes with no payout.')
                        payout_columns=st.columns(min(size+1,4))
                        terms={str(hits):payout_columns[hits % len(payout_columns)].number_input(
                            f'{hits} of {size} correct · × return',min_value=0.0,step=.1,
                            key=f'terms_{key}_{hits}') for hits in range(size+1)}
                        confirmed=st.checkbox('I submitted these exact lines and directions; payout terms match my entry.',key='confirm_'+key)
                        submit=st.form_submit_button('Record played entry',disabled=not valid)
                    if submit:
                        try:
                            record_combo_actual(wf.store,combo,entry_id,entry_type,stake,terms,confirmed)
                            st.success('Played entry recorded separately from paper suggestions.')
                        except (ValueError,TypeError,json.JSONDecodeError) as error:st.error(str(error))

        if hidden_out:
            st.caption(f'{hidden_out} saved combo suggestion(s) hidden because a player was ruled out.')
    else:
        marked=[v for _,v in wf.store.items('combo_played') if v.get('active')]
        marked.sort(key=lambda v:v.get('marked_at',''),reverse=True)
        entries=wf.store.items('combo_actual')
        if not marked and not entries:st.info('Nothing marked as played yet. Tap I played this on a suggestion or a saved combo in Settings → Combo research history.')
        if marked:
            st.caption('Self-reported played combos. Payout not assumed; marks after tipoff are a personal log, not a pregame test record.')
            saved = [(entry, wf.store.get('combo',entry['combo_id'])) for entry in marked]
            saved = [(entry,combo) for entry,combo in saved if combo]
            dates = sorted({combo['day'] for _,combo in saved},reverse=True)
            selected_day = st.selectbox('Played game date',['All dates']+dates,key='played_combo_date')
            saved = [(entry,combo) for entry,combo in saved if selected_day=='All dates' or combo['day']==selected_day]
            for entry,combo in plays_page(saved, 'played_combos'):
                grades = {leg['forecast_id']: wf.store.get('grade', leg['forecast_id']) for leg in combo['legs']}
                grade=combo_directional_grade(combo,grades)
                outcomes={leg['forecast_id']:leg for leg in grade['legs']}
                status={'ALL_HIT':('All hit','#22c55e'),'MISSED':('Missed','#ef4444'),'PENDING':('Pending','#9db1c0'),'VOID_REVIEW':('Tie / DNP review','#9db1c0')}.get(grade['state'],('Review','#9db1c0'))
                with st.container(border=True,key='played_combo_'+combo['id']):
                    html=f'<div style="display:flex;justify-content:space-between;gap:6px;font-size:14px"><strong>{combo["size"]}-player entry</strong><strong style="color:{status[1]}">{status[0]}</strong></div>'
                    html+=f'<div style="color:#9db1c0;font-size:11px;margin:2px 0">{ui_text(combo["day"])} · {grade["wins"]}/{combo["size"]} hit · {grade["pending"]} pending · {grade["voids"]} tie/DNP</div>'
                    html+='<div style="display:flex;height:4px;border-radius:4px;overflow:hidden;margin:5px 0">'
                    for count,color in ((grade['wins'],'#22c55e'),(grade['losses'],'#ef4444'),(grade['pending'],'#64748b'),(grade['voids'],'#94a3b8')):
                        if count:html+=f'<div style="flex:{count};background:{color}"></div>'
                    html+='</div>'
                    for leg in combo['legs']:
                        outcome=outcomes[leg['forecast_id']]
                        result=outcome['outcome']
                        color={'WIN':'#22c55e','LOSS':'#ef4444'}.get(result,'#9db1c0')
                        mark={'WIN':'✓','LOSS':'✕'}.get(result,'')
                        actual=outcome.get('actual')
                        actual='—' if actual is None else str(actual)
                        html+=f'<div style="display:flex;justify-content:space-between;align-items:center;gap:6px;border-top:1px solid #263b4b;padding:4px 0;font-size:13px;line-height:1.25"><div><strong>{ui_text(ui_name(leg["card"]["Player"]))}</strong><div style="font-size:11px;color:#9db1c0">{ui_text(ui_stat(leg["card"]))} · {ui_text(leg["direction"])} {ui_text(str(leg["card"]["Line"]))}</div></div><div style="text-align:right;color:{color}"><strong>{ui_text(actual)} <span style="font-size:15px;font-weight:800;color:{color}">{mark}</span></strong><div style="font-size:11px">{ui_text(result)}</div></div></div>'
                    st.markdown(ui_html(html),unsafe_allow_html=True)
        if entries:st.markdown('**Entries with stake and payout details**')
        for key,entry in plays_page(entries, "actual_combos"):
            combo=wf.store.get('combo',entry['combo_id'])
            grade=wf.store.get('combo_grade',entry['combo_id']) or combo_directional_grade(combo,{leg['forecast_id']: wf.store.get('grade', leg['forecast_id']) for leg in combo['legs']})
            result=combo_money_result(entry,grade)
            with st.container(border=True):
                st.markdown(f"**{entry['entry_id']} · {combo['size']} players · {entry['entry_type']}**")
                from audit_display import render_saved_report
                render_saved_report(st,result)
                with st.expander('Confirm platform settlement / reboot / revised payout'):
                    st.caption('Use the platform’s settled return for ties, DNPs, reboots or other adjustments. This confirmation never rewrites the original picks or model grades.')
                    with st.form('settlement_'+key):
                        amount=st.number_input('Total returned ($), including returned stake',min_value=0.0,step=.01,key='return_'+key)
                        reason=st.text_input('Platform settlement note',key='settlenote_'+key)
                        confirm=st.checkbox('This entry is fully settled in PrizePicks.',key='settleconfirm_'+key)
                        clicked=st.form_submit_button('Confirm platform return')
                    if clicked:
                        if not confirm or not reason.strip():st.error('Confirm settlement and enter a note.')
                        else:
                            updated=dict(entry,platform_return=float(amount),platform_note=reason.strip(),platform_confirmed_at=now())
                            wf.store.put('combo_actual',key,updated)
                            st.rerun()
    st.caption('Entry-specific payouts and platform rules: '+COMBO_RULES_URL)


def record_combo_actual(store,combo,entry_id,entry_type,stake,terms,confirmed,reference=None):
    valid,note=combo_live_check(store,combo,reference)
    if not valid:raise ValueError(note)
    if not confirmed or not str(entry_id).strip():raise ValueError('Confirm the submitted entry and provide its entry ID.')
    if entry_type not in ('Power','Flex') or not math.isfinite(float(stake)) or float(stake)<=0:
        raise ValueError('Entry type and positive stake are required.')
    if not isinstance(terms,dict) or set(terms)!={str(i) for i in range(combo['size']+1)}:
        raise ValueError('Provide a multiplier for every correct-pick count, including zero-return counts.')
    if any(type(v) not in (float,int) or not math.isfinite(v) or v<0 for v in terms.values()):
        raise ValueError('Every return multiplier must be a finite nonnegative number.')
    if terms[str(combo['size'])]<=0:raise ValueError('Record the positive all-correct payout shown on your entry.')
    key=hashlib.sha256(str(entry_id).strip().encode()).hexdigest()
    if store.get('combo_actual',key):raise ValueError('This platform entry ID is already recorded.')
    store.put('combo_actual',key,{'entry_id':str(entry_id).strip(),'combo_id':combo['id'],
        'entry_type':entry_type,'stake':float(stake),'terms':terms,'recorded_at':combo_clock(reference).isoformat()},immutable=True)


def combo_money_result(entry,grade):
    if entry.get('platform_confirmed_at'):
        amount=float(entry['platform_return'])
        return {'Status':'Platform-confirmed','Stake':entry['stake'],'Return':amount,'Profit':round(amount-entry['stake'],2)}
    if grade['state'] in ('PENDING','VOID_REVIEW'):
        return {'Status':'Pending games' if grade['state']=='PENDING' else 'Platform settlement required: tie / DNP',
                'Return':None,'Profit':None}
    multiplier=entry['terms'][str(grade['wins'])]
    amount=round(entry['stake']*multiplier,2)
    return {'Status':'Calculated from recorded terms; confirm any platform reboots or adjustments',
            'Stake':entry['stake'],'Return':amount,'Profit':round(amount-entry['stake'],2)}


def combo_pattern_rows(store,cohort_rows):
    from collections import defaultdict
    buckets=defaultdict(dict)
    grades=dict(store.items('grade'))
    combos=dict(store.items('combo'))
    for row in cohort_rows:
        combo=combos[row['Combo ID']]
        for leg in combo['legs']:
            outcome=(grades.get(leg['forecast_id']) or {}).get('outcome')
            if outcome not in ('WIN','LOSS'):continue
            key=leg['forecast_id']
            for label in ('Direction: '+leg['direction'],'Stat: '+leg['stat_group'],
                          'Tier: '+str(leg['card'].get('Line Type'))):
                buckets[label][key]=outcome
        if row['Result'] in ('ALL_HIT','MISSED'):
            games=len({leg['event_id'] for leg in combo['legs']})
            label='Combo exposure: '+('Separate games' if games==combo['size'] else 'Shared game')
            buckets[label][combo['id']]=row['Result']
    return [{'Pattern':label,'Unique records':len(values),
             'Hit / all-hit rate':sum(v in ('WIN','ALL_HIT') for v in values.values())/len(values)}
            for label,values in sorted(buckets.items())]


def permanent_final_absence(reason, attempts, start, current):
    """Stop retrying unresolved exact-ID final absences after six old attempts."""
    return (str(reason).startswith('Final game: exact player ID absent from boxscore')
            and int(attempts) >= 6
            and pd.notna(pd.to_datetime(start, utc=True, errors='coerce'))
            and current - pd.to_datetime(start, utc=True) > pd.Timedelta(hours=48))


class Workflow:
    def __init__(self, engine, store):
        self.e = engine
        self.store = store

    def event_for(self, card):
        start = pd.to_datetime(
            card["Start (UTC)"],
            utc=True,
        )

        date = start.tz_convert(
            "America/New_York"
        ).strftime("%Y%m%d")

        board = self.e["saved_fetch"](
            self.e["ESPN_BASE"] + "scoreboard",
            {"dates": date},
            ttl_seconds=300,
        )

        team_key = self.e["engine_team_key"]

        wanted = {
            team_key(name)
            for name in str(card["Game"]).split(" vs ")
        }

        if len(wanted) != 2 or not all(wanted):
            raise ValueError("Two distinct known NBA teams are required.")

        events = []

        for event in board.get("events", []):
            stamp = pd.to_datetime(
                event.get("date"),
                utc=True,
                errors="coerce",
            )

            if (
                pd.isna(stamp)
                or abs((stamp - start).total_seconds()) > 900
            ):
                continue

            for competition in event.get("competitions", []):
                competitors = competition.get(
                    "competitors",
                    [],
                )

                returned_teams = {
                    team_key(
                        item.get("team", {}).get(
                            "displayName",
                            "",
                        )
                    )
                    for item in competitors
                }

                if (
                    len(competitors) == 2
                    and returned_teams == wanted
                ):
                    events.append((event, competition))

        if len(events) != 1:
            raise ValueError(
                "No unique ESPN fixture matches "
                "the teams and start time."
            )

        return events[0]

    def player(self, card):
        from market_compare import normalize_player_name

        team_key = self.e["engine_team_key"]
        def normalize(name):
            return normalize_player_name(name, strip_suffix=False)

        names = {
            team_key(name)
            for name in card["Game"].split(" vs ")
        }

        teams = [
            team
            for team in self.e["espn_teams"]()
            if team_key(team["displayName"]) in names
        ]

        if len(teams) != 2:
            raise ValueError(
                "Matchup team identities are unavailable."
            )

        matches = []
        suffix_matches = []

        for team in teams:
            url = (
                self.e["ESPN_BASE"]
                + f"teams/{team['id']}/roster"
            )

            roster = self.e["saved_fetch"](
                url,
                {},
                ttl_seconds=300,
            )

            for athlete in roster.get("athletes", []):
                if roster_name_key(athlete.get('displayName', '')) == roster_name_key(card['Player']):
                    suffix_matches.append((team, athlete, self.e['cached_response_time'](url, {})))
                if normalize(
                    athlete.get("displayName", "")
                ) == normalize(card["Player"]):
                    matches.append((
                        team,
                        athlete,
                        self.e["cached_response_time"](
                            url,
                            {},
                        ),
                    ))

        if not matches:
            matches = suffix_matches
        if len(matches) != 1:
            raise ValueError(
                "Player does not uniquely match "
                "a current matchup roster."
            )

        return matches[0]

    def availability(self, player_id, team_id):
        try:
            url = self.e["ESPN_BASE"] + "injuries"

            data = self.e["saved_fetch"](
                url,
                {},
                ttl_seconds=60,
            )

            if not isinstance(data.get("injuries"), list):
                raise ValueError("Invalid injury feed.")

            entries = []
            teammates = []

            for group in data["injuries"]:
                for injury in group.get("injuries", []):
                    if str(group.get('id')) != str(team_id):
                        continue
                    returned_id = espn_injury_player_id(injury.get('athlete') or {})

                    if returned_id:
                        athlete=injury.get("athlete") or {}
                        teammates.append({"player_id":returned_id,"team_id":str(team_id),
                            "name":athlete.get("displayName") or athlete.get("fullName"),
                            "status":injury.get("status"),"date":injury.get("date")})

                    if returned_id == str(player_id):
                        entries.append(injury)

            return {
                "entries": entries,
                "teammates": teammates,
                "identity_parser": 2,
                "checked_at": now(),
                "fetched_at": self.e[
                    "cached_response_time"
                ](url, {}),
                "available": True,
            }

        except Exception:
            return {
                "entries": [],
                "available": False,
                "checked_at": now(),
            }

    def enrich(
        self,
        result,
        history,
        card,
        player,
        event_id,
        context,
        availability,
    ):
        result = dict(result)

        if any(
            str(entry.get("status", "")).lower()
            in ("out", "suspended")
            for entry in availability.get("entries", [])
        ):
            raise ValueError(
                "Player is listed out or suspended; "
                "no playable projection."
            )

        components = result["components"]

        weights = self.e.get(
            "fantasy_weights",
            lambda record: None,
        )(card) or {}

        baseline = sum(
            float(component["Expected minutes"])
            * float(component["Per minute"])
            * weights.get(component["Stat"], 1.0)
            for component in components
        )

        adjusted = float(result["projection"])

        stat_key = (
            "PrizePicks Fantasy"
            if weights
            else "+".join(sorted(
                self.e["market_columns"](card)
            ))
        )

        model = self.store.get(
            "model",
            stat_key,
            {
                "alpha": 1.0,
                "version": "initial-v1",
            },
        )

        alpha = float(model["alpha"])

        forecast = max(
            0.0,
            baseline + alpha * (adjusted - baseline),
        )

        # Experimental calibration: shrink only the final learned PTS contribution.
        points_contribution = sum(
            (float(c["Expected minutes"]) * float(c["Per minute"])
             + alpha * (float(c["Projection"]) - float(c["Expected minutes"]) * float(c["Per minute"])))
            * weights.get("PTS", 1.0)
            for c in components if c["Stat"] == "PTS"
        )
        forecast = max(0.0, forecast - 0.05 * points_contribution)
        result["calibration_version"] = "pts-095-confidence-060-v1"
        result["points_calibration_factor"] = 0.95 if any(c["Stat"] == "PTS" for c in components) else 1.0

        line = float(card["Line"])

        result.update(
            baseline=baseline,
            matchup_projection=adjusted,
            projection=forecast,
            direction="MORE" if forecast > line else "LESS",
            gap=forecast - line,
            tie=abs(forecast - line) < 1e-9,
            learning_model=model,
            stat_group=stat_key,
            event_id=str(event_id),
            player_id=str(player["id"]),
            game_context=context,
            availability=availability,
        )

        columns = self.e["market_columns"](card)

        sample = history.copy()
        sample["GAME_DATE"] = pd.to_datetime(
            sample["GAME_DATE"],
            utc=True,
        )

        current = sample[
            (
                sample["SEASON"]
                == self.e["current_season"]()
            )
            & (
                sample["GAME_DATE"]
                < pd.Timestamp.now(tz="UTC")
            )
        ].sort_values(
            "GAME_DATE",
            ascending=False,
        ).head(15)

        if "score_frame" in self.e:
            values = self.e["score_frame"](
                current,
                card,
            ).dropna()
        else:
            values = current[columns].apply(
                pd.to_numeric,
                errors="coerce",
            ).sum(
                axis=1,
                min_count=len(columns),
            ).dropna()

        recent_sample=sample[sample['GAME_DATE'] < min(pd.Timestamp.now(tz='UTC'),pd.to_datetime(card['Start (UTC)'],utc=True))].sort_values('GAME_DATE',ascending=False)
        if 'GAME_ID' in recent_sample:recent_sample=recent_sample.drop_duplicates('GAME_ID')
        recent_sample=recent_sample.head(10)
        recent_scores=(self.e['score_frame'](recent_sample,card) if 'score_frame' in self.e else
                       recent_sample[columns].apply(pd.to_numeric,errors='coerce').sum(axis=1,min_count=len(columns)))
        result['recent_values']=[float(value) for value in reversed(recent_scores.tolist()) if pd.notna(value) and math.isfinite(float(value))]

        spread = (
            float(values.std(ddof=1))
            if len(values) > 1
            else 0.0
        )

        result["standardized_gap"] = (
            abs(result["gap"]) / spread
            if spread > 1e-9
            else None
        )

        result["historical_more_rate"] = (
            float((values > line).mean())
            if len(values)
            else None
        )

        result["ranking_games"] = len(values)

        # Directional normal approximation for weighted Fantasy and combo props.
        # Historical score_frame values are combined *per game*, retaining
        # covariance between components instead of summing independent SDs.
        is_combined_stat = stat_key == "PrizePicks Fantasy" or "+" in stat_key
        if is_combined_stat:
            combined_scores = pd.to_numeric(values, errors="coerce").dropna()
            combined_scores = combined_scores[
                np.isfinite(combined_scores.to_numpy(dtype=float))
            ]
            if len(combined_scores) >= 3:
                combined_variance = float(combined_scores.var(ddof=1))
                if stat_key == "PrizePicks Fantasy":
                    # Weighted component variance with assumed 0.30
                    # correlation for volume-stat pairs. This replaces
                    # the empirical combined variance when data is complete.
                    volume_stats = {"PTS", "REB", "AST", "FG3M"}
                    component_sds = {}
                    component_variance = 0.0
                    valid_components = True
                    for stat, weight in weights.items():
                        if not weight:
                            continue
                        if stat not in current.columns:
                            valid_components = False
                            break
                        series = pd.to_numeric(
                            current[stat], errors="coerce"
                        ).dropna()
                        if len(series) < 3:
                            valid_components = False
                            break
                        sd = float(series.std(ddof=1))
                        if not math.isfinite(sd):
                            valid_components = False
                            break
                        component_sds[stat] = abs(float(weight)) * sd
                        component_variance += (float(weight) * sd) ** 2
                    if valid_components and component_sds:
                        for index, stat_a in enumerate(component_sds):
                            for stat_b in list(component_sds)[index + 1:]:
                                if stat_a in volume_stats and stat_b in volume_stats:
                                    component_variance += (
                                        2.0 * 0.30 * float(weights[stat_a])
                                        * float(weights[stat_b])
                                        * (component_sds[stat_a] / abs(float(weights[stat_a])))
                                        * (component_sds[stat_b] / abs(float(weights[stat_b])))
                                    )
                        combined_variance = component_variance
                if math.isfinite(combined_variance) and combined_variance > 1e-9:
                    combined_sd = math.sqrt(combined_variance)
                    z = (line - forecast) / combined_sd
                    p_more = 0.5 * math.erfc(z / math.sqrt(2.0))
                    p_less = 1.0 - p_more
                    result["p_more"] = p_more
                    result["p_less"] = p_less
                    result["estimated_hit_probability"] = (
                        p_more if result["direction"] == "MORE" else p_less
                    )
                    result["probability_sample_games"] = len(combined_scores)
                    result["probability_method"] = ("combined-score-covariance-v2" if stat_key == "PrizePicks Fantasy" else "combined-score-normal-v1")
                    result["probability_note"] = (
                        "Uncalibrated normal approximation using the projected "
                        "mean and combined-score variance (Fantasy uses assumed "
                        "0.30 volume-stat correlation when component data "
                        "is available). Conditional on playing."
                    )

        # For standard stats, use the existing centered-history probability
        # estimator in both directions (no new API or market inputs).
        if "p_more" not in result and len(values) >= 3:
            shifted = values - float(values.mean()) + forecast
            above = int((shifted > line).sum())
            below = int((shifted < line).sum())
            denominator = above + below + 2
            result["p_more"] = (above + 1) / denominator
            result["p_less"] = (below + 1) / denominator
            result["probability_sample_games"] = len(values)
            result["probability_method"] = "experimental-centered-history-v1"
            result["probability_note"] = (
                "Uncalibrated shifted recent-game distribution; "
                "conditional on playing and no tie. Saved before the game."
            )

        # Require both better-than-even probability and a two-percentage-point
        # directional margin (tau), so near-50/50 outcomes are PASS.
        # A projection exactly on the line is a tie, regardless of sample noise.
        p_more = result.get("p_more")
        p_less = result.get("p_less")
        valid_probs = (
            p_more is not None and p_less is not None
            and all(math.isfinite(float(p)) and 0 <= float(p) <= 1
                    for p in (p_more, p_less))
        )
        if valid_probs:
            result["raw_p_more"], result["raw_p_less"] = p_more, p_less
            if p_more > 0.65:
                p_more, p_less = 0.60, 0.40
            elif p_less > 0.65:
                p_more, p_less = 0.40, 0.60
            result["p_more"], result["p_less"] = p_more, p_less
        tau = 0.02
        if result["tie"] or not valid_probs:
            direction = "PASS"
        elif p_more > 0.50 and p_more > p_less + tau:
            direction = "MORE"
        elif p_less > 0.50 and p_less > p_more + tau:
            direction = "LESS"
        else:
            direction = "PASS"
        result["direction"] = direction
        result["direction_method"] = "probability-direction-tau-0.02-v2"
        result["direction_tau"] = tau
        result["estimated_hit_probability"] = (
            result["p_more"] if direction == "MORE"
            else result["p_less"] if direction == "LESS"
            else None
        )

        from probability_calibration import raw_probability, display_probability
        result["legacy_estimated_hit_probability"] = result["estimated_hit_probability"]
        result["estimated_hit_probability"] = raw_probability(result)
        result["calibrated_probability"] = display_probability(result)

        for source_field in (
            "advanced",
            "position_data",
            "games",
        ):
            source_value = result.get(source_field)

            if source_value is not None:
                source_id = hashlib.sha256(
                    encode(source_value).encode()
                ).hexdigest()

                self.store.put(
                    "source",
                    source_id,
                    {"data": source_value},
                    immutable=True,
                )

                result[source_field] = {
                    "source_ref": source_id,
                }

        result["warnings"] = list(
            result.get("warnings", [])
        )

        if not availability["available"]:
            result["warnings"].append(
                "Injury report unavailable; "
                "playing status is unverified."
            )

        elif not availability["entries"]:
            result["warnings"].append('No matching injury entry returned; this does not confirm playing or starting.')
        elif availability["entries"]:
            statuses = ", ".join(
                str(entry.get("status", "Unknown"))
                for entry in availability["entries"]
            )

            result["warnings"].append(
                "Injury designation: " + statuses
            )

        result["warnings"].append(
            "Blowout spread is context. No arbitrary minutes "
            "deduction is applied; injured teammate usage and "
            "minutes restrictions require verified inputs."
        )

        result["selection_allowed"] = pick_is_selectable(card, result)

        if not result["selection_allowed"]:
            result["warnings"].append(
                pick_side_note(card, result)
            )

        return result

    def freeze(
        self,
        card,
        result,
        season,
        snapshot=None,
    ):
        player_id = result.get("player_id")
        if player_id is None or not str(player_id).strip():
            print("FORECAST_REJECTION", encode({
                "reason": "Missing frozen player_id",
                "player": card.get("Player"),
                "fixture_id": card.get("Fixture ID"),
                "stat": card.get("Stat"),
                "line": card.get("Line"),
            }), flush=True)
            raise ValueError("Missing frozen player_id")
        validate_forecast_numbers(card, result)
        from grading_v3 import direction_for
        direction_for(result)
        event, competition = self.event_for(card)

        start = pd.to_datetime(
            card["Start (UTC)"],
            utc=True,
        )

        state = competition.get(
            "status",
            event.get("status", {}),
        ).get("type", {}).get("state")

        if (
            start <= pd.Timestamp.now(tz="UTC")
            or state != "pre"
        ):
            raise ValueError(
                "Fixture is no longer pregame; "
                "no new record saved."
            )

        key = identity(card)
        signature = market_signature(card, str(event["id"]))
        prepared_index=getattr(self,'_preparation_event_index',None)
        if prepared_index is not None:
            existing=prepared_index.get(signature)
        else:
            existing = next((frozen for _, frozen in
                unique_forecasts(saved_forecast_records(self.store))
                if market_signature(frozen["card"], frozen.get("event_id")) == signature), None)
        if existing is not None:
            if market_signature(existing.get('card') or {})!=market_signature(card) and getattr(self,'_lookup_diagnostic_count',0)<3:
                self._lookup_diagnostic_count=getattr(self,'_lookup_diagnostic_count',0)+1
                print('SPORTS_LAB_REUSED_EVENT',encode({'event_id':str(event['id']),
                    'requested':{k:card.get(k) for k in ('Game','Player','Start (UTC)','Stat','Line','Platform')},
                    'original':{k:(existing.get('card') or {}).get(k) for k in ('Game','Player','Start (UTC)','Stat','Line','Platform')}}),flush=True)
            return existing

        from live_mc_v1 import promote, stat_group
        weights = self.e.get("fantasy_weights", lambda _: None)(card)
        columns = self.e["market_columns"](card)
        group = stat_group(card, columns, weights)
        if group:
            result = promote(result, card, season, str(event["id"]), columns, weights, self.store)
            result["selection_allowed"] = pick_is_selectable(card, result)

        created_at = now()
        if pd.to_datetime(created_at, utc=True) >= start:
            raise ValueError("Fixture started before the forecast could be saved.")
        value = {
            "id": key,
            "created_at": created_at,
            "card": dict(card),
            "season": season,
            "result": result,
            "event_id": str(event["id"]),
            "snapshot": snapshot or {},
            "odds_scan_at": self.e[
                "st"
            ].session_state.get("v4_scan_at"),
        }

        self.store.put(
            "forecast",
            key,
            value,
            immutable=True,
        )

        frozen = self.store.get("forecast", key)
        if prepared_index is not None:
            prepared_index.setdefault(signature,frozen)
        self.record_paper_forecast(frozen)

        return frozen

    def calculate(self, card, season):
        event, competition = self.event_for(card)

        state = competition.get(
            "status",
            event.get("status", {}),
        ).get("type", {}).get("state")

        if state != "pre":
            raise ValueError(
                "Fixture is no longer pregame."
            )

        team, player, roster_time = self.player(card)

        availability = self.availability(
            player["id"],
            team["id"],
        )

        statuses = {
            str(entry.get("status", "")).strip().lower()
            for entry in availability["entries"]
        }

        if statuses & {"out", "suspended"}:
            raise ValueError(
                "Player is listed out or suspended; "
                "no playable projection."
            )

        history = self.e["fetch_player_history"](
            str(player["id"]),
            player["displayName"],
            season,
        )

        position, evidence = self.e["engine_position"](
            team,
            player,
            season,
        )

        optional = []

        for name, arguments in (
            ("load_team_advanced", (season,)),
            ("load_position_defense", ()),
        ):
            try:
                optional.append(
                    self.e[name](*arguments)
                )
            except Exception:
                optional.append(None)

        from injury_news import read_posts, usage_context, pass_result
        news_posts = getattr(self, '_news_posts', None)
        if news_posts is None:
            news_posts = read_posts(self.store)
        news_context = {}
        if news_posts:
            try:
                roster = self.e["saved_fetch"](self.e["ESPN_BASE"] + f"teams/{team['id']}/roster", {}, ttl_seconds=300)
                news_context = usage_context(news_posts, player, roster.get("athletes", []), card["Start (UTC)"])
            except Exception:
                news_context = usage_context(news_posts, player, [], card["Start (UTC)"])

        result = self.e["calculate_player_projection"](
            history,
            card,
            season,
            team["displayName"],
            position,
            *optional,
            news_context=news_context,
        )
        result.setdefault('warnings', []).extend(history.attrs.get('history_warnings', []))

        context = self.e["engine_game_context"](card)

        result = self.enrich(
            result,
            history,
            card,
            player,
            event["id"],
            context,
            availability,
        )

        if news_context.get("out"):
            pass_result(result)
        result["injury_news_context"] = news_context
        result["position_evidence"] = evidence
        result["market"] = self.e["engine_no_vig"](card)
        from teammate_context import from_availability
        result["teammate_context"] = from_availability(availability,player["id"])
        from predictive_context import build as build_predictive_context
        result['predictive_context']=build_predictive_context(history,card,pd.Timestamp.now(tz='UTC'),result['teammate_context'],availability)

        if card.get("Platform") == "kalshi":
            try:
                result["kalshi"] = self.e[
                    "native_kalshi_quote"
                ](card)
            except Exception as error:
                result["kalshi"] = {
                    "available": False,
                    "reason": str(error),
                }

        return self.freeze(
            card,
            result,
            season,
            {
                "roster": player,
                "roster_fetched_at": roster_time,
                "verified_team_id": str(team["id"]),
            },
        )

    def board(self, rows, season, progress=None):
        unique = {}
        for card in rows:
            if card.get("Decoded"):
                unique.setdefault(market_signature(card), card)
        saved_index = forecast_index(saved_forecast_records(self.store))

        outcomes = []

        for index, (key, card) in enumerate(unique.items()):
            try:
                saved = saved_prediction(saved_index, card)

                value = saved or self.calculate(card, season)
                result = value["result"]

                future = (
                    pd.to_datetime(
                        card["Start (UTC)"],
                        utc=True,
                    )
                    > pd.Timestamp.now(tz="UTC")
                )

                outcomes.append({
                    "Player": card["Player"],
                    "Platform": card["Platform"],
                    "Stat": card["Stat"],
                    "Line": float(card["Line"]),
                    "Pick": result["direction"],
                    "Projection": result["projection"],
                    "Ranking score": result.get(
                        "standardized_gap"
                    ),
                    "Games": result.get("ranking_games"),
                    "Start (UTC)": card["Start (UTC)"],
                    "Forecast ID": value["id"],
                    "Eligible side": result.get(
                        "selection_allowed",
                        True,
                    ),
                    "Status": (
                        "Frozen"
                        if future
                        else "Started / historical forecast"
                    ),
                })

            except Exception as error:
                outcomes.append({
                    "Player": card["Player"],
                    "Platform": card["Platform"],
                    "Stat": card["Stat"],
                    "Line": card["Line"],
                    "Status": str(error),
                    "Forecast ID": key,
                })

            if progress:
                progress(
                    (index + 1) / max(1, len(unique))
                )

        return outcomes

    def grade(self, limit=100, time_budget=120, force_retry=False, skip_ids=None, selected_records=None):
        """Grade pregame forecasts fairly; keep failures inspectable and retryable."""
        from grading_v3 import direction_for, retry_policy, IdentityReviewRequired, TemporaryGradingError, PermanentGradingError
        counts = {"passes": 0, "identity_review": 0, "graded": 0, "pending": 0, "errors": 0, "DNP": 0,
                  "ties": 0, "attempted": 0, "deferred": 0, "remaining": 0,
                  "future_start": 0, "invalid_start": 0, "late_excluded": 0,
                  "earliest_future_start": None, "latest_future_start": None,
                  "due": 0, "checked_ids": []}
        skip_ids = set(skip_ids or [])
        if selected_records is not None:
            records = [(key, frozen) for key, frozen in selected_records if key not in skip_ids
                       and not (self.store.get('audit_error', key) or {}).get('legacy_retired')]
        elif callable(getattr(self.store, 'query', None)) and callable(getattr(self.store, 'forecast_items', None)):
            candidates = {row[0] for row in self.store.query(
                "SELECT f.key FROM sports_records f WHERE f.namespace='forecast' "
                "AND NOT EXISTS (SELECT 1 FROM sports_records g "
                "WHERE g.namespace='grade' AND g.key=f.key)", (), True)}
            # Deduplicate against ALL original forecasts, including settled ones.
            # Otherwise a later duplicate of a settled pick could be graded.
            originals = unique_forecasts(self.store.forecast_items(metadata_only=True)) if candidates else []
            read = getattr(self.store, "grading_forecast", None)
            records = [(key, read(key) if callable(read) else self.store.get("forecast", key)) for key, _ in originals
                       if key in candidates and key not in skip_ids
                       and not (self.store.get("audit_error", key) or {}).get("legacy_retired")]
        else:
            settled = {key for key, _ in self.store.items("grade")}
            records = [(key, frozen) for key, frozen in unique_forecasts(saved_forecast_records(self.store))
                       if key not in settled and key not in skip_ids
                       and not (self.store.get("audit_error", key) or {}).get("legacy_retired")]
        current = pd.Timestamp.now(tz="UTC")
        due = []
        for key, frozen in records:
            try:
                start = pd.to_datetime(frozen["card"]["Start (UTC)"], utc=True)
                if start > current:
                    counts["pending"] += 1
                    counts["future_start"] += 1
                    iso = start.isoformat()
                    if counts["earliest_future_start"] is None or iso < counts["earliest_future_start"]:
                        counts["earliest_future_start"] = iso
                    if counts["latest_future_start"] is None or iso > counts["latest_future_start"]:
                        counts["latest_future_start"] = iso
                    continue
            except (KeyError, ValueError, TypeError):
                counts["invalid_start"] += 1
                # A malformed forecast is a genuine error, not an upcoming game.
                pass
            previous = self.store.get("audit_error", key)
            if previous and previous.get('deferred_permanently'):
                counts['deferred'] += 1
                continue
            if previous and not force_retry:
                next_retry = pd.to_datetime(previous.get("retry_after"), utc=True, errors="coerce")
                upgraded_absence_check = (previous.get('verification_version') != 2 and
                    str(previous.get('reason', '')).startswith('Final game: exact player ID absent'))
                if pd.notna(next_retry) and next_retry > current and not upgraded_absence_check:
                    counts["deferred"] += 1
                    continue
            due.append((key, frozen))

        counts["due"] = len(due)
        # Older failures are not allowed to monopolize the first 20 slots.
        due.sort(key=lambda item: (
            bool(self.store.get("audit_error", item[0])),
            str(item[1].get("card", {}).get("Start (UTC)", "")), item[0]))
        event_pending = {}
        summaries = {}
        identities = {}
        began = time.monotonic()
        for index, (key, frozen) in enumerate(due):
            if counts["attempted"] >= limit or time.monotonic() - began > time_budget:
                counts["remaining"] = len(due) - index
                break
            counts["attempted"] += 1
            counts["checked_ids"].append(key)
            try:
                card = frozen["card"]
                result = frozen["result"]
                start = pd.to_datetime(card["Start (UTC)"], utc=True)
                created = pd.to_datetime(frozen["created_at"], utc=True)
                if created >= start:
                    self.store.put("grade", key, {
                        "status": "EXCLUDED", "outcome": "LATE_EXCLUDED",
                        "actual": None, "graded_at": now(),
                        "event_id": str(frozen.get("event_id", "")),
                        "note": "Saved at or after the recorded start; excluded from pregame accuracy and ROI."
                    }, immutable=True)
                    counts["late_excluded"] += 1
                    continue
                if start > pd.Timestamp.now(tz="UTC"):
                    counts["pending"] += 1
                    continue
                event_id = str(frozen["event_id"])
                # The immutable forecast direction is authoritative for both engines.
                direction = direction_for(result)
                if direction == "PASS":
                    self.store.put("grade", key, {"status": "EXCLUDED", "outcome": "PASS",
                        "actual": None, "graded_at": now(), "event_id": event_id,
                        "note": "Intentional model PASS."}, immutable=True)
                    prior = self.store.get("audit_error", key) or {}
                    self.store.put("audit_error", key, dict(prior, resolved=True, resolved_at=now()))
                    counts["passes"] += 1
                    continue
                player_id = str(result["player_id"])
                incident_key = event_id + ":" + player_id
                existing_incident = self.store.get("player_grade_error", incident_key) or {}
                if event_id not in summaries:
                    summaries[event_id] = self.e["saved_fetch"](
                        self.e["ESPN_BASE"] + "summary", {"event": event_id}, ttl_seconds=300)
                summary = summaries[event_id]
                if str(summary.get("header", {}).get("id")) != event_id:
                    raise ValueError("ESPN event ID does not match frozen event")
                columns = self.e["market_columns"](card)
                actual = completed_actual(summary, player_id, columns)
                verification = "exact_id"
                final = any(c.get("status", {}).get("type", {}).get("completed")
                            for c in summary.get("header", {}).get("competitions", []))
                if final and actual is None and missing_actual_reason(summary, player_id, columns).startswith(("Final game: exact player ID absent", "Final game: player listed Out, absent")):
                    from grading_v3 import roster_candidate
                    incident = self.store.get("player_grade_error", incident_key) or {}
                    if incident.get("state") == "identity_review":
                        identities[incident_key] = None
                    if incident_key not in identities:
                        try:
                            snapshot = frozen.get("snapshot") or frozen.get("grading_identity") or {}
                            roster = snapshot.get("verified_game_roster") or []
                            team_id = snapshot.get("verified_team_id")
                            # Frozen roster evidence is preferred; never fetch a current roster
                            # to infer membership in a historical game.
                            saved_roster = snapshot.get("roster") or {}
                            if not team_id:
                                team_id = (saved_roster.get("team") or {}).get("id")
                            if not roster and team_id and saved_roster.get("id"):
                                roster = [{"id": saved_roster["id"],
                                           "name": saved_roster.get("displayName"),
                                           "team_id": team_id}]
                            rows = []
                            for group in summary.get("boxscore", {}).get("players", []):
                                for section in group.get("statistics", []):
                                    for row in section.get("athletes", []):
                                        athlete = row.get("athlete") or {}
                                        rows.append({"id": athlete.get("id"), "name": athlete.get("displayName"),
                                                     "team_id": group.get("team", {}).get("id")})
                            identities[incident_key] = roster_candidate(card.get("Player"), team_id, roster, rows)
                        except IdentityReviewRequired:
                            identities[incident_key] = None
                    recovered = identities[incident_key]
                    if recovered is None:
                        snapshot = frozen.get("snapshot") or frozen.get("grading_identity") or {}
                        team_id = str(snapshot.get("verified_team_id") or "")
                        roster = snapshot.get("verified_game_roster") or []
                        competition = (summary.get("header", {}).get("competitions") or [{}])[0]
                        groups = summary.get("boxscore", {}).get("players", [])
                        competitors = {str(c.get("team", {}).get("id")) for c in competition.get("competitors", [])}
                        populated = {str(g.get("team", {}).get("id")) for g in groups
                            if any(sec.get("labels") and any(row.get("stats") and len(row["stats"]) == len(sec["labels"])
                                for row in sec.get("athletes", [])) for sec in g.get("statistics", []))}
                        absent = not any(str(row.get("athlete", {}).get("id")) == player_id
                            for g in groups for sec in g.get("statistics", []) for row in sec.get("athletes", []))
                        verified = bool(team_id and team_id in competitors and
                            str(snapshot.get("verified_event_id") or "") == event_id and
                            any(str(r.get("id")) == player_id and str(r.get("team_id")) == team_id for r in roster))
                        complete = len(competitors) == 2 and competitors <= populated and len(summary.get("header", {}).get("competitions", [])) == 1
                        if absent and complete:
                            if verified:
                                actual = {"status": "DNP", "actual": None}
                                verification = "verified_missing_player_fallback"
                            else:
                                self.store.put("grade", key, {"status": "EXCLUDED",
                                    "outcome": "EXCLUDED_INSUFFICIENT_EVIDENCE", "actual": None,
                                    "event_id": event_id, "graded_at": now(),
                                    "note": "Final populated boxscore; player absent; frozen identity not verified."}, immutable=True)
                                counts["identity_review"] += 1
                                continue
                        else:
                            affected = set(incident.get("forecast_ids", []))
                            affected.add(key)
                            self.store.put("player_grade_error", incident_key, dict(incident,
                                event_id=event_id, player_id=player_id, state="identity_review",
                                reason="missing_or_unverified_game_roster_identity",
                                forecast_ids=sorted(affected), affected_count=len(affected),
                                first_seen=incident.get("first_seen", now()), last_seen=now()))
                            counts["identity_review"] += int(not incident)
                            continue
                    else:
                        actual = completed_actual(summary, recovered, columns)
                        verification = "verified_roster_name"
                        player_id = recovered
                if actual is None:
                    # A final boxscore may still omit a player or unsupported market.
                    # Do not silently mark missing data as DNP or a loss.
                    completed = any(c.get("status", {}).get("type", {}).get("completed")
                                    for c in summary.get("header", {}).get("competitions", []))
                    if completed:
                        raise ValueError(missing_actual_reason(summary, result["player_id"], self.e["market_columns"](card)))
                    self.store.put('grade_run', 'pending:' + key,
                                   {'reason': 'not_final', 'checked_at': now()})
                    status = (summary.get('header', {}).get('competitions') or [{}])[0].get('status', {}).get('type', {})
                    bucket = event_pending.setdefault(event_id, {'state': str(status.get('state', 'unknown')), 'name': str(status.get('name', 'unknown')), 'pending': 0})
                    bucket['pending'] += 1
                    counts["pending"] += 1
                    continue
                weights = self.e.get("fantasy_weights", lambda record: None)(card)
                if weights and actual.get("status") == "FINAL":
                    actual["actual"] = sum(actual["stats"][column] * weight
                                           for column, weight in weights.items())
                outcome = "DNP"
                if actual["status"] == "FINAL":
                    difference = actual["actual"] - float(card["Line"])
                    if abs(difference) < 1e-9:
                        outcome = "TIE"
                    else:
                        correct = (difference > 0) == (direction == "MORE")
                        outcome = "WIN" if correct else "LOSS"
                grade = dict(actual, outcome=outcome, graded_at=now(),
                             event_id=event_id, direction=direction, resolved_player_id=player_id,
                             identity_verification=verification,
                             note="Directional research grade; platform settlement and priced paper ROI are separate.")
                self.store.put("grade", key, grade, immutable=True)
                self.store.put("audit_error", key, {"resolved": True, "resolved_at": now()})
                counts["DNP" if outcome == "DNP" else "ties" if outcome == "TIE" else "graded"] += 1
            except Exception as error:
                counts["errors"] += 1
                # Log fixed categories only; never raw provider errors.
                diagnostic = "unexpected"
                if isinstance(error, ValueError):
                    message = str(error)
                    if message.startswith("Final game: exact player ID absent"):
                        diagnostic = "final_player_absent"
                    elif message == "ESPN event ID does not match frozen event":
                        diagnostic = "event_id_mismatch"
                    elif message == "Forecast has no valid MORE/LESS direction":
                        diagnostic = "invalid_direction"
                    else:
                        diagnostic = "other_value_error"
                elif isinstance(error, KeyError):
                    diagnostic = "missing_field"
                elif isinstance(error, TypeError):
                    diagnostic = "invalid_type"
                print(f"GRADING_ERROR forecast={key} type={type(error).__name__} category={diagnostic}", flush=True)
                prior = self.store.get("audit_error", key, {}) or {}
                attempts = int(prior.get("attempts", 0)) + 1
                # No raw exception strings: they can contain API URLs or secrets.
                reason = str(error) if isinstance(error, (ValueError, KeyError, TypeError)) else type(error).__name__
                if not isinstance(error, (ValueError, KeyError, TypeError)):
                    reason = "Unexpected " + type(error).__name__
                category, delay = retry_policy(error, attempts)
                permanent = delay is None
                self.store.put("audit_error", key, {
                    "verification_version": 3, "category": category,
                    "first_seen": prior.get("first_seen", now()),
                    "resolved": False, "type": type(error).__name__,
                    "reason": reason[:180], "attempts": attempts,
                    "last_attempt": now(),
                    "retry_after": None if permanent else (pd.Timestamp.now(tz="UTC") +
                                    pd.Timedelta(minutes=delay)).isoformat(),
                    "deferred_permanently": permanent,
                    "event_id": str(frozen.get("event_id", ""))[:32],
                    "player": str(frozen.get("card", {}).get("Player", ""))[:90],
                    "market": str(frozen.get("card", {}).get("Stat", ""))[:90],
                })
        print('GRADING_PENDING_EVENTS', json.dumps(event_pending, sort_keys=True), flush=True)
        return counts

    def record_paper_forecast(self, frozen):
        key = frozen["id"]

        if self.store.get(
            "paper_forecast",
            key,
        ) is not None:
            return

        result = frozen["result"]
        card = frozen["card"]

        record = {
            "forecast_id": key,
            "platform": card.get("Platform"),
            "created_at": now(),
            "direction": result["direction"],
            "priced": False,
            "policy": "model-paper-v1",
            "reason": (
                "No verified matching price captured "
                "at forecast time."
            ),
        }

        if (
            not result.get("selection_allowed", True)
            or result.get("tie")
        ):
            record["reason"] = (
                "Model side is not selectable on this tier, "
                "or projection equals the line."
            )

        elif card.get("Platform") == "prizepicks":
            record["reason"] = (
                "Single-pick unit benchmark only. "
                "PrizePicks entry ROI requires a frozen "
                "multi-pick entry and its payout rules."
            )

        elif (
            pd.Timestamp.now(tz="UTC")
            - pd.to_datetime(
                frozen["created_at"],
                utc=True,
            )
        ).total_seconds() > 60:
            record["reason"] = (
                "Original forecast is older; "
                "no new price is retrofitted to it."
            )

        else:
            try:
                if card.get("Platform") == "draftkings":
                    scan = pd.to_datetime(
                        frozen.get("odds_scan_at"),
                        utc=True,
                        errors="coerce",
                    )

                    created = pd.to_datetime(
                        frozen["created_at"],
                        utc=True,
                    )

                    if (
                        pd.isna(scan)
                        or not 0 <= (
                            created - scan
                        ).total_seconds() <= 1800
                    ):
                        raise ValueError(
                            "Odds snapshot was missing or "
                            "over 30 minutes old at freeze time."
                        )

                    market = result.get("market") or {}

                    price_field = (
                        "over_price"
                        if result["direction"] == "MORE"
                        else "under_price"
                    )

                    price = float(market[price_field])

                    if (
                        not math.isfinite(price)
                        or abs(price) < 100
                    ):
                        raise ValueError(
                            "Invalid American odds."
                        )

                    profit = (
                        price / 100
                        if price > 0
                        else 100 / abs(price)
                    )

                    record.update(
                        priced=True,
                        stake=1.0,
                        fees=0.0,
                        win_payout=1 + profit,
                        american_odds=price,
                        price_captured_at=frozen[
                            "odds_scan_at"
                        ],
                        reason=(
                            "Flat $1 hypothetical straight prop; "
                            "recorded sportsbook price, with "
                            "no-vig used only as separate context."
                        ),
                    )

                elif card.get("Platform") == "kalshi":
                    quote = result.get("kalshi") or {}

                    side = (
                        "yes"
                        if result["direction"] == "MORE"
                        else "no"
                    )

                    prices = [
                        row
                        for row in quote.get("quotes", [])
                        if str(
                            row.get("Contract", "")
                        ).lower() == side
                    ]

                    if len(prices) != 1:
                        raise ValueError(
                            "No unique matching contract ask."
                        )

                    stamp = pd.to_datetime(
                        quote["read_at"],
                        utc=True,
                    )

                    created = pd.to_datetime(
                        frozen["created_at"],
                        utc=True,
                    )

                    if not 0 <= (
                        created - stamp
                    ).total_seconds() <= 120:
                        raise ValueError(
                            "Contract quote is too old "
                            "for the paper entry."
                        )

                    price = float(
                        prices[0]["Ask ($ / contract)"]
                    )

                    fetch = self.e["kalshi_public"]

                    metadata = kalshi_fee_metadata(
                        fetch,
                        quote["ticker"],
                    )

                    estimate = fee_estimate(
                        price,
                        1,
                        metadata["multiplier"],
                        ".0001",
                    )

                    book = fetch(
                        "markets/"
                        + quote["ticker"]
                        + "/orderbook"
                    ).get("orderbook_fp", {})

                    opposite = (
                        "no"
                        if side == "yes"
                        else "yes"
                    )

                    depth = sum(
                        float(level[1])
                        for level in book.get(
                            opposite + "_dollars",
                            [],
                        )
                        if abs(
                            1 - float(level[0]) - price
                        ) < 1e-6
                    )

                    if depth < 1:
                        raise ValueError(
                            "One contract of displayed "
                            "liquidity could not be verified "
                            "at the ask."
                        )

                    start = pd.to_datetime(
                        card["Start (UTC)"],
                        utc=True,
                    )

                    if pd.Timestamp.now(tz="UTC") >= start:
                        raise ValueError(
                            "Game started before paper "
                            "entry pricing completed."
                        )

                    record.update(
                        priced=True,
                        stake=price,
                        fees=estimate["fee"],
                        contracts=1,
                        side=side,
                        ticker=quote["ticker"],
                        price_captured_at=quote["read_at"],
                        fee_metadata=metadata,
                        reason=(
                            "One hypothetical contract at "
                            "the captured ask, all-taker fee "
                            "estimate, direct-member rounding. "
                            "This assumes a fill; "
                            "no trade was placed."
                        ),
                    )

            except Exception as error:
                record["reason"] = str(error)

        self.store.put(
            "paper_forecast",
            key,
            record,
            immutable=True,
        )

    def model_roi_rows(self):
        grades = dict(self.store.items("grade"))
        prices = dict(self.store.items("paper_forecast"))
        rows = []

        for key, frozen in unique_forecasts(saved_forecast_records(self.store)):
            result = frozen["result"]
            card = frozen["card"]
            grade = grades.get(key, {})
            outcome = grade.get("outcome", "PENDING")

            eligible = (
                result.get("selection_allowed", True)
                and not result.get("tie", False)
            )

            benchmark_stake = (
                1.0
                if eligible and outcome in ("WIN", "LOSS")
                else 0.0
            )

            benchmark_profit = (
                (1.0 if outcome == "WIN" else -1.0)
                if benchmark_stake
                else 0.0
            )

            price = prices.get(key, {})
            settled = False
            payout = None

            cost = (
                float(price.get("stake", 0))
                + float(price.get("fees", 0))
                if price.get("priced")
                else None
            )

            note = price.get(
                "reason",
                "No entry price captured; "
                "unit benchmark is still available.",
            )

            if eligible and price.get("priced"):
                if (
                    card.get("Platform") == "draftkings"
                    and outcome != "PENDING"
                ):
                    if outcome == "WIN":
                        payout = price["win_payout"]
                    elif outcome == "LOSS":
                        payout = 0.0
                    else:
                        payout = cost

                    settled = True

                elif card.get("Platform") == "kalshi":
                    venue = self.store.get(
                        "paper_settlement",
                        key,
                    )

                    if venue:
                        payout = float(venue["payout"])
                        settled = True

                    elif (
                        pd.to_datetime(
                            card["Start (UTC)"],
                            utc=True,
                        )
                        <= pd.Timestamp.now(tz="UTC")
                    ):
                        try:
                            market = self.e[
                                "kalshi_public"
                            ](
                                "markets/" + price["ticker"]
                            ).get("market", {})

                            if (
                                market.get("ticker")
                                == price["ticker"]
                                and market.get("status")
                                == "finalized"
                            ):
                                if (
                                    "settlement_value_dollars"
                                    in market
                                ):
                                    value = float(
                                        market[
                                            "settlement_value_dollars"
                                        ]
                                    )
                                elif market.get("result") == "yes":
                                    value = 1.0
                                elif market.get("result") == "no":
                                    value = 0.0
                                else:
                                    value = float("nan")

                                notional = float(
                                    market.get(
                                        "notional_value_dollars",
                                        "1",
                                    )
                                )

                                if (
                                    math.isfinite(value)
                                    and 0 <= value <= 1
                                    and notional == 1
                                ):
                                    unit_payout = (
                                        value
                                        if price["side"] == "yes"
                                        else 1 - value
                                    )

                                    payout = (
                                        price["contracts"]
                                        * unit_payout
                                    )
                                    settled = True

                                    self.store.put(
                                        "paper_settlement",
                                        key,
                                        {
                                            "payout": payout,
                                            "settlement_value_dollars": value,
                                            "recorded_at": now(),
                                            "venue_settlement_ts": market.get(
                                                "settlement_ts"
                                            ),
                                        },
                                        immutable=True,
                                    )

                        except Exception:
                            pass

            rows.append({
                "Forecast ID": key,
                "Player": card["Player"],
                "Platform": card["Platform"],
                "Stat": card["Stat"],
                "Line": card["Line"],
                "Model side": result["direction"],
                "Result": outcome,
                "Benchmark stake (units)": benchmark_stake,
                "Benchmark profit (units)": benchmark_profit,
                "Priced paper cost ($)": cost,
                "Priced paper payout ($)": payout,
                "Priced paper profit ($)": (
                    payout - cost
                    if settled
                    else None
                ),
                "Paper settled": settled,
                "Policy / missing price": note,
            })

        return rows
    def probability_calibration(self):
        grades = dict(self.store.items("grade"))
        buckets = {}

        for key, frozen in unique_forecasts(saved_forecast_records(self.store)):
            card = frozen["card"]
            result = frozen["result"]

            if (
                card.get("Platform") != "prizepicks"
                or not result.get("selection_allowed", True)
                or result.get("tie")
            ):
                continue

            probability = result.get(
                "estimated_hit_probability"
            )

            if (
                probability is None
                or not math.isfinite(float(probability))
                or not 0 <= float(probability) <= 1
            ):
                continue

            created = pd.to_datetime(
                frozen["created_at"],
                utc=True,
            )
            start = pd.to_datetime(
                card["Start (UTC)"],
                utc=True,
            )

            if created >= start:
                continue

            tier = card.get("Line Type", "Unverified")

            if tier == "Standard":
                tier = "Regular"
            elif tier not in ("Goblin", "Demon"):
                tier = "Unverified"

            decile = min(
                9,
                int(float(probability) * 10),
            )

            bucket = buckets.setdefault(
                (tier, decile),
                {
                    "probabilities": [],
                    "settled_probabilities": [],
                    "wins": 0,
                    "losses": 0,
                    "ties": 0,
                    "dnp": 0,
                    "pending": 0,
                },
            )

            bucket["probabilities"].append(
                float(probability)
            )

            outcome = grades.get(
                key,
                {},
            ).get("outcome", "PENDING")

            field = {
                "WIN": "wins",
                "LOSS": "losses",
                "TIE": "ties",
                "DNP": "dnp",
            }.get(outcome, "pending")

            bucket[field] += 1

            if outcome in ("WIN", "LOSS"):
                bucket["settled_probabilities"].append(
                    float(probability)
                )

        output = []

        for (tier, decile), data in sorted(buckets.items()):
            count = data["wins"] + data["losses"]

            expected = (
                sum(data["settled_probabilities"]) / count
                if count
                else None
            )

            actual = (
                data["wins"] / count
                if count
                else None
            )

            if count:
                z = 1.96
                denominator = 1 + z * z / count

                center = (
                    actual + z * z / (2 * count)
                ) / denominator

                half = (
                    z
                    * math.sqrt(
                        actual * (1 - actual) / count
                        + z * z / (4 * count * count)
                    )
                    / denominator
                )

                interval = (
                    f"{max(0, center - half):.1%}"
                    f"–{min(1, center + half):.1%}"
                )
            else:
                interval = "Awaiting finals"

            label = (
                f"{decile * 10}–{decile * 10 + 9}%"
                if decile < 9
                else "90–100%"
            )

            output.append({
                "Tier": tier,
                "Predicted bucket": label,
                "Forecasts": len(data["probabilities"]),
                "Decided": count,
                "Hits": data["wins"],
                "Misses": data["losses"],
                "Average predicted (decided)": (
                    f"{expected:.1%}"
                    if expected is not None
                    else "—"
                ),
                "Actual hit rate": (
                    f"{actual:.1%}"
                    if actual is not None
                    else "Awaiting finals"
                ),
                "Actual 95% interval": interval,
                "Ties": data["ties"],
                "DNP": data["dnp"],
                "Pending": data["pending"],
            })

        return output

    def research_rows(self, across_platforms=False, *, day=None):
        rows = []

        reader=getattr(self.store,"research_forecast_items",None)
        records=(reader(day=day) if day is not None else reader()) if callable(reader) else saved_forecast_records(self.store)
        records = unique_forecasts(records, across_platforms=across_platforms)
        grades = (self.store.items_by_keys('grade', [key for key, _ in records]) if day is not None
                  else dict(self.store.items('grade')))
        for key, frozen in records:
            grade = grades.get(key)
            card = frozen["card"]
            result = frozen["result"]
            start=utc_timestamp(card.get("Start (UTC)"))

            rows.append({
                "ID": key,
                "Line type": card.get("Line Type") or card.get("Line type") or "Unverified",
                "Stat columns": self.e["market_columns"](card),
                "Period": card.get("Period","fullgame"),
                "Selectable": result.get("selection_allowed") is not False and result.get("direction") in ("MORE","LESS") and not result.get("tie") and (result.get("direction") in card["Available Sides"] if isinstance(card.get("Available Sides"), (list, tuple)) else str(card.get("Line Type") or card.get("Line type") or "").lower() in ("standard", "regular")),
                "Grade status": (grade or {}).get("status"),
                "Start (UTC)": card.get("Start (UTC)"),
                "Player": card["Player"],
                "Platform": card["Platform"],
                "Stat": card["Stat"],
                "Line": card["Line"],
                "Pick": result["direction"],
                "Forecast model": result.get("forecast_model"),
                "Analytical forecast": result.get("analytical_forecast"),
                "Projection": result["projection"],
                "Estimated hit probability": __import__("probability_calibration").display_probability(result),
                "Raw hit probability": __import__("probability_calibration").raw_probability(result),
                "Market": result.get("market"),
                "Available sides": card.get("Available Sides"),
                "Actual": (
                    grade.get("actual")
                    if grade
                    else None
                ),
                "Outcome": (
                    grade.get("outcome")
                    if grade
                    else "PENDING"
                ),
                "Created (UTC)": frozen["created_at"],
                "Event": frozen["event_id"],
                "Game date": start.tz_convert("America/Los_Angeles").strftime("%Y-%m-%d") if pd.notna(start) else "Unknown",
            })

        return rows

    def learn(self):
        groups = {}
        seen = set()
        grades = dict(self.store.items("grade"))
        reviews = self.store.items("model_review")

        learning_forecasts = unique_forecasts(saved_forecast_records(self.store))
        from pick_reliability import learn as learn_pick_reliability, selectable_learning_record
        reliability_model, reliability_report = learn_pick_reliability(learning_forecasts, grades)
        reliability_report['evaluated_at'] = now()
        self.store.put('pick_reliability_model', 'latest', reliability_model)
        self.store.put('pick_reliability_evaluation', 'latest', reliability_report)
        if reliability_report.get('last_graded_date'):
            self.store.put('pick_reliability_evaluation', reliability_report['last_graded_date'], reliability_report)

        for key, frozen in learning_forecasts:
            result = frozen["result"]
            card = frozen["card"]
            grade = grades.get(key)

            if not selectable_learning_record(card,result):
                continue

            if (
                not grade
                or grade.get("status") != "FINAL"
                or grade.get("outcome") == "TIE"
            ):
                continue

            group = result.get("stat_group")

            if (
                not group
                or result.get("baseline") is None
            ):
                continue

            dedup = (
                frozen["event_id"],
                result["player_id"],
                group,
                float(card["Line"]),
            )

            if dedup in seen:
                continue

            seen.add(dedup)

            groups.setdefault(group, []).append({
                "start": card["Start (UTC)"],
                "created": frozen["created_at"],
                "event": frozen["event_id"],
                "player": str(result["player_id"]),
                "baseline": result["baseline"],
                "adjusted": result["matchup_projection"],
                "line": float(card["Line"]),
                "actual": grade["actual"],
            })

        reports = []

        for group, rows in groups.items():
            frame = pd.DataFrame(rows).sort_values(
                "start"
            )

            frame["day"] = pd.to_datetime(
                frame["start"],
                utc=True,
                format="ISO8601",
            ).dt.tz_convert("America/Los_Angeles").dt.strftime("%Y-%m-%d")

            days = sorted(frame["day"].unique())
            from daily_learning import evaluate_daily
            tuning_enabled=self.store.get('model_training','alpha_tuning_enabled',False) is True
            daily=(evaluate_daily(frame,float((self.store.get('model',group) or {}).get('alpha',1.0))) if tuning_enabled else
                   {'status':'alpha_tuning_paused','activation':'unchanged','examples':len(frame),'graded_dates':len(days),
                    'method':'Collect frozen examples only; tuning paused pending predictive-feature validation.'})
            daily.update(stat=group,evaluated_at=now())
            self.store.put('model_daily_evaluation',group+':'+str(days[-1]),daily)
            if not tuning_enabled:
                reports.append({'stat':group,'status':'Alpha tuning paused pending predictive-feature validation','samples':len(frame),'daily_evaluation':daily})
                continue

            if (
                len(frame) < 120
                or frame["event"].nunique() < 25
                or len(days) < 12
            ):
                reports.append({
                    "stat": group,
                    "status": (
                        "Daily candidate evaluated; collecting dates for activation review"
                    ),
                    "samples": len(frame),
                    "daily_evaluation": daily,
                })
                continue

            split = days[
                max(1, int(len(days) * 0.75))
            ]

            previous = [
                review["holdout_end"]
                for _, review in reviews
                if review.get("stat") == group
            ]

            if previous:
                fresh_days = [
                    day
                    for day in days
                    if day > max(previous)
                ]

                if len(fresh_days) < 4:
                    continue

                split = fresh_days[0]

            train = frame[frame["day"] < split]
            test = frame[frame["day"] >= split]

            if (
                len(train) < 80
                or len(test) < 30
                or test["event"].nunique() < 8
            ):
                continue

            def accuracy(data, alpha):
                prediction = (
                    data["baseline"]
                    + alpha * (
                        data["adjusted"]
                        - data["baseline"]
                    )
                )

                correct = (
                    (prediction > data["line"])
                    == (data["actual"] > data["line"])
                )

                return float(correct.mean())

            def mae(data, alpha):
                prediction = (
                    data["baseline"]
                    + alpha * (
                        data["adjusted"]
                        - data["baseline"]
                    )
                )

                return float(
                    abs(
                        prediction - data["actual"]
                    ).mean()
                )

            candidate = max(
                [0, 0.25, 0.5, 0.75, 1, 1.25, 1.5],
                key=lambda alpha: (
                    accuracy(train, alpha),
                    -mae(train, alpha),
                ),
            )

            incumbent = self.store.get(
                "model",
                group,
                {"alpha": 1.0},
            )

            review_key = group + ":" + str(days[-1])

            if self.store.get(
                "model_review",
                review_key,
            ):
                continue

            score = accuracy(test, candidate)

            incumbent_score = accuracy(
                test,
                float(incumbent["alpha"]),
            )

            baseline_score = accuracy(test, 0)

            reference = max(
                incumbent_score,
                baseline_score,
            )

            promote = (
                score >= incumbent_score + 0.01
                and score >= baseline_score
            )

            report = {
                "stat": group,
                "alpha": candidate,
                "train_samples": len(train),
                "holdout_samples": len(test),
                "holdout_start": split,
                "holdout_end": days[-1],
                "accuracy": score,
                "reference_accuracy": reference,
                "promoted": promote,
                "reviewed_at": now(),
                "method": (
                    "Chronological date-grouped holdout; "
                    "directional accuracy first, "
                    "numeric error tie-break."
                ),
            }

            if promote:
                digest = hashlib.sha256(
                    encode(report).encode()
                ).hexdigest()[:12]

                model = dict(
                    report,
                    version="learned-" + digest,
                )

                self.store.put(
                    "model",
                    group,
                    model,
                )

            self.store.put(
                "model_review",
                review_key,
                report,
                immutable=True,
            )

            reports.append(report)

        return reports

    def settle_kalshi_tickets(self):
        count = 0

        for key, ticket in self.store.items("ticket"):
            if (
                ticket.get("status") != "OPEN"
                or ticket.get("settlement_method")
                != "kalshi_public_final"
            ):
                continue

            try:
                market = self.e["kalshi_public"](
                    "markets/" + ticket["ticker"]
                ).get("market", {})

                if (
                    market.get("ticker") != ticket["ticker"]
                    or market.get("status") != "finalized"
                ):
                    continue

                if "settlement_value_dollars" in market:
                    yes_value = float(
                        market["settlement_value_dollars"]
                    )
                elif market.get("result") in ("yes", "no"):
                    yes_value = (
                        1.0
                        if market["result"] == "yes"
                        else 0.0
                    )
                else:
                    continue

                if (
                    not math.isfinite(yes_value)
                    or not 0 <= yes_value <= 1
                ):
                    continue

                notional = float(
                    market.get(
                        "notional_value_dollars",
                        "1",
                    )
                )

                if notional != 1:
                    continue

                unit = (
                    yes_value
                    if ticket["side"] == "yes"
                    else 1 - yes_value
                )

                payout = (
                    float(ticket["contracts"])
                    * unit
                )

                value = save_ticket(
                    self.store,
                    {
                        "id": key,
                        "payout": payout,
                    },
                    settle=True,
                )

                value["settlement_source"] = (
                    "Kalshi finalized public contract"
                )

                value["settlement_value_dollars"] = (
                    yes_value
                )

                value["venue_settlement_ts"] = market.get(
                    "settlement_ts"
                )

                self.store.put(
                    "ticket",
                    key,
                    value,
                )

                count += 1

            except Exception:
                continue

        return count

    def maintenance(self, interactive=False):
        previous = self.store.get("maintenance", "last") or {}
        recovery = bool(previous.get("derived_pending"))
        # Persist recovery intent before grading so interrupted passes are retried.
        self.store.put("maintenance", "last", dict(previous, derived_pending=True))
        count = self.grade(
            limit=1000000,
            time_budget=15 if interactive else 480,
        )

        changed = any(count.get(k, 0) for k in
                      ("graded", "DNP", "ties", "passes", "late_excluded"))
        # Freeze existing learned calibration; grading must not retrain or rebuild ROI.
        reports = previous.get("learning", [])
        if changed or recovery:
            combo_report = update_combos(self.store, generate=False)
        else:
            combo_report = previous.get("combos", {})
        settled_tickets = self.settle_kalshi_tickets()

        status = {
            "run_at": now(),
            "grading": count,
            "derived_pending": False,
            "learning": reports,
            "combos": combo_report,
            "kalshi_tickets_settled": settled_tickets,
        }

        self.store.put(
            "maintenance",
            "last",
            status,
        )

        return status


def ticket_profit(ticket):
    if ticket.get("status") != "SETTLED":
        return None

    return (
        float(ticket["payout"])
        - float(ticket["stake"])
        - float(ticket.get("fees", 0))
    )


def save_ticket(store, ticket, settle=False):
    key = str(ticket.get("id", "")).strip()

    if not key or len(key) > 150:
        raise ValueError(
            "Enter a unique ticket or fill ID."
        )

    for field in ("stake", "fees", "payout"):
        value = float(ticket.get(field, 0))

        if (
            not math.isfinite(value)
            or value < 0
        ):
            raise ValueError(
                "Cash amounts must be finite "
                "and nonnegative."
            )

    existing = store.get("ticket", key)

    if settle:
        if existing is None:
            raise ValueError("Ticket not found.")

        ticket = dict(
            existing,
            payout=float(ticket["payout"]),
            status="SETTLED",
            settled_at=now(),
        )

    else:
        if existing:
            raise ValueError(
                "That ticket ID already exists."
            )

        if float(ticket["stake"]) <= 0:
            raise ValueError(
                "Stake must be positive."
            )

        ticket = dict(
            ticket,
            status="OPEN",
            payout=0,
            created_at=now(),
        )

    store.put("ticket", key, ticket)
    return ticket


def utc_timestamp(value):
    """Fast scalar timestamp parsing for saved rows; invalid values stay missing."""
    try:
        stamp = pd.Timestamp(value)
        if pd.isna(stamp):
            return pd.NaT
        return stamp.tz_localize('UTC') if stamp.tzinfo is None else stamp.tz_convert('UTC')
    except (TypeError, ValueError, OverflowError):
        return pd.NaT


def market_signature(card, event_id=None, across_platforms=False):
    """Stable market identity; scan IDs and tier-label corrections are metadata."""
    import re
    import unicodedata
    def clean(value):
        value = unicodedata.normalize('NFKD', str(value or ''))
        return re.sub(r'[^a-z0-9]', '', value.encode('ascii', 'ignore').decode().lower())
    player = str(card.get('Player') or '')
    if ',' in player:
        last, first = player.split(',', 1)
        player = first + ' ' + last
    start = utc_timestamp(card.get('Start (UTC)'))
    teams=str(card.get('Game') or '').split(' vs ')
    game = '|'.join(sorted(clean(team) for team in teams)) if len(teams)==2 else clean(card.get('Game'))
    # Refuse to merge unknown events or unknown players on weak metadata.
    if not player or (not event_id and (not game or pd.isna(start))):
        return ('unverified', identity(card))
    try:
        line = Decimal(str(card['Line'])).normalize()
        if not line.is_finite():
            raise ValueError('Invalid line')
        columns = tuple(sorted(market_columns(card) or ()))
    except (ValueError, TypeError, KeyError, ArithmeticError):
        return ('unverified', identity(card))
    if not columns:
        return ('unverified', identity(card))
    scoring = tuple(sorted((fantasy_weights(card) or {}).items()))
    event = ('espn', str(event_id)) if event_id else ('fixture', game, start.isoformat())
    return (event, clean(player), columns, scoring, clean(card.get('Period') or 'fullgame'),
            str(line), '' if across_platforms else clean(card.get('Platform')))


def unique_forecasts(records, across_platforms=False):
    """Earliest original forecast wins; source records remain untouched."""
    def created(item):
        stamp = utc_timestamp(item[1].get('created_at'))
        return (pd.isna(stamp), stamp.value if pd.notna(stamp) else 0, str(item[0]))
    kept = {}
    for key, frozen in sorted(records, key=created):
        signature = market_signature(frozen.get('card') or {}, frozen.get('event_id'), across_platforms)
        kept.setdefault(signature, (key, frozen))
    return list(kept.values())


def forecast_index(records):
    # Retain original IDs, plus a narrowly bounded fixture lookup for providers
    # that reverse team order or report tipoff a few minutes apart.
    class ForecastLookup(dict):
        pass
    lookup = ForecastLookup(records)
    earliest = {}
    candidates = {}
    for key, frozen in unique_forecasts(records):
        signature=market_signature(frozen['card'])
        earliest.setdefault(signature,frozen)
        if signature[0][0]=='fixture' and frozen.get('event_id'):
            group=(('fixture_candidates',signature[0][1]),)+signature[1:]
            candidates.setdefault(group,[]).append(frozen)
    lookup.update(earliest)
    lookup.fixture_candidates=candidates
    return lookup


def saved_prediction(index, card):
    signature=market_signature(card)
    exact=index.get(signature)
    if exact:
        return exact
    direct=index.get(identity(card))
    if direct and market_signature(direct.get('card') or {})==signature:
        return direct
    if signature[0][0]!='fixture':
        return None
    start=utc_timestamp(card.get('Start (UTC)'))
    group=(('fixture_candidates',signature[0][1]),)+signature[1:]
    matches=[]
    for frozen in getattr(index,'fixture_candidates',{}).get(group,[]):
        original=utc_timestamp((frozen.get('card') or {}).get('Start (UTC)'))
        created=utc_timestamp(frozen.get('created_at'))
        if (pd.notna(start) and pd.notna(original) and pd.notna(created)
                and abs((original-start).total_seconds())<=900
                and created<min(start,original)):
            matches.append(frozen)
    # Never choose between ambiguous events, or use a post-tipoff prediction.
    if len({str(f.get('event_id')) for f in matches})!=1:
        return None
    return min(matches,key=lambda f:utc_timestamp(f['created_at']))


class TursoStore(Store):
    """Remote libSQL store, retaining the same immutable records and backup format."""
    def __init__(self, url, token):
        from urllib.parse import urlparse
        parsed = urlparse(str(url).strip().replace('libsql://', 'https://', 1))
        if parsed.scheme != 'https' or not parsed.hostname or not parsed.hostname.endswith('.turso.io') or parsed.username or parsed.password or parsed.query:
            raise ValueError('Invalid Turso database URL')
        if not token:
            raise ValueError('Turso authentication token missing')
        self.endpoint = 'https://' + parsed.netloc + '/v2/pipeline'
        self.token = str(token).strip()
        self.http = requests.Session()
        self.remote = True
        self._read_cache = None
        try:
            st.session_state.pop('_turso_read_cache_v1',None)
            self._read_cache = st.session_state.setdefault('_turso_read_cache_v2', {})
        except Exception:
            pass
        self.query('CREATE TABLE IF NOT EXISTS sports_records (namespace TEXT NOT NULL, key TEXT NOT NULL, payload TEXT NOT NULL, updated TEXT NOT NULL, PRIMARY KEY(namespace,key))')

    def restore(self, value):
        # Validate every record before the first POST; original records always win.
        validator=OfflineSessionStore.__new__(OfflineSessionStore)
        validator.records={}
        checked=validator.restore(value)
        requests_batch=[];batch_bytes=0
        def flush(batch):
            if not batch:return
            try:
                response=self.http.post(self.endpoint,headers={'Authorization':'Bearer '+self.token},
                    json={'requests':batch+[{'type':'close'}]},timeout=30)
                if response.status_code!=200:raise RuntimeError('Restore request rejected.')
                results=response.json().get('results') or []
                if len(results)<len(batch):raise RuntimeError('Incomplete restore response.')
                for item in results[:len(batch)]:
                    if item.get('type')!='ok' or item.get('response',{}).get('type')!='execute':
                        raise RuntimeError('Restore statement rejected.')
            except Exception:
                raise RuntimeError('Restore interrupted. Some rows may already be restored; retrying safely preserves existing records.') from None
            finally:
                cache=getattr(self,'_read_cache',None)
                if isinstance(cache,dict):cache.clear()
        for (namespace,key),payload in validator.records.items():
            values=(namespace,key,encode(payload),now())
            request={'type':'execute','stmt':{'sql':'INSERT INTO sports_records VALUES (?,?,?,?) ON CONFLICT(namespace,key) DO NOTHING',
                'args':[{'type':'text','value':value} for value in values],'want_rows':False}}
            size=len(json.dumps(request).encode('utf-8'))
            if requests_batch and (len(requests_batch)>=50 or batch_bytes+size>1000000):
                flush(requests_batch);requests_batch=[];batch_bytes=0
            requests_batch.append(request);batch_bytes+=size
        flush(requests_batch)
        return checked

    def query(self, sql, values=(), fetch=False):
        def argument(value):
            if value is None: return {'type': 'null'}
            if isinstance(value, int): return {'type': 'integer', 'value': str(value)}
            if isinstance(value, float): return {'type': 'float', 'value': value}
            return {'type': 'text', 'value': str(value)}
        try:
            response = getattr(self, 'http', requests).post(self.endpoint, headers={'Authorization': 'Bearer ' + self.token},
                json={'requests': [{'type': 'execute', 'stmt': {'sql': sql, 'args': [argument(v) for v in values], 'want_rows': fetch}}, {'type': 'close'}]}, timeout=30)
            if response.status_code != 200:
                raise RuntimeError(f'Turso returned HTTP {response.status_code}. Check the database token and its permissions.' )
            item = response.json()['results'][0]
            if item.get('type') != 'ok' or item.get('response', {}).get('type') != 'execute':
                raise RuntimeError('Turso rejected the database statement. Confirm the token has read and write permission.')
            rows = item['response']['result'].get('rows', [])
            return [[cell.get('value') for cell in row] for row in rows] if fetch else None
        except RuntimeError as error:
            if str(error).startswith(('Turso returned HTTP ', 'Turso rejected the database statement.')):
                raise
            raise RuntimeError('Turso connection failed. Saved remote records are unchanged.') from None
        except requests.Timeout:
            raise RuntimeError('Turso connection timed out. Saved remote records are unchanged.') from None
        except Exception:
            raise RuntimeError('Turso connection or response failed. Check the database URL. Saved remote records are unchanged.') from None


def preparation_rows(rows):
    unique = {}
    for card in rows:
        if str(card.get('Platform','')).lower()=='draftkings':continue
        if card.get('Decoded') and today_pregame(card.get('Start (UTC)')) and market_columns(card):
            unique.setdefault(market_signature(card), card)
    return list(unique.values())


def calculation_failure_details(error):
    """Keep known app errors and code location; never save arbitrary URLs/keys."""
    import traceback
    known = {
        'No unique ESPN fixture matches the teams and start time.',
        'Matchup team identities are unavailable.',
        'Player does not uniquely match a current matchup roster.',
        'Player is listed out or suspended; no playable projection.',
        'Fixture is no longer pregame.',
        'Fixture is no longer pregame; no new record saved.',
        'New projections require a future fixture start time.',
        'Choose the current season for a pregame projection.',
        "This market's scoring is not mapped yet.",
        'A verified positive prop line is required.',
        'At least 3 current-season appearances are needed.',
        'MC V1 requires complete pregame history and a valid pace.',
        'Fixture started before the forecast could be saved.',
        'No regular-season appearances returned for these two seasons.',
        'ESPN game-log fields are missing. No averages were substituted.',
        'ESPN returned a game without matchup metadata.',
        'Incomplete player game-log row.',
        'Unknown home/away marker.',
        'Depth-chart team did not match.',
        'Depth-chart season did not match.',
    }
    for field in ('prop line', 'projection', 'line', 'gap', 'minutes'):
        known.add('Missing or invalid ' + field + '; forecast not saved.')
    message = str(error)
    reason = message if isinstance(error, ValueError) and message in known else (
        type(error).__name__ + ': calculation failed; code location recorded for diagnosis.')
    frames = traceback.extract_tb(error.__traceback__) if error.__traceback__ else []
    local = [frame for frame in frames if frame.filename.endswith('app.py')]
    frame = local[-1] if local else None
    return {'reason': reason, 'error_type': type(error).__name__,
            'location': (frame.name + ':' + str(frame.lineno)) if frame else 'Unavailable'}


def prepare_saved_board(wf, board, budget_seconds=20, max_picks=6, clock=time.monotonic):
    """Saved-data calculation; None budgets drain the board without timed handoffs."""
    import copy
    board = board if isinstance(board, dict) else {}
    rows = preparation_rows(board.get('v4_rows') or [])
    snapshot = saved_forecast_records(wf.store)
    index = forecast_index(snapshot)
    previous_snapshot = getattr(wf, '_preparation_existing', None)
    wf._preparation_existing = list(snapshot)
    previous_event_index=getattr(wf,'_preparation_event_index',None)
    wf._preparation_event_index={}
    for _,frozen in unique_forecasts(snapshot):
        wf._preparation_event_index.setdefault(market_signature(frozen['card'],frozen.get('event_id')),frozen)
    states = dict(wf.store.items('calculation_status'))
    # Warm small namespaces once, including absent keys, instead of a remote
    # lookup for every new forecast or every prop with the initial model.
    wf.store.items('paper_forecast')
    wf.store.items('model')
    began = clock()
    last_progress=began
    ready_count=sum(bool(saved_prediction(index,c)) for c in rows)
    initial_ready=ready_count
    unavailable_keys={identity(c) for c in rows if not saved_prediction(index,c) and (states.get(identity(c)) or {}).get('Status')=='Unavailable'}
    report = {'run_at': now(), 'state': 'running', 'total': len(rows),
              'ready': ready_count,
              'slate_day':slate_day(),'unavailable':len(unavailable_keys),
              'attempted': 0, 'source_scan_at': board.get('v4_scan_at')}
    wf.store.put('preparation', 'last', report)
    # Work on an isolated environment mapping; do not patch process-wide globals.
    engine = wf.e
    wf.e = dict(engine)
    # CLI workers have no browser session. Price context must come from the
    # exact saved board being prepared, rather than an empty session_state.
    if 'engine_no_vig' in engine:
        wf.e['engine_no_vig'] = lambda card: engine['engine_no_vig'](card, board.get('v4_rows') or [])
    from injury_news import read_posts
    previous_news = getattr(wf, "_news_posts", None)
    wf._news_posts = read_posts(wf.store)
    original_player, original_event = wf.player, wf.event_for
    original_availability = getattr(wf, 'availability', None)
    player_cache, event_cache, history_cache, availability_cache, shared_cache = {}, {}, {}, {}, {}
    def reuse(cache, key, call):
        if key not in cache:
            try:
                cache[key] = (True, call())
            except Exception as error:
                cache[key] = (False, error)
        ok, value = cache[key]
        if not ok:
            raise value
        return copy.deepcopy(value)
    wf.player = lambda c: reuse(player_cache, (c.get('Game'), c.get('Player')), lambda: original_player(c))
    wf.event_for = lambda c: reuse(event_cache, (c.get('Game'), c.get('Start (UTC)')), lambda: original_event(c))
    if original_availability is not None:
        wf.availability = lambda *args: reuse(availability_cache, (int(clock() // 60), args), lambda: original_availability(*args))
    for name in ('load_team_advanced', 'load_position_defense', 'engine_position', 'engine_game_context'):
        if name in engine:
            function = engine[name]
            wf.e[name] = lambda *args, _fn=function, _name=name: reuse(
                shared_cache, (_name, encode(args)), lambda: _fn(*args))
    history = engine['fetch_player_history']
    wf.e['fetch_player_history'] = lambda *args: reuse(history_cache, args, lambda: history(*args))
    repeated_failures={}
    player_wide_failures={'Player is listed out or suspended; no playable projection.',
        'At least 3 current-season appearances are needed.'}
    try:
        for card in sorted(rows, key=lambda c: (str(c.get('Start (UTC)')),str(c.get('Player')))):
            key = identity(card)
            if saved_prediction(index, card):
                continue
            if (states.get(key) or {}).get('Status') == 'Unavailable':
                continue
            retry = pd.to_datetime((states.get(key) or {}).get('retry_at'), utc=True, errors='coerce')
            if pd.notna(retry) and retry > pd.Timestamp.now(tz='UTC'):
                continue
            if ((budget_seconds is not None and clock() - began >= budget_seconds)
                    or (max_picks is not None and report['attempted'] >= max_picks)):
                break
            if not today_pregame(card.get('Start (UTC)')):
                continue
            state = {'Status': 'Calculating', 'updated_at': now(), 'Player': card.get('Player')}
            report['current'] = str(card.get('Player')) + ' · ' + str(card.get('Stat'))
            if report['attempted']==0 or clock()-last_progress>=3:
                wf.store.put('preparation','last',report)
                last_progress=clock()
            player_key=(str(card.get('Game')),str(card.get('Start (UTC)')),str(card.get('Player')))
            try:
                prior_failure=repeated_failures.get(player_key)
                if prior_failure and (prior_failure[0]=='At least 3 current-season appearances are needed.' or clock()-prior_failure[1]<60):
                    raise ValueError(prior_failure[0])
                if prior_failure:
                    repeated_failures.pop(player_key,None)
                    prior_failure=None
                frozen = wf.calculate(card, engine['current_season']())
                index[key] = index[market_signature(card)] = frozen
                wf._preparation_existing.append((frozen['id'], frozen))
                state = {'Status': 'Ready', 'updated_at': now()}
                ready_count+=1
                unavailable_keys.discard(key)
            except Exception as error:
                details = calculation_failure_details(error)
                if isinstance(error,ValueError) and str(error) in player_wide_failures and not prior_failure:
                    repeated_failures[player_key]=(str(error),clock())
                unavailable_keys.add(key)
                print('SPORTS_LAB_PREP_ERROR', str(card.get('Player')), details['reason'], details['location'], flush=True)
                state = {'Status': 'Unavailable', **details,
                         'Player': card.get('Player'), 'Stat': card.get('Stat'),
                         'Platform': card.get('Platform'),
                         'updated_at': now(), 'excluded_from_board': True}
            states[key] = state
            wf.store.put('calculation_status', key, state)
            report['attempted'] += 1
            if report['attempted']==1 or report['attempted'] % 5 == 0 or clock()-last_progress>=3:
                report['ready'] = ready_count
                report['unavailable']=len(unavailable_keys)
                report['pending']=len(rows)-report['ready']-report['unavailable']
                report['updated_at']=now()
                wf.store.put('preparation', 'last', report)
                last_progress=clock()
    finally:
        wf._news_posts = previous_news
        wf.player, wf.event_for, wf.e = original_player, original_event, engine
        if original_availability is not None:
            wf.availability = original_availability
        wf._preparation_existing = previous_snapshot
        wf._preparation_event_index=previous_event_index
    # Failed calculations leave the active board instead of waiting for retries.
    # Archive source rows and reasons; original forecasts and grades are untouched.
    removed={identity(c):c for c in rows if not saved_prediction(index,c)
             and (states.get(identity(c)) or {}).get('Status')=='Unavailable'}
    report['excluded_unavailable']=len(removed)
    if removed:
        failed_markets={market_signature(c) for c in removed.values()}
        archive_key='unavailable_board_lines:'+slate_day()
        archive=wf.store.get('source',archive_key) or {'day':slate_day(),'items':{}}
        archived=dict(archive.get('items') or {})
        for key,card in removed.items():
            archived.setdefault(key,{'card':dict(card),'reason':(states.get(key) or {}).get('reason'),
                                     'removed_at':now()})
        archive.update(items=archived,updated_at=now())
        wf.store.put('source',archive_key,archive)
        active=wf.store.get('board','board')
        if active:
            active=dict(active)
            for card in active.get('v4_rows',[]):
                if market_signature(card) in failed_markets:
                    key=identity(card)
                    archived.setdefault(key,{'card':dict(card),'removed_at':now()})
            archive['items']=archived
            wf.store.put('source',archive_key,archive)
            active['v4_rows']=[c for c in active.get('v4_rows',[]) if market_signature(c) not in failed_markets]
            wf.store.put('board','board',active)
        board['v4_rows']=[c for c in board.get('v4_rows',[]) if market_signature(c) not in failed_markets]
        rows=[c for c in rows if market_signature(c) not in failed_markets]
        report['total']=len(rows)
    report['ready'] = sum(bool(saved_prediction(index, c)) for c in rows)
    report['unavailable'] = sum(not saved_prediction(index, c) and
        (states.get(identity(c)) or {}).get('Status') == 'Unavailable' for c in rows)
    report['pending'] = len(rows) - report['ready'] - report['unavailable']
    report['state'] = 'complete' if not report['pending'] else 'queued'
    report['finished_at'] = now()
    report['elapsed_seconds']=round(max(0,clock()-began),2)
    report['newly_ready']=max(0,report['ready']-initial_ready)
    report.pop('current', None)
    wf.store.put('preparation', 'last', report)
    return report


def preparation_panel(wf, st, rows):
    from audit_display import display_name, display_time, format_value, render_fact_cards, render_metric_strip
    st.markdown("#### Prepare today's board")
    with st.expander('Input checks and coverage'):
        inputs = wf.store.get('input_health', 'latest') or {}
        if inputs:
            st.caption('Input checks: ' + display_time(inputs.get('checked_at')))
            checks = [{'Input': display_name(name), 'Available': 'Yes' if value.get('available', False) else 'No',
                'Rows': format_value(value.get('rows'),'integer'), 'Reason': value.get('reason') or '—',
                'Updated': display_time(value.get('fetched_at') or value.get('checked_at'))}
                for name, value in inputs.get('sources', {}).items()]
            render_fact_cards(st, checks)
            if inputs.get('limitations'):
                with st.expander('Data limitations', expanded=False):
                    for limitation in inputs['limitations']:st.warning(limitation)
            news = (inputs.get('sources', {}).get('news') or {}).get('articles') or []
            if news:
                st.caption('Recent ESPN NBA headlines. League news is context, not confirmed player availability.')
                render_fact_cards(st, [{'Headline': a['headline'], 'Published': display_time(a.get('published'))} for a in news])
        else:
            st.info('The worker has not recorded input checks with this version yet.')
        coverage = wf.store.get('coverage', slate_day()) or {}
        if coverage:
            render_metric_strip(st, [(label,format_value(coverage.get(key),'integer')) for label,key in
                [('Imported','imported'),('Ready','ready'),('Pending','upcoming_pending'),
                 ('Unavailable','upcoming_unavailable'),('Missed Start','missed_start')]])
            st.caption('Missed starts remain counted. Provider completeness is reported separately below.')
    st.caption('The automated worker targets a pull 75 minutes before the first game of the selected slate (main afternoon slate when prioritized; otherwise the earliest upcoming game). Scheduled runs may start later. This button resumes calculations using saved lines without a paid refresh.')
    auto = wf.store.get('automation', slate_day()) or {}
    if auto:
        cap = auto.get('feed_cap', 10)
        st.caption(f"Automatic worker last run (UTC): {auto.get('last_run', 'Import started')} · Odds request reservations: {auto.get('odds_requests', 0)}/34 · Tier feed: {auto.get('feed_requests', 0)}/{cap}")
        if auto.get('feed_partial'):
            if auto.get('feed_requests', 0) >= cap:
                st.warning(f'PrizePicks download is incomplete and the app’s daily {cap}-request cap is reached. Downloads cannot continue today under this cap. Missing lines are excluded from the ready count. PRIZEPICKS_DAILY_REQUEST_CAP controls this limit; increasing it can use more provider credits.')
            else:
                st.warning('PrizePicks download is incomplete. The background worker can continue saved pagination within the remaining daily request budget. Ready counts cover saved lines only.')
        if auto.get('fantasy_partial'):
            st.caption('Fantasy Score feed is incomplete or unavailable; a complete prop count does not confirm Fantasy coverage.')
        for issue in auto.get('errors', []):
            st.warning(issue)
    if not wf.store.remote:
        st.warning('Temporary session only. Keep this page open and download a backup before leaving. Background preparation is unavailable until permanent storage is restored.')
    current = preparation_rows(rows)
    index = forecast_index(saved_forecast_records(wf.store,combo_clock(),coverage=True))
    ready = sum(bool(saved_prediction(index, c)) for c in current)
    st.progress(ready / len(current) if current else 0, text=f'{ready}/{len(current)} ready')
    last = wf.store.get('preparation', 'last') or {}
    if last.get('unavailable'):
        st.caption(f"Last batch: {last['unavailable']} unavailable lines will be removed from the active board.")
    if last.get('excluded_unavailable'):
        st.caption(f"{last['excluded_unavailable']} unavailable lines removed from the active board; saved audit history is preserved.")
    with st.expander('Unavailable props — failure reasons'):
        failures = []
        statuses = dict(wf.store.items('calculation_status'))
        for card in current:
            state = statuses.get(identity(card)) or {}
            if state.get('Status') == 'Unavailable' and not saved_prediction(index, card):
                failures.append({'Player': card.get('Player'), 'Prop': card.get('Stat'),
                    'Platform': card.get('Platform'), 'Line': card.get('Line'),
                    'Reason': state.get('reason'), 'Code location': state.get('location', 'Awaiting diagnostic retry'),
                    'Checked (UTC)': state.get('updated_at')})
        if failures:
            st.dataframe(pd.DataFrame(failures), hide_index=True, use_container_width=True)
            st.download_button('Download calculation failures CSV',
                data=pd.DataFrame(failures).to_csv(index=False), file_name='calculation_failures.csv', mime='text/csv')
            st.caption('Older generic errors gain a specific reason on the next scheduled retry. This panel makes no provider requests.')
        else:
            st.caption('No failed calculations recorded for the current upcoming board.')
    if not current:
        st.info("No upcoming lines saved for today's Pacific date. The automatic worker must import today's slate first. Restoring an older board cannot supply today's lines.")
    if st.button("Prepare today's board", type='primary', disabled=not current, key='prepare_one_action'):
        board = {field: st.session_state.get(field) for field in BOARD_FIELDS}
        wf.store.put('board', 'board', board)
        wf.store.put('preparation', 'request', {'requested_at': now(), 'day': slate_day(), 'enabled': True})
        st.session_state['_prepare_active'] = True
        st.rerun()
    if st.session_state.get('_prepare_active'):
        st.caption('Preparation resumes automatically while this page is open. Closing it requires a connected database and the scheduled worker to continue.')
        if st.button('Pause preparation', key='pause_preparation'):
            st.session_state['_prepare_active'] = False
            wf.store.put('preparation', 'request', {'enabled': False, 'day': slate_day(), 'requested_at': now()})
            st.rerun()


def storage_failure_hint(error):
    # Inspect locally, but never display a raw exception or connection string.
    message = str(error).lower()
    if any(word in message for word in ('quota', 'limit exceeded', 'data transfer', 'storage limit', 'compute time', 'disk full')):
        return 'The database reports a usage or capacity limit. Check the Neon Usage page; code cannot restore exhausted capacity.'
    if any(word in message for word in ('password authentication', 'authentication failed', 'invalid password')):
        return 'Database credentials were rejected. Update DATABASE_URL in Streamlit secrets.'
    if any(word in message for word in ('timeout', 'timed out', 'resolve', 'connection refused')):
        return 'The database could not be reached. Check its endpoint status and connection settings.'
    return 'Permanent storage could not connect. Check Neon status, Usage and DATABASE_URL in Streamlit secrets.'


def run_grading_pass(wf, time_budget=15, checked_ids=None, force_retry=False):
    """Visit every eligible saved forecast, resuming automatically if time expires."""
    cutoff = (pd.Timestamp.now(tz='UTC') - pd.Timedelta(hours=72)).isoformat()
    postgres = wf.store.remote and not getattr(wf.store, 'endpoint', None)
    field = ("f.payload::jsonb#>>'{card,Start (UTC)}'" if postgres
             else "json_extract(f.payload,'$.card.\"Start (UTC)\"')")
    base = (" FROM sports_records f WHERE f.namespace='forecast' "
            "AND NOT EXISTS (SELECT 1 FROM sports_records g "
            "WHERE g.namespace='grade' AND g.key=f.key)")
    stale = wf.store.query("SELECT f.key" + base + " AND " + field + "<?", (cutoff,), True)
    for (key,) in stale:
        wf.store.put('grade', key, {'status': 'EXCLUDED', 'outcome': 'LATE_EXCLUDED',
            'exclusion_reason': 'excluded_missing_data', 'actual': None, 'graded_at': now(),
            'note': 'Unresolved more than 72 hours after game start.'}, immutable=True)
    expression = (grading_forecast_projection(postgres, 'f.payload')
                  if getattr(wf.store, 'ui_read_projection', False) else 'f.payload')
    rows = wf.store.query("SELECT f.key," + expression + base + " AND " + field + ">=?", (cutoff,), True)
    forecasts = unique_forecasts([(key, json.loads(payload)) for key, payload in rows])
    original_engine = wf.e
    engine = dict(original_engine)
    fetch = original_engine['saved_fetch']
    summaries = {}
    def fetch_once(url, params=None, **kwargs):
        if force_retry:
            kwargs['ttl_seconds'] = 0
        key = encode([url, params, kwargs])
        if key not in summaries:
            try:
                summaries[key] = (True, fetch(url, params, **kwargs))
            except Exception as error:
                summaries[key] = (False, error)
        ok, value = summaries[key]
        if not ok:
            raise value
        return value
    engine['saved_fetch'] = fetch_once
    wf.e = engine
    try:
        counts = wf.grade(limit=max(1, len(forecasts)), time_budget=time_budget,
                          force_retry=force_retry, skip_ids=checked_ids, selected_records=forecasts)
    finally:
        wf.e = original_engine
    combo_report = (wf.store.get('maintenance', 'last') or {}).get('combos', {})
    counts['excluded_missing_data'] = len(stale)
    resolved = sum(wf.store.get('grade', key) is not None for key, _ in forecasts)
    report = {'run_at': now(), 'total': len(forecasts), 'resolved': resolved,
              'unresolved': len(forecasts) - resolved, 'grading': counts, 'combos': combo_report,
              'state': 'running' if counts.get('remaining', 0) else 'complete'}
    if report['state'] == 'complete':
        # Manual grading also preserves the frozen calibration baseline.
        reviews = (wf.store.get('maintenance', 'last') or {}).get('learning', [])
        settled = wf.settle_kalshi_tickets()
        wf.store.put('maintenance', 'last', {'run_at': now(), 'grading': counts,
            'learning': reviews, 'kalshi_tickets_settled': settled})
    wf.store.put('grade_run', 'last', report)
    return report


def compact_result_stat(value):
    import re
    text = re.sub(r'(?i)^over under player\s+', '', str(value))
    text = re.sub(r'(?i)\s*\(incl\.?\s*overtime\)', '', text)
    for word, short in [('fantasy score', 'Fantasy'), ('3 point field goals', '3PM'),
                        ('3 point fg', '3PM'), ('points', 'PTS'), ('rebounds', 'REB'),
                        ('assists', 'AST'), ('steals', 'STL'), ('blocks', 'BLK'),
                        ('turnovers', 'TOV')]:
        text = re.sub(re.escape(word), short, text, flags=re.I)
    return text.strip()


def result_table_html(records):
    """Human-readable results; internal identifiers stay in the CSV export."""
    from html import escape
    def number(value):
        try:
            value = float(value)
            return f'{value:.2f}'.rstrip('0').rstrip('.') if math.isfinite(value) else '—'
        except (TypeError, ValueError):
            return '—'
    headers = ['Player', 'Prop', 'Line', 'Pick', 'Projection', 'Actual', 'Result', 'Platform']
    html = ['<div class="sl-results-scroll"><table class="sl-results"><thead><tr>']
    html += ['<th>' + label + '</th>' for label in headers]
    html.append('</tr></thead><tbody>')
    for row in records:
        name = str(row.get('Player', ''))
        if ',' in name:
            surname, first = name.rsplit(',', 1)
            name = first.strip() + ' ' + surname.strip()
        direction = str(row.get('Pick', ''))
        outcome = str(row.get('Outcome', 'PENDING'))
        css = 'hit' if outcome == 'WIN' else 'miss' if outcome == 'LOSS' else 'waiting'
        label = {'WIN': '✓ WIN', 'LOSS': '✕ LOSS', 'PENDING': 'Pending',
                 'TIE': 'Tie', 'DNP': 'DNP', 'LATE_EXCLUDED': 'Excluded'}.get(outcome, outcome)
        cells = [name, compact_result_stat(row.get('Stat', '')), number(row.get('Line')),
                 ('↑ ' if direction == 'MORE' else '↓ ') + direction,
                 number(row.get('Projection')), number(row.get('Actual')), label,
                 {'prizepicks': 'PrizePicks', 'draftkings': 'DraftKings', 'kalshi': 'Kalshi'}.get(str(row.get('Platform')), str(row.get('Platform', '')))]
        html.append('<tr>')
        for index, value in enumerate(cells):
            attrs = (' class="sl-outcome ' + css + '"') if index == 6 else ''
            if index == 3:
                attrs = ' class="' + ('hit' if direction == 'MORE' else 'miss') + '"'
            html.append('<td' + attrs + '>' + escape(str(value)) + '</td>')
        html.append('</tr>')
    html.append('</tbody></table></div>')
    return ''.join(html)


def compact_audit_table(records, columns):
    """Render an escaped, readable table with explicitly selected public columns."""
    from html import escape
    parts = ['<div class="sl-results-scroll"><table class="sl-results"><thead><tr>']
    parts.extend('<th>' + escape(label) + '</th>' for key, label in columns)
    parts.append('</tr></thead><tbody>')
    for record in records:
        parts.append('<tr>')
        for key, label in columns:
            value = record.get(key)
            parts.append('<td>' + escape('—' if value is None else str(value)) + '</td>')
        parts.append('</tr>')
    parts.append('</tbody></table></div>')
    return ''.join(parts)


def audit_pending_detail(row, errors, checks, current=None):
    """Describe saved evidence only; never fetch a boxscore while browsing."""
    if row.get('Outcome') != 'PENDING':
        return '', ''
    current = pd.Timestamp.now(tz='UTC') if current is None else current
    start = pd.to_datetime(row.get('Start (UTC)'), utc=True, errors='coerce')
    if pd.isna(start):
        return 'Missing or invalid game start — needs review', ''
    if start > current:
        return 'Game has not started', ''
    key = str(row.get('ID', ''))
    error = errors.get(key) or {}
    if error and not error.get('resolved'):
        reason = str(error.get('reason') or 'Statistics could not be retrieved')
        label = reason if reason.startswith('Final game: ') else 'Data unavailable: ' + reason
        return label, str(error.get('retry_after') or '')
    check = checks.get('pending:' + key) or {}
    if check.get('reason') == 'not_final':
        return 'Game not final at last check', ''
    return 'Awaiting a recorded game-status check', ''


def render_audit_status(wf, st):
    attempt = wf.store.get('grade_run', 'worker_latest') or {}
    success = wf.store.get('grade_run', 'worker_last_success') or {}
    st.markdown('#### Automatic audit')
    def local_time(value):
        stamp = pd.to_datetime(value, utc=True, errors='coerce')
        return stamp.tz_convert('America/Los_Angeles').strftime('%b %d, %Y · %I:%M %p %Z') if pd.notna(stamp) else 'Unknown time'
    if not attempt:
        st.info('No verified automatic audit worker run recorded yet. Older grades and manual checks do not confirm scheduled auditing.')
    else:
        state = attempt.get('state', 'unknown')
        labels = {'running': 'Started — completion not yet recorded',
                  'complete': 'Pass completed', 'partial': 'More picks remain to check',
                  'error': 'Worker failed — saved grades preserved'}
        st.caption('Last automatic audit: ' + local_time(attempt.get('finished_at') or attempt.get('started_at')))
        st.write('Status: ' + labels.get(state, 'Unknown'))
        if state == 'error':
            st.warning('Worker error: ' + str(attempt.get('error_type', 'Unknown error')) + '. Review worker logs; no credentials are shown here.')
        counts = attempt.get('grading') or {}
        if counts:
            st.caption(f"This pass: {counts.get('graded', 0)} newly graded · {counts.get('errors', 0)} data errors · {counts.get('remaining', 0)} not yet checked · {counts.get('deferred', 0)} awaiting retry.")
        if success:
            st.caption('Last completed worker pass: ' + local_time(success.get('finished_at')))
        st.caption('Records come from the maintenance worker command. They do not verify that its external schedule is enabled. A completed pass can still contain pending games or data errors.')


def run_audit_worker(wf):
    """Persist worker-only provenance separately from browser grading."""
    attempt = {'started_at': now(), 'state': 'running', 'source': 'maintenance_worker'}
    wf.store.put('grade_run', 'worker_latest', attempt)
    try:
        report = wf.maintenance()
    except Exception as error:
        attempt.update(state='error', finished_at=now(), error_type=type(error).__name__)
        wf.store.put('grade_run', 'worker_latest', attempt)
        raise
    counts = report.get('grading') or {}
    attempt.update(state='partial' if counts.get('remaining', 0) else 'complete',
                   finished_at=now(), grading=counts)
    wf.store.put('grade_run', 'worker_latest', attempt)
    if attempt['state'] == 'complete':
        wf.store.put('grade_run', 'worker_last_success', attempt)
    return report


def results_daily_summary(frame):
    rows = []
    for day, group in frame.groupby('Game date', sort=True):
        wins = int(group['Outcome'].eq('WIN').sum())
        losses = int(group['Outcome'].eq('LOSS').sum())
        decided = wins + losses
        rows.append({'Date': str(day), 'Wins': wins, 'Losses': losses,
                     'Settled picks': decided,
                     'Hit rate': wins / decided if decided else None})
    return rows


def results_short_reason(reason):
    text = str(reason or '').lower()
    if 'has not started' in text:
        return 'Not started'
    if 'not final' in text:
        return 'Awaiting final'
    if 'start' in text and ('invalid' in text or 'missing' in text):
        return 'Game time needs review'
    if 'missing' in text and ('statistic' in text or 'boxscore' in text):
        return 'Player statistics unavailable'
    if 'final game:' in text:
        return 'Participation needs verification'
    if 'unavailable' in text or 'retrieved' in text:
        return 'Statistics unavailable'
    return 'Awaiting status check'


def results_attention_groups(frame):
    groups = {}
    for row in frame.to_dict('records'):
        if row.get('Outcome') != 'PENDING':
            continue
        # Keep different games and dates separate; never combine by name alone.
        event = str(row.get('Event') or row.get('Start (UTC)') or row.get('ID'))
        key = (str(row.get('Player')), event)
        if key not in groups:
            groups[key] = {'Player': row.get('Player'), 'Date': row.get('Game date'),
                           'Event': event, 'rows': [], 'reasons': set()}
        groups[key]['rows'].append(row)
        groups[key]['reasons'].add(results_short_reason(row.get('Pending reason')))
    values = list(groups.values())
    for group in values:
        group['Count'] = len(group['rows'])
        group['Reason'] = ' · '.join(sorted(group.pop('reasons')))
    return sorted(values, key=lambda group: (str(group['Date']), str(group['Player']), group['Event']), reverse=True)


def results_comparison_rows(frame):
    """One prop family at a time; missing actuals never become zero bars."""
    records = frame.sort_values('Start (UTC)', ascending=False).head(6).to_dict('records')
    bars = []
    for i, row in enumerate(records):
        book = {'prizepicks':'PP', 'draftkings':'DK', 'kalshi':'Kalshi'}.get(str(row.get('Platform')), str(row.get('Platform')))
        label = f"{row.get('Game date')} · {book} · line {row.get('Line')} ({i + 1})"
        for field in ('Line', 'Projection', 'Actual'):
            try:
                value = float(row.get(field))
                if not math.isfinite(value):
                    continue
            except (ValueError, TypeError):
                continue
            if field == 'Actual' and row.get('Outcome') in ('PENDING', 'DNP', 'LATE_EXCLUDED'):
                continue
            bars.append({'Pick': label, 'Series': field, 'Value': value,
                         'Outcome': row.get('Outcome'), 'Direction': row.get('Pick')})
    return bars


def combo_hit_rate_summary(rows):
    summaries=[];seen=set();unique=[]
    for row in rows:
        key=row.get('Combo ID')
        if key and key in seen:continue
        if key:seen.add(key)
        unique.append(row)
    for size in range(2,7):
        group=[r for r in unique if r.get('Size')==size]
        hits=sum(r.get('Result')=='ALL_HIT' for r in group)
        misses=sum(r.get('Result')=='MISSED' for r in group)
        decided=hits+misses
        summaries.append({'Players':size,'Full combo hits':hits,'Misses':misses,
            'Settled combos':decided,'Hit rate':f'{hits/decided:.1%}' if decided else '—',
            'Pending':sum(r.get('Result','PENDING')=='PENDING' for r in group),
            'Tie / DNP review':sum(r.get('Result')=='VOID_REVIEW' for r in group),
            'Days':len({r['Day'] for r in group})})
    return summaries


def combo_line_type(combo):
    tiers={str(leg.get('card',{}).get('Line Type','')).strip().lower() for leg in combo.get('legs',[])}
    tiers={'standard' if tier=='regular' else tier for tier in tiers}
    if not tiers or not tiers<={'standard','goblin','demon'}:return 'Unverified'
    return next(iter(tiers)).title() if len(tiers)==1 else 'Mixed'


def combo_playable_result_tier(combo, tier):
    legs = combo.get('legs') or []
    if not legs:
        return False
    for leg in legs:
        line_type = str(leg.get('card', {}).get('Line Type', '')).strip().lower()
        direction = str(leg.get('direction', '')).strip().upper()
        if line_type not in ('standard', 'regular', 'goblin'):
            return False
        if direction not in ('MORE', 'LESS') or (line_type == 'goblin' and direction != 'MORE'):
            return False
    return tier == 'All Playable' or combo_line_type(combo) == tier


def combo_tier_result_rows(combos, grades, tier, policy, ranking_version, all_saved=False):
    # Freeze the first available three options per day/size/tier/policy/version.
    # Later rebuilds and hindsight winners must not inflate the record.
    groups={};rows=[]
    ordered=sorted(combos.items(),key=lambda item:(str(item[1].get('created_at','')),
        -float(item[1].get('ranking_score') or 0),item[0]))
    for key,combo in ordered:
        version=(combo.get('ranking_model') or {}).get('version','original-gap-v1')
        if combo.get('policy')!=policy or not (combo_line_type(combo)==tier if tier=='Demon' else combo_playable_result_tier(combo,tier)) or version!=ranking_version:continue
        group=(combo.get('day'),combo.get('size'),combo_line_type(combo))
        if not all_saved and groups.get(group,0)>=3:continue
        groups[group]=groups.get(group,0)+1
        grade=grades.get(key) or {}
        rows.append({'Combo ID':key,'Day':combo['day'],'Size':combo['size'],
            'Result':grade.get('state','PENDING')})
    return rows


def render_combo_hit_rates(store, st, date='All dates', research=False):
    st.markdown('**Combo hit rates · 2–6 players**')
    tier = st.selectbox('Combo line type', ['Standard + Goblin', 'All Playable', 'Standard', 'Goblin', 'Mixed'],
                        key='results_combo_tier_layout_' + str(research))
    dates = store.combo_dates()
    if date == 'All dates':
        date = st.selectbox('Game date (Pacific)', ['All dates'] + dates, key='combo_hit_rates_date_'+str(research))
    paired = tier == 'Standard + Goblin'
    tiers = ('Standard', 'Goblin') if paired else (tier,)
    counts = {}
    days = {}
    cursor = ''
    while True:
        page = store.combo_audit_items(day=None if date == 'All dates' else date, after=cursor)
        for key, combo, grade in page:
            label = combo_line_type(combo) if paired else tier
            if label in tiers and combo_playable_result_tier(combo, label):
                grouping = (label, combo['size'])
                state = grade.get('state', 'PENDING')
                states = counts.setdefault(grouping, {})
                states[state] = states.get(state, 0) + 1
                days.setdefault(grouping, set()).add(combo['day'])
        if len(page) < 50:
            break
        cursor = page[-1][0]

    def summary(label, size):
        group = (label, size)
        states = counts.get(group, {})
        hits = states.get('ALL_HIT', 0)
        misses = states.get('MISSED', 0)
        decided = hits + misses
        return {'Players': size, 'Full combo hits': hits, 'Misses': misses,
                'Settled combos': decided, 'Hit rate': f'{hits/decided:.1%}' if decided else '—',
                'Pending': states.get('PENDING', 0), 'Tie / DNP review': states.get('VOID_REVIEW', 0),
                'Days': len(days.get(group, ()))}

    st.caption('All unique eligible saved combo IDs across ranking policies and versions. Includes later rebuilds; unsaved candidates are not included. Overlapping combinations are not independent.')
    summaries = [(label, summary(label, size)) for size in range(2, 7)
                 if any((label, size) in counts for label in tiers)
                 for label in tiers]
    if summaries:
        html = '<div class="sl-results-kpi" style="display:block;margin:8px 0 14px">'
        for i, (label, m) in enumerate(summaries):
            row_label = f"{m['Players']} players · {label}" if paired else f"{m['Players']} players"
            hits, misses = m['Full combo hits'], m['Misses']
            html += '<div style="' + ('border-top:1px solid #334155;margin-top:10px;padding-top:10px' if i else '') + '">'
            html += '<div style="display:flex;justify-content:space-between;align-items:center"><span>'+ui_text(row_label)+'</span><strong style="font-size:1.1rem">'+ui_text(m['Hit rate'])+'</strong></div>'
            if not m['Days']:
                html += '<span>No saved combos</span></div>'
                continue
            if m['Settled combos']:
                html += result_win_loss_bar(hits, misses)
            html += '<div style="display:flex;justify-content:space-between"><span style="color:#22c55e">'+ui_text(hits)+' full hits</span><span style="color:#ef4444">'+ui_text(misses)+' misses</span></div>'
            html += '<span>Settled: '+ui_text(m['Settled combos'])+' · Pending: '+ui_text(m['Pending'])+' · Tie / DNP review: '+ui_text(m['Tie / DNP review'])+' · Days: '+ui_text(m['Days'])+'</span></div>'
        st.markdown(ui_html(html+'</div>'),unsafe_allow_html=True)
    if not summaries:
        st.caption('No saved combos match these filters yet.')
    st.caption('Standard/Goblin means every leg has that tier; Mixed means Standard and Goblin legs. Hit rate = full combo hits ÷ (full hits + misses). Pending and tie/DNP reviews are separate. Overlapping combos are not independent. Game-date filter applies; singles platform/result filters do not.')


def result_win_loss_bar(wins, losses):
    total = wins + losses
    w = 100 * wins / total if total else 0
    l = 100 * losses / total if total else 0
    return f'<div role="img" aria-label="{wins} wins, {losses} losses" style="display:flex;height:7px;border-radius:8px;overflow:hidden;background:#334155;margin:7px 0"><div style="width:{w:.6f}%;background:#22c55e"></div><div style="width:{l:.6f}%;background:#ef4444"></div></div>'


def render_result_record_cards(st, records, *, brier_by_label=None):
    """Compact display of existing settled records."""
    html = '<div class="sl-results-kpi" style="display:block;margin:8px 0 14px">'
    visible = (record for record in records if brier_by_label is not None or record[1] + record[2] > 0)
    for i, (label, wins, losses) in enumerate(visible):
        total = wins + losses
        rate = wins / total if total else None
        color = '#23e689' if rate is not None and rate >= .542 else '#e04f5f' if rate is not None and rate < .5 else '#f3f8ff'
        value = f'{rate:.1%}' if rate is not None else '—'
        html += '<div style="' + ('border-top:1px solid #334155;margin-top:10px;padding-top:10px' if i else '') + '">'
        html += '<div style="display:flex;justify-content:space-between;align-items:center;gap:8px"><span>'+ui_text(label)+'</span><strong style="font-size:1.1rem;color:'+color+'">'+ui_text(value)+'</strong></div>'
        html += result_win_loss_bar(wins, losses)
        html += '<span><span style="display:inline;color:#22c55e">'+ui_text(wins)+'W</span>–<span style="display:inline;color:#ef4444">'+ui_text(losses)+'L</span> · '+ui_text(total)+' settled'
        if brier_by_label is not None:
            score = brier_by_label.get(label)
            html += ' · Brier score '+ui_text(f'{score:.3f}' if score is not None else '—')
        html += '</span></div>'
    st.markdown(ui_html(html+'</div>'), unsafe_allow_html=True)


def render_compact_result_summary(st, wins, losses, brier, pushes=None):
    total = wins + losses
    rate = f'{wins/total:.1%}' if total else '—'
    brier_html = result_brier_card_html(brier).replace('<div class="sl-results-kpi">','<div style="min-width:0">',1)
    html = '<div class="sl-results-kpi" style="display:block;margin:8px 0 14px"><div style="display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px">'
    html += '<div><span>Hit rate</span><strong style="font-size:1.15rem">'+ui_text(rate)+'</strong></div>'+brier_html+'<div><span>Settled picks</span><strong style="font-size:1.15rem">'+ui_text(total)+'</strong></div></div>'
    html += result_win_loss_bar(wins, losses)
    html += '<div style="display:flex;justify-content:space-between"><span style="color:#22c55e">'+ui_text(wins)+' Wins</span><span style="color:#ef4444">'+ui_text(losses)+' Losses</span></div>'
    if pushes is not None:
        html += '<span style="margin-top:8px">Pushes: '+ui_text(pushes)+'</span>'
    st.markdown(ui_html(html+'</div>'),unsafe_allow_html=True)


def render_goblin_tracker(wf, st, *, allow_save=False):
    from collections import Counter
    from importlib import reload

    import goblin_tracker

    # A warm Streamlit worker may still hold the manual-only tracker module.
    if not hasattr(goblin_tracker, 'suggested_pairs'):
        reload(goblin_tracker)

    from goblin_tracker import NAMESPACE, combo_outcome, leg_outcome, playable_rows
    from goblin_tracker import single_summary, snapshot

    st.markdown('### Fantasy Goblin MORE')
    if allow_save:
        from injury_news import live_status_for, read_live_posts

        now = combo_clock()
        day = slate_day(now)
        posts = read_live_posts(wf.store)
        saved = wf.store.get('combo', 'dashboard:goblin-suggestions') or {}
        suggestions = [legs for legs in saved.get('pairs', ()) if saved.get('slate') == day
                       and all(today_pregame(row['Start (UTC)'], now)
                               and live_status_for(posts, row['Player'], row['Start (UTC)'], now) != 'OUT'
                               for row in legs)]
        st.caption('Paper suggestions ranked by saved model probabilities. Each pair uses two different games.')
        if not suggestions:
            st.info('Waiting for eligible saved Fantasy Goblin MORE picks from two upcoming games.')
        for number, legs in enumerate(suggestions, start=1):
            option = snapshot(legs, now, day)
            with st.container(border=True):
                st.markdown(f'**Option {number} · 2 players**')
                for row in legs:
                    start = utc_timestamp(row['Start (UTC)']).tz_convert(SLATE_TIMEZONE)
                    st.text(f"{row['Player']} · MORE {row['Line']} · {start:%I:%M %p} PT")
                submitted = st.button('Save paper pair', key='goblin_save_' + option['id'])
            if submitted:
                try:
                    # Use the submit time so an open form cannot save after tipoff.
                    current = combo_clock()
                    pair = snapshot(legs, current, slate_day(current))
                    wf.store.put(NAMESPACE, pair['id'], pair, immutable=True)
                    st.success('Paper pair saved.')
                except ValueError as error:
                    st.warning(str(error))

    from dashboard_pages import PAGE_SIZE, page_number, weighted_average

    pairs = [pair for _, pair in wf.store.items(NAMESPACE)]
    forecast_dates = wf.store.forecast_dates() if not allow_save else []
    dates = set(forecast_dates) | {pair['day'] for pair in pairs}
    selected = st.selectbox('Game date (Pacific)', ['All dates'] + sorted(dates, reverse=True),
                            key='goblin_date_' + ('combos' if allow_save else 'compare'))
    if selected != 'All dates':
        pairs = [pair for pair in pairs if pair['day'] == selected]

    if not allow_save:
        models = (('Analytical', None), ('Monte Carlo V1', 'player-game-mc-v1'))
        dates = forecast_dates if selected == 'All dates' else [selected]
        def cohorts():
            for day in dates:
                yield playable_rows(wf.research_rows(day=day))

        def summarize_singles(rows):
            wins, losses, pending, review, brier = single_summary(rows)
            valid = sum(leg_outcome({'status': row.get('Grade status'), 'outcome': row.get('Outcome')}) in ('WIN', 'LOSS')
                        and (number := ui_number(row.get('Estimated hit probability'))) is not None and 0 <= number <= 1
                        for row in rows)
            return dict(wins=wins, losses=losses, pending=pending, review=review, brier=brier, valid=valid)

        summaries = []
        by_model = {label: [] for label, _ in models}
        count = 0
        for rows in cohorts():
            count += len(rows)
            summaries.append(summarize_singles(rows))
            for label, version in models:
                model_rows = [row for row in rows if (
                    row.get('Forecast model') == version if version
                    else row.get('Forecast model') in (None, 'minutes-rates-matchup-v1'))]
                if model_rows:
                    by_model[label].append(summarize_singles(model_rows))
        totals = {key: sum(summary[key] for summary in summaries) for key in ('wins', 'losses', 'pending', 'review')}
        render_compact_result_summary(st, totals['wins'], totals['losses'], weighted_average(summaries, 'brier', 'valid'))
        st.caption(f"{totals['pending']} pending · {totals['review']} ties, DNPs or exclusions")
        records = [(label, sum(row['wins'] for row in parts), sum(row['losses'] for row in parts))
                   for label, parts in by_model.items() if parts]
        if records:
            render_result_record_cards(st, records,
                                       brier_by_label={label: weighted_average(parts, 'brier', 'valid')
                                                       for label, parts in by_model.items()})
        with st.expander('Individual Pick Log'):
            if count and st.checkbox('Load Goblin picks', key='load_goblin_picks'):
                from dashboard_pages import paginated
                page = page_number(st, count, f'goblin_pick_page:{selected}')
                rows, _ = paginated(cohorts(), (page - 1) * PAGE_SIZE, lambda row: True)
                st.dataframe([{'Player': row['Player'], 'Date': row['Game date'], 'MORE line': row['Line'],
                               'Model': row.get('Forecast model'),
                               'Result': leg_outcome({'status': row.get('Grade status'), 'outcome': row.get('Outcome')})}
                              for row in rows], hide_index=True, width='stretch')

    st.markdown('#### Goblin Combo Grading')
    if not pairs:
        st.info('No saved paper pairs for this date.')
        return
    counts = Counter()
    entries = []
    pairs.sort(key=lambda pair: pair['created_at'], reverse=True)
    page = page_number(st, len(pairs), f'goblin_combo_page:{allow_save}:{selected}')
    for offset in range(0, len(pairs), PAGE_SIZE):
        batch = pairs[offset:offset + PAGE_SIZE]
        grades = wf.store.items_by_keys('grade', [leg['forecast_id'] for pair in batch for leg in pair['legs']])
        for pair in batch:
            outcome = combo_outcome(pair, grades)
            counts[outcome] += 1
            if offset == (page - 1) * PAGE_SIZE:
                entries.append({'Date': pair['day'],
                                'Legs': ' / '.join(f"{leg['player']} MORE {leg['line']}" for leg in pair['legs']),
                                'Leg grades': ' / '.join(leg_outcome(grades.get(leg['forecast_id']) or {})
                                                          for leg in pair['legs']),
                                'Result': outcome})
    hits, misses = counts['Full hit'], counts['Miss']
    render_result_record_cards(st, [('2-pick paper pairs', hits, misses)], brier_by_label=None)
    st.caption(f'{hits + misses} settled · {counts["Pending"]} pending · {counts["Review"]} tie, DNP or exclusion review')
    st.dataframe(entries, hide_index=True, width='stretch')


def render_direction_confidence_cards(st, rows=None, *, breakdowns=None):
    from result_scopes import results_breakdowns
    if breakdowns is None:
        breakdowns = results_breakdowns(rows)
    directions = {r['Direction']: r for r in breakdowns['direction']}
    st.markdown('##### MORE vs LESS')
    render_result_record_cards(st, [(side, directions.get(side, {}).get('Wins', 0),
        directions.get(side, {}).get('Losses', 0)) for side in ('MORE', 'LESS')])
    confidence = {r['Saved confidence']: r for r in breakdowns['confidence']}
    groups = [('Gold Zone (50–65%)', ('50–54.9%', '55–59.9%', '60–64.9%')),
              ('High Confidence (65%+)', ('65–69.9%', '70%+')),
              ('Low Confidence (<50%)', ('Below 50%',))]
    st.markdown('##### Saved confidence')
    render_result_record_cards(st, [(label,
        sum(confidence.get(key, {}).get('Wins', 0) for key in keys),
        sum(confidence.get(key, {}).get('Losses', 0) for key in keys))
        for label, keys in groups])
    unavailable = confidence.get('Unavailable', {}).get('Settled picks', 0)
    st.caption(f'Gold: 50% to below 65%; High: 65% and above. {unavailable} settled picks with unavailable confidence excluded from confidence cards.')


def standard_prop_records(rows):
    from result_scopes import results_breakdowns
    groups = {}
    for row in rows:
        if 'fantasy' in str(row.get('Stat', '')).lower():
            continue
        label = compact_result_stat(row.get('Stat', 'Unknown'))
        if '+' in label:
            label = ' + '.join(sorted(part.strip() for part in label.split('+')))
        groups.setdefault(label, []).append(row)
    order = ('PTS', 'REB', 'AST', '3PM', 'STL', 'BLK', 'TOV', 'AST + PTS + REB')
    labels = list(order) + sorted(set(groups) - set(order))
    records = []
    for label in labels:
        directions = results_breakdowns(groups.get(label, []))['direction']
        records.append(('PRA' if label == 'AST + PTS + REB' else label,
                        sum(r['Wins'] for r in directions), sum(r['Losses'] for r in directions)))
    return records


def render_standard_prop_cards(st, rows=None, *, records=None):
    st.markdown('#### Standard Props Breakdown')
    render_result_record_cards(st, standard_prop_records(rows) if records is None else records)
    st.caption('Standard selectable pregame props only, excluding Fantasy Score. Date and platform filters apply; only final MORE/LESS wins and losses count.')


def result_brier_card_html(brier):
    """Display-only rating of an existing Brier score."""
    if pd.isna(brier):
        value, label, color = '—', 'No settled estimates', '#9db1c0'
    else:
        value = f'{brier:.3f}'
        if brier < .24:
            label, color = 'Excellent Calibration', '#23e689'
        elif brier < .25:
            label, color = 'Good Calibration', '#86efac'
        elif brier <= .26:
            label, color = 'Coin Flip', '#facc15'
        else:
            label, color = 'Poor Calibration', '#e04f5f'
    return ('<div class="sl-results-kpi"><span>Brier score</span><strong>'
            + ui_text(value) + '</strong><span style="color:' + color + '">'
            + ui_text(label) + '</span></div>')


def fantasy_results_summary(rows):
    from result_scopes import results_breakdowns

    frame = pd.DataFrame(rows)
    if frame.empty:
        return None
    settled = frame[frame['Outcome'].isin(['WIN', 'LOSS']) & frame['Grade status'].eq('FINAL')]
    wins = int(settled['Outcome'].eq('WIN').sum())
    losses = len(settled) - wins
    pushes = int(frame['Outcome'].eq('TIE').sum())
    probabilities = pd.to_numeric(settled['Estimated hit probability'], errors='coerce') if 'Estimated hit probability' in settled else pd.Series(index=settled.index, dtype=float)
    valid = probabilities.between(0, 1)
    brier = ((probabilities[valid] - settled.loc[valid, 'Outcome'].eq('WIN').astype(float)) ** 2).mean()
    daily = pd.DataFrame(results_daily_summary(settled))
    if not daily.empty:
        daily['Cumulative hit rate'] = daily['Wins'].cumsum() / daily['Settled picks'].cumsum()
    return dict(wins=wins, losses=losses, pushes=pushes, brier=brier if valid.any() else None, valid=int(valid.sum()),
                daily=daily.to_dict('records'), breakdowns=results_breakdowns(settled.to_dict('records')))


def render_fantasy_results(st, rows=None, *, summary=None):
    st.markdown('#### Fantasy Score · Standard only')
    if rows is not None:
        summary = fantasy_results_summary(rows)
    if summary is None:
        st.info('No saved Standard Fantasy Score predictions match these filters.')
        return
    render_compact_result_summary(st, summary['wins'], summary['losses'], summary['brier'], summary['pushes'])
    if not summary['daily']:
        st.info('Fantasy Score graphs appear after Standard picks settle.')
        return
    st.vega_lite_chart({'data':{'values':summary['daily']},'height':210,
        'background':'transparent','config':{'view':{'stroke':None},'axis':{'gridColor':'#1a2d3d','domainColor':'#1e3547','labelColor':'#9db1c0'}},
        'encoding':{'x':{'field':'Date','type':'ordinal','sort':'ascending','title':None,'axis':{'labelAngle':0,'labelOverlap':True}}},
        'layer':[{'mark':{'type':'area','line':{'color':'#23e689','strokeWidth':2.5},'color':{'x1':1,'y1':1,'x2':1,'y2':0,'gradient':'linear','stops':[{'offset':0,'color':'#23e68905'},{'offset':1,'color':'#23e68944'}]},'point':{'filled':True,'fill':'#23e689','size':65}},
            'encoding':{'y':{'field':'Hit rate','type':'quantitative','scale':{'domain':[0,1]},'axis':{'format':'.0%'},'title':'Daily hit rate'},
            'tooltip':[{'field':'Date'},{'field':'Hit rate','format':'.1%'},{'field':'Cumulative hit rate','format':'.1%'},{'field':'Settled picks'},{'field':'Wins'},{'field':'Losses'}]}},
            {'mark':{'type':'line','color':'#38bdf8','strokeDash':[4,3]},'encoding':{'y':{'field':'Cumulative hit rate','type':'quantitative','scale':{'domain':[0,1]},'title':'Daily hit rate'}}}]},use_container_width=True)
    st.caption('Green: daily hit rate. Dashed blue: cumulative hit rate.')
    render_direction_confidence_cards(st, breakdowns=summary['breakdowns'])
    st.caption(f'Brier score uses {summary["valid"]} settled picks with valid frozen probabilities. Pushes, pending, DNP and excluded picks do not count toward hit rate. No paid requests.')


SHADOW_VERSION = "hybrid-proxy-v2"
SHADOW_LIMIT = 500
SHADOW_START = pd.Timestamp("2026-12-01T08:00:00Z")

def shadow_key(forecast_id):
    return SHADOW_VERSION+":"+str(forecast_id)

def shadow_candidate(card):
    return shadow_key(hashlib.sha256(encode([card.get(k) for k in ("Fixture ID","Platform","Player","Stat","Period","Line","Line Type","Start (UTC)")]).encode()).hexdigest())

def shadow_audit(store,key,stage,reason,status):
    key=stage+":"+key
    prior=store.get("shadow_hybrid_skips",key) or {}
    if status=="recovered" and not prior:
        return
    store.put("shadow_hybrid_skips",key,dict(version=SHADOW_VERSION,stage=stage,reason=reason,status=status,
        first_seen=prior.get("first_seen",now()),last_seen=now(),reasons=sorted(set(prior.get("reasons",[])+[reason]))))

def shadow_comparison(store, audit=False, limit=SHADOW_LIMIT):
    pairs=[]
    for key, shadow in store.items("shadow_hybrid"):
        if shadow.get("version")!=SHADOW_VERSION or key!=shadow_key(shadow.get("forecast_id")):
            continue
        grade=store.get("grade",shadow["forecast_id"])
        reason="awaiting_grade"
        status="pending"
        try:
            start=utc_timestamp(shadow["start"])
            if pd.isna(start) or start<SHADOW_START or not utc_timestamp(shadow["frozen_at"])<start:
                reason,status="invalid_pregame_timestamps","permanent"
                raise ValueError(reason)
            if not grade:
                raise ValueError(reason)
            reason,status="invalid_settlement","permanent"
            if grade.get("outcome") not in ("WIN","LOSS"):
                reason="non_binary_grade"
                raise ValueError(reason)
            actual,line=float(grade["actual"]),float(shadow["line"])
            if not math.isfinite(actual) or abs(actual-line)<1e-9 or not start<=utc_timestamp(grade["graded_at"]):
                raise ValueError(reason)
            a=int((actual>line)==(shadow["analytical_direction"]=="MORE"))
            h=int((actual>line)==(shadow["hybrid_direction"]=="MORE"))
            if a!=int(grade["outcome"]=="WIN"):
                reason="grade_mismatch"
                raise ValueError(reason)
            pairs.append(dict(shadow,analytical_win=a,hybrid_win=h,graded_at=grade["graded_at"]))
            if audit:
                shadow_audit(store,key,"settlement","valid_grade","recovered")
        except (KeyError,TypeError,ValueError):
            if audit:
                shadow_audit(store,key,"settlement",reason,status)
    pairs.sort(key=lambda x:(utc_timestamp(x["start"]),x["forecast_id"]))
    return pairs[:limit]

def shadow_metrics(pairs):
    return {name:float(np.mean([(p[field]-p[outcome])**2 for p in pairs])) for name,field,outcome in (
        ("analytical","analytical_probability","analytical_win"),
        ("hybrid_raw","hybrid_raw_probability","hybrid_win"),
        ("hybrid_calibrated","hybrid_probability","hybrid_win"))} if pairs else {}

def shadow_coverage(store):
    candidates={k for k,v in store.items("shadow_candidates") if v.get("version")==SHADOW_VERSION}
    enrolled={v.get("candidate_id") for k,v in store.items("shadow_hybrid") if v.get("version")==SHADOW_VERSION and k==shadow_key(v.get("forecast_id"))}
    return len(enrolled & candidates),len(candidates)

def shadow_mcnemar(pairs):
    from scipy.stats import binomtest
    h = sum(p["hybrid_win"]>p["analytical_win"] for p in pairs)
    a = sum(p["analytical_win"]>p["hybrid_win"] for p in pairs)
    return h, a, float(binomtest(h,h+a,p=.5,alternative="two-sided").pvalue) if h+a else 1.0

def shadow_checkpoint(store, audit=False):
    """Freeze chronological paired prefix only after earlier enrollments resolve."""
    first=store.get("shadow_checkpoints",shadow_key("500"))
    target=1000 if first and not first["passed"] else 500
    saved=store.get("shadow_checkpoints",shadow_key(str(target)))
    pairs=shadow_comparison(store,audit=audit,limit=1000)
    if saved:
        by_id={p["forecast_id"]:p for p in pairs}
        return saved, [by_id[k] for k in saved["ids"] if k in by_id], target
    ordered=sorted((v for k,v in store.items("shadow_hybrid") if v.get("version")==SHADOW_VERSION and k==shadow_key(v.get("forecast_id"))),key=lambda v:(utc_timestamp(v["start"]),v["forecast_id"]))
    valid={p["forecast_id"]:p for p in pairs}
    prefix=[]
    for v in ordered:
        fid=v["forecast_id"]
        if fid in valid:
            prefix.append(valid[fid])
        else:
            exclusion=store.get("shadow_hybrid_skips","settlement:"+shadow_key(fid)) or {}
            if exclusion.get("status")!="permanent":
                break
        if len(prefix)==target:
            break
    if len(prefix)<target:
        return None,prefix,target
    if first and [p["forecast_id"] for p in prefix[:500]]!=first["ids"]:
        raise ValueError("Frozen cohort prefix changed")
    boundary=utc_timestamp(prefix[-1]["start"])
    candidates={k for k,v in store.items("shadow_candidates") if v.get("version")==SHADOW_VERSION and utc_timestamp(v["start"])<=boundary}
    enrolled={v.get("candidate_id") for v in ordered if utc_timestamp(v["start"])<=boundary}
    coverage=len(candidates & enrolled)/len(candidates) if candidates else 0.
    h,a,p=shadow_mcnemar(prefix)
    metrics=shadow_metrics(prefix)
    gain=sum(v["hybrid_win"]-v["analytical_win"] for v in prefix)/target
    improvement=metrics["analytical"]-metrics["hybrid_calibrated"]
    result=dict(ids=[v["forecast_id"] for v in prefix],target=target,coverage=coverage,
                eligible=len(candidates),enrolled=len(candidates & enrolled),pvalue=p,
                accuracy_gain=gain,brier_improvement=improvement,brier=metrics,
                passed=bool(h>a and p<.05 and improvement>.001 and gain>=.01 and coverage>.50))
    if audit:
        store.put("shadow_checkpoints",shadow_key(str(target)),result,immutable=True)
    return result,prefix,target

def shadow_worker_settlement(store):
    result,pairs,target=shadow_checkpoint(store,audit=True)
    return dict(target=target,settled=len(pairs),checkpoint=result)

def shadow_require_pregame(start, current=None):
    start=utc_timestamp(start)
    current=utc_timestamp(now() if current is None else current)
    if pd.isna(start) or pd.isna(current) or current>=start:
        raise ValueError("game_started_or_invalid_time")

def shadow_history_rows(store, history):
    """Resolve frozen source data without changing eligibility or probabilities."""
    if isinstance(history, dict) and history.get("source_ref"):
        history = (store.get("source", history["source_ref"]) or {}).get("data")
    if isinstance(history, str):
        try:
            history = json.loads(history)
        except (ValueError, TypeError):
            return None
    if isinstance(history, dict):
        history = history.get("games", history.get("data"))
        if isinstance(history, str):
            try:
                history = json.loads(history)
            except (ValueError, TypeError):
                return None
    return history if isinstance(history, list) and history else None

def shadow_capture(wf):
    """CLI-only AST experiment; preserve prior version records and audit exclusions."""
    from scripts.backtest_3years import bayesian_probability
    from probability_calibration import display_probability
    store = wf.store
    current = pd.Timestamp.now(tz="UTC")
    if current < SHADOW_START:
        return {"state":"before_cohort"}
    board = store.get("board","board") or {}
    scan = utc_timestamp(board.get("v4_scan_at"))
    if pd.isna(scan) or slate_day(scan)!=slate_day(current):
        return {"state":"no_current_board"}
    existing = dict(store.items("shadow_hybrid"))
    audit = dict(store.items("shadow_hybrid_skips"))
    if callable(getattr(store, 'query', None)) and callable(getattr(store, 'forecast_items', None)):
        postgres = store.remote and not getattr(store, 'endpoint', None)
        field = ("payload::jsonb#>>'{card,Start (UTC)}'" if postgres
                 else "json_extract(payload,'$.card.\"Start (UTC)\"')")
        day = slate_day(current)
        cutoff = (current - pd.Timedelta(days=2)).isoformat()
        recent = []
        last = ''
        while True:
            rows = store.query("SELECT key,payload FROM sports_records WHERE namespace='forecast' "
                "AND updated >= ? AND key > ? AND substr(" + field + ",1,10) IN (?,?) "
                + ("AND (" + field + ")::timestamptz > CURRENT_TIMESTAMP " if postgres else "AND datetime(" + field + ") > datetime('now') ") +
                "ORDER BY key LIMIT 100", (cutoff,last,day,(pd.Timestamp(day)+pd.Timedelta(days=1)).date().isoformat()), True)
            recent.extend((key,json.loads(payload)) for key,payload in rows)
            if len(rows)<100:
                break
            last=rows[-1][0]
        index = forecast_index(recent)
    else:
        index = forecast_index(saved_forecast_records(store, reference=current))
    counts = {"saved":0,"skipped":0,"existing":0,"reasons":{}}
    def skip(card, reason):
        key = shadow_candidate(card)
        status = "permanent" if reason in ("game_started","game_started_during_simulation","invalid_start","invalid_line") else "pending"
        shadow_audit(store,key,"capture",reason,status)
        counts["skipped"]+=1
        counts["reasons"][reason]=counts["reasons"].get(reason,0)+1
    checkpoint,_,target=shadow_checkpoint(store,audit=True)
    if checkpoint and (checkpoint["passed"] or target==1000):
        return {"state":"complete"}
    for card in board.get("v4_rows") or []:
        reason = "invalid_market"
        try:
            if str(card.get("Platform","")).lower()!="prizepicks":
                continue
            cols = wf.e["market_columns"](card)
            if cols != ["AST"] or wf.e.get("fantasy_weights",lambda c:None)(card):
                continue
            reason = "invalid_line"
            line = float(card["Line"])
            if not math.isfinite(line) or line<=0:
                raise ValueError(reason)
            reason = "invalid_start"
            start = utc_timestamp(card["Start (UTC)"])
            if pd.isna(start):
                raise ValueError(reason)
            if start < SHADOW_START:
                continue
            if start <= pd.Timestamp.now(tz="UTC"):
                continue
            if set(pick_offered_sides(card) or []) != {"MORE","LESS"}:
                continue
            candidate = shadow_candidate(card)
            if not store.get("shadow_candidates",candidate):
                reason = "game_started"
                shadow_require_pregame(start)
            store.put("shadow_candidates",candidate,{"version":SHADOW_VERSION,"start":start.isoformat()},immutable=True)
            frozen = saved_prediction(index,card)
            if frozen and shadow_key(frozen["id"]) in existing:
                counts["existing"]+=1
                continue
            reason = "game_started"
            shadow_require_pregame(start)
            reason = "undecoded_market"
            if not card.get("Decoded"):
                raise ValueError(reason)
            reason = "missing_frozen_forecast"
            if not frozen:
                raise ValueError(reason)
            key = frozen["id"]
            fc = frozen["card"]
            result = frozen["result"]
            analytical = result.get("analytical_forecast")
            analytical_side = analytical["direction"] if analytical else result["direction"]
            board_start = start
            start = utc_timestamp(fc["Start (UTC)"])
            created = utc_timestamp(frozen["created_at"])
            reason = "invalid_pregame_timestamps"
            if pd.isna(start) or pd.isna(created) or start < SHADOW_START or not created < start or start <= pd.Timestamp.now(tz="UTC"):
                raise ValueError(reason)
            reason = "analytical_not_selectable"
            if not pick_is_selectable(card, {"direction": analytical_side}):
                raise ValueError(reason)
            reason = "not_two_sided"
            if set(pick_offered_sides(card) or []) != {"MORE","LESS"}:
                raise ValueError(reason)
            reason = "line_mismatch"
            if float(fc["Line"]) != line:
                raise ValueError(reason)
            reason = "invalid_analytical_probability"
            ap = float(analytical["probability"] if analytical else display_probability(result))
            if not math.isfinite(ap) or not 0<=ap<=1:
                raise ValueError(reason)
            reason = "missing_history"
            history = shadow_history_rows(store, result.get("games"))
            if not isinstance(history,list) or not history:
                raise ValueError(reason)
            frame = pd.DataFrame(history)
            reason = "invalid_history_dates"
            dates = pd.to_datetime(frame["GAME_DATE"], utc=True, errors="coerce", format="mixed")
            reason = "invalid_history_values"
            assists = pd.to_numeric(frame["AST"], errors="coerce")
            valid = dates.notna() & (dates < created) & np.isfinite(assists) & (assists >= 0)
            frame = frame.assign(_date=dates, _ast=assists).loc[valid].sort_values("_date", ascending=False, kind="stable")
            if "GAME_ID" in frame:
                frame = frame[frame["GAME_ID"].notna() & frame["GAME_ID"].astype(str).str.strip().ne("")]
                frame = frame.drop_duplicates("GAME_ID")
            reason = "insufficient_history"
            values = frame["_ast"].head(15)
            if len(values) != 15:
                raise ValueError(reason)
            reason = "simulation_failed"
            seed = int(hashlib.sha256((SHADOW_VERSION+key).encode()).hexdigest()[:16],16)
            direction,raw,exact,draws,method = bayesian_probability(values,line,line,np.random.default_rng(seed))
            hp = min(.90*float(raw),.60)
            stamp = now()
            reason = "game_started_during_simulation"
            shadow_require_pregame(start,stamp)
            shadow_require_pregame(board_start,stamp)
            record = dict(version=SHADOW_VERSION,candidate_id=candidate,forecast_id=key,stat="AST",line=line,
                          start=start.isoformat(),frozen_at=stamp,analytical_created_at=frozen["created_at"],
                          analytical_direction=analytical_side,analytical_probability=ap,
                          hybrid_direction=direction,hybrid_probability=hp,hybrid_raw_probability=float(raw),
                          method=method,runs=10000,exact_more=exact,mc_more=int(draws[0]),mc_less=int(draws[1]),
                          mc_push=int(draws[2]),anchor="target_line",history_games=15)
            shadow_require_pregame(start)
            shadow_require_pregame(board_start)
            store.put("shadow_hybrid",shadow_key(key),record,immutable=True)
            existing[shadow_key(key)]=record
            shadow_audit(store,candidate,"capture","enrolled","recovered")
            counts["saved"]+=1
        except (ValueError,KeyError,TypeError,OverflowError,ZeroDivisionError):
            skip(card,reason)
    return counts

def moved_line_results(store, records=None):
    if records is None:
        records = list(store.items('moved_line_tracker'))
        grades = dict(store.items('grade')) if records else {}
    else:
        grades = store.items_by_keys('grade', [pick['forecast_id'] for _, pick in records])
    forecast_indexes = {}
    reference = combo_clock()
    rows = []
    for _, pick in records:
        card = pick['card']
        start = utc_timestamp(card.get('Start (UTC)'))
        direction = pick['direction']
        probability = pick['probability']
        grade = grades.get(pick['forecast_id']) or {}
        event_id = pick.get('event_id')
        if not grade and not event_id and pd.notna(start) and start <= reference:
            # Forecast preparation may have happened after the filter was opened.
            day = slate_day(start)
            if day not in forecast_indexes:
                reader = getattr(store, 'coverage_forecast_items', None)
                forecasts = reader(day) if callable(reader) else store.items('forecast')
                forecast_indexes[day] = forecast_index(forecasts)
            frozen = saved_prediction(forecast_indexes[day], card) or {}
            event_id = frozen.get('event_id')
            forecast_id = frozen.get('id')
            grade = (grades.get(forecast_id) or (store.get('grade', forecast_id) if forecast_id else None)) or {}

        outcome, exclusion = 'Pending', ''
        if event_id and grade.get('event_id') and str(grade['event_id']) != str(event_id):
            grade = {}
        if grade.get('status') == 'FINAL':
            actual = ui_number(grade.get('actual'))
            if actual is not None:
                line = pick['prizepicks_line']
                if abs(actual - line) < 1e-9:
                    outcome, exclusion = 'Excluded', 'Tie'
                else:
                    outcome = 'Win' if (actual > line) == (direction == 'MORE') else 'Loss'
        elif grade.get('status') == 'DNP':
            outcome, exclusion = 'Excluded', 'DNP'
        elif grade.get('status') == 'EXCLUDED' and grade.get('outcome') == 'EXCLUDED_INSUFFICIENT_EVIDENCE':
            outcome, exclusion = 'Excluded', 'Insufficient evidence'
        rows.append({'Stat': pick['stat'], 'Direction': direction, 'Probability': probability,
                     'Raw': probability, 'Outcome': outcome, 'Exclusion': exclusion})
    return pd.DataFrame(rows, columns=['Stat', 'Direction', 'Probability', 'Raw', 'Outcome', 'Exclusion'])


def render_moved_line_performance(store, st):
    from dashboard_pages import PAGE_SIZE, page_number
    from model_comparison import merge_summaries, summarize

    st.markdown('#### Moved-Line Performance')
    st.caption('Tracks pregame Moved-Line +EV picks saved by the dashboard or board worker. Accuracy and Brier use settled wins and losses.')
    labels = {'Direction': ('MORE', 'LESS'), 'Stat': ('PRA', 'PTS')}
    count = store.namespace_count('moved_line_tracker')
    page = page_number(st, count, 'moved_performance_page', 'Pick log page') if st.checkbox(
        'Load individual Moved-Line results', key='moved_load_results') else None
    summaries = {column: {label: [] for label in values} for column, values in labels.items()}
    partials = []
    shown = None
    for number in range(1, (count + PAGE_SIZE - 1) // PAGE_SIZE + 1):
        frame = moved_line_results(store, store.page_items('moved_line_tracker', number))
        partials.append(summarize(frame))
        for column, values in labels.items():
            for label in values:
                summaries[column][label].append(summarize(frame[frame[column].eq(label)]))
        if number == page:
            shown = frame
    overall = merge_summaries(partials)
    render_compact_result_summary(st, overall['Wins'], overall['Losses'], overall['Brier'], overall['Tie'])
    st.caption(f"{overall['Pending']} awaiting a verified result · {overall['Excluded'] - overall['Tie']} other exclusions")
    if not count:
        st.info('No Moved-Line plays have been tracked yet.')

    for heading, column, labels in [('MORE vs LESS', 'Direction', ('MORE', 'LESS')),
                                     ('PRA vs PTS', 'Stat', ('PRA', 'PTS'))]:
        st.markdown(f'##### {heading}')
        group = {label: merge_summaries(summaries[column][label]) for label in labels}
        render_result_record_cards(
            st, [(label, summary['Wins'], summary['Losses']) for label, summary in group.items()],
            brier_by_label={label: summary['Brier'] for label, summary in group.items()},
        )
    if shown is not None:
        st.dataframe(shown, hide_index=True, width='stretch')


def render_results_dashboard(wf, st, audit_mode=False):
    if audit_mode:
        results_view = 'Audits'
    else:
        st.markdown('### Results')
        st.caption('Standard playable PrizePicks predictions. Grading diagnostics are in Settings.')
        if st.session_state.get('results_view_tabs') not in (None, 'Overview', 'Sharp +EV', 'Moved-Line Performance'):
            st.session_state.pop('results_view_tabs', None)
        results_view = st.segmented_control(
            'Results view', ['Overview', 'Sharp +EV', 'Moved-Line Performance'],
            default='Overview', key='results_view_tabs',
            label_visibility='collapsed', width='stretch') or 'Overview'
        if results_view == 'Moved-Line Performance':
            render_moved_line_performance(wf.store, st)
            return
    if not audit_mode:
        render_saved_results(wf, st, results_view)
        return
    dates = wf.store.forecast_dates()
    if not dates:
        st.info('No saved forecasts loaded.')
        return
    date = st.selectbox('Game date (Pacific)', dates, key='audit_results_date')
    research = wf.research_rows(day=date)
    if not research:
        st.info('No saved forecasts loaded. Restore a full workspace backup in Settings.')
        return
    frame = pd.DataFrame(research)
    errors = wf.store.items_by_keys('audit_error', [row['ID'] for row in research])
    checks = dict(wf.store.items('grade_run'))
    current = pd.Timestamp.now(tz='UTC')
    details = [audit_pending_detail(row, errors, checks, current) for row in research]
    frame['Pending reason'] = [item[0] for item in details]
    frame['Retry after (UTC)'] = [item[1] for item in details]
    scope = st.selectbox('Audit scope', ['All research (raw)', 'Standard playable (1 per stat)'],
                         key='audit_results_scope')
    if scope == 'Standard playable (1 per stat)':
        from result_scopes import standard_playable_rows
        ids = {row['ID'] for row in standard_playable_rows(research)}
        visible = frame[frame['ID'].isin(ids)]
    else:
        visible = frame

    st.caption(f"Filtered/Deduplicated UI Records: {len(visible)} · {date} (Pacific)")
    if audit_mode:
        all_groups = results_attention_groups(visible)
        waiting = {'Not started', 'Awaiting final'}
        groups = [group for group in all_groups if group['Reason'] not in waiting]
        waiting_count = sum(group['Count'] for group in all_groups if group['Reason'] in waiting)
        if waiting_count:
            st.caption(f'{waiting_count} picks await a game start or final result.')
        if groups:
            with st.expander(f'Grading review · {len(groups)} player/game groups', expanded=False):
                attention_count = sum(group['Count'] for group in groups)
                st.caption(f'{attention_count} unresolved picks. Final-game verification problems are separate from unfinished games; these picks do not count as wins or losses.')
                if st.button('Recheck unresolved results', key='results_recheck_unresolved',
                             disabled=bool(st.session_state.get('_audit_active'))):
                    st.session_state['_audit_checked_ids'] = []
                    st.session_state['_audit_force_retry'] = True
                    st.session_state['_audit_active'] = True
                    st.rerun()
                pages = max(1, math.ceil(len(groups)/5))
                page = 1
                if pages > 1:
                    key = 'results_attention_page'
                    if st.session_state.get(key, 1) > pages: st.session_state.pop(key, None)
                    page = int(st.number_input('Review page', min_value=1, max_value=pages, value=1, step=1, key=key))
                for group in groups[(page-1)*5:page*5]:
                    label = f"{ui_name(group['Player'])} · {group['Date']} · {group['Count']} picks · {group['Reason']}"
                    with st.expander(label, expanded=False):
                        rows = [{'Prop':compact_result_stat(row.get('Stat')), 'Line':row.get('Line'),
                                 'Pick':row.get('Pick'), 'Platform':row.get('Platform')} for row in group['rows']]
                        st.dataframe(pd.DataFrame(rows), hide_index=True, height=min(250, 38 + 35*len(rows)), use_container_width=True)
                        st.caption(group['rows'][0].get('Pending reason', 'Awaiting verification'))
        if st.session_state.get('_audit_active'):
            st.caption('Rechecking saved results…')

        with st.expander('Audit controls and learning', expanded=False):
            if st.checkbox('Open audit controls', key='load_results_controls'):
                render_audit_status(wf, st)
                active = bool(st.session_state.get('_audit_active'))
                if st.button('Grade all completed games', type='primary', disabled=active, key='grade_all_once'):
                    st.session_state['_audit_checked_ids'] = []
                    st.session_state['_audit_force_retry'] = True
                    st.session_state['_audit_active'] = True
                    st.rerun()
                st.caption('Rechecks unresolved picks from saved forecasts. No paid odds scan. Technical error details are in Settings → Diagnostics.')
                if active: st.info('Checking unresolved picks…')



def results_summary(visible):
    from result_scopes import results_breakdowns, sharp_market_breakdowns

    wins, losses = (int(visible['Outcome'].eq(value).sum()) for value in ('WIN', 'LOSS'))
    from result_scopes import timestamp
    settled = visible[visible['Outcome'].isin(['WIN', 'LOSS']) & visible['Grade status'].eq('FINAL')]
    settled = settled[settled.apply(lambda row: bool(
        timestamp(row.get('Created (UTC)')) and timestamp(row.get('Start (UTC)'))
        and timestamp(row.get('Created (UTC)')) < timestamp(row.get('Start (UTC)'))
        and row.get('Pick') in ('MORE', 'LESS')), axis=1)] if not settled.empty else settled
    probabilities = pd.to_numeric(settled['Estimated hit probability'], errors='coerce') if 'Estimated hit probability' in settled else pd.Series(index=settled.index, dtype=float)
    valid = probabilities.between(0, 1)
    brier = ((probabilities[valid] - settled.loc[valid, 'Outcome'].eq('WIN').astype(float)) ** 2).mean()
    rows = visible.to_dict('records')
    return dict(wins=wins, losses=losses, brier=brier if valid.any() else None, valid=int(valid.sum()),
                daily=results_daily_summary(visible), breakdowns=results_breakdowns(rows),
                fantasy=fantasy_results_summary([row for row in rows if 'fantasy' in str(row.get('Stat', '')).lower()]),
                props=standard_prop_records(rows), sharp=sharp_market_breakdowns(rows))


def merge_result_summaries(parts):
    from dashboard_pages import merge_counts, weighted_average

    def breakdowns(reports):
        return {category: merge_counts((part['breakdowns'][category] for part in reports),
                                       label, ('Wins', 'Losses', 'Settled picks'))
                for category, label in (('direction', 'Direction'), ('confidence', 'Saved confidence'))}

    daily = sorted((day for part in parts for day in part['daily']), key=lambda day: day['Date'])
    fantasy_parts = [part['fantasy'] for part in parts if part['fantasy'] is not None]
    fantasy = None
    if fantasy_parts:
        fantasy_daily = sorted((day for part in fantasy_parts for day in part['daily']), key=lambda day: day['Date'])
        wins = settled = 0
        for day in fantasy_daily:
            wins += day['Wins']
            settled += day['Settled picks']
            day['Cumulative hit rate'] = wins / settled
        fantasy = dict(daily=fantasy_daily, brier=weighted_average(fantasy_parts, 'brier', 'valid'),
                       breakdowns=breakdowns(fantasy_parts),
                       **{field: sum(part[field] for part in fantasy_parts)
                          for field in ('wins', 'losses', 'pushes', 'valid')})
    props = {}
    for part in parts:
        for label, won, lost in part['props']:
            totals = props.setdefault(label, [0, 0])
            totals[0] += won
            totals[1] += lost
    sharp = merge_counts((part['sharp'] for part in parts), 'Category', ('Settled', 'Wins', 'Losses'))
    for row in sharp:
        row['Hit rate'] = row['Wins'] / row['Settled']
    return dict(daily=daily, fantasy=fantasy, props=[(label, *totals) for label, totals in props.items()],
                sharp=sharp, breakdowns=breakdowns(parts), brier=weighted_average(parts, 'brier', 'valid'),
                **{field: sum(part[field] for part in parts) for field in ('wins', 'losses', 'valid')})


def results_slate_rows(wf, day):
    from result_scopes import standard_playable_rows

    return standard_playable_rows(wf.research_rows(day=day))


def render_saved_results(wf, st, results_view):
    from dashboard_pages import cached_rollup, page_number, paginated, PAGE_SIZE
    from collections import Counter

    dates = wf.store.forecast_dates()
    date = st.selectbox('Game date (Pacific)', ['All dates'] + dates, key='results_date')
    selected_dates = dates if date == 'All dates' else [date]

    def rollup():
        summaries = []
        counts = Counter()
        for day in selected_dates:
            rows = results_slate_rows(wf, day)
            if rows:
                counts.update(row['Outcome'] for row in rows)
                summaries.append(results_summary(pd.DataFrame(rows)))
        gc.collect()
        return merge_result_summaries(summaries), counts

    summary, counts = cached_rollup(st, 'results', tuple(selected_dates), rollup)
    if results_view == 'Overview':
        wins, losses, daily = summary['wins'], summary['losses'], summary['daily']
        render_compact_result_summary(st, wins, losses, summary['brier'])
        st.caption(f"Overall Brier: {summary['valid']} final pregame picks with valid saved probabilities.")
        if wins + losses:
            st.vega_lite_chart({'data': {'values': daily}, 'height': 210,
                'background':'transparent', 'config':{'view':{'stroke':None},'axis':{'gridColor':'#1a2d3d','domainColor':'#1e3547','labelColor':'#9db1c0'}},
                'layer':[{'mark':{'type':'area','line':{'color':'#23e689','strokeWidth':2.5},'color':{'x1':1,'y1':1,'x2':1,'y2':0,'gradient':'linear','stops':[{'offset':0,'color':'#23e68905'},{'offset':1,'color':'#23e68944'}]},'point':{'filled':True,'fill':'#23e689','size':65}},
                'encoding': {'x': {'field':'Date', 'type':'ordinal', 'sort':'ascending', 'title':None,
                                  'axis':{'labelAngle':0, 'labelOverlap':True}},
                    'y': {'field':'Hit rate', 'type':'quantitative', 'scale':{'domain':[0,1]},
                          'axis':{'format':'.0%'}, 'title':'Daily hit rate'},
                    'tooltip':[{'field':'Date'}, {'field':'Hit rate', 'format':'.1%'},
                               {'field':'Settled picks'}, {'field':'Wins'}, {'field':'Losses'}]}},
                    {'data':{'values':[{'Breakeven':.542}]},'mark':{'type':'rule','color':'#8ca7b5','strokeDash':[5,5],'strokeWidth':1},
                     'encoding':{'y':{'field':'Breakeven','type':'quantitative'}}}]}, use_container_width=True)
        else:
            st.info('No wins or losses match these filters yet. The graph appears after picks settle.')
        st.caption('Hit rate = wins ÷ (wins + losses). Hover for daily sample sizes. Ties, DNP and excluded picks do not count. This is not ROI.')

        render_direction_confidence_cards(st, breakdowns=summary['breakdowns'])
        render_fantasy_results(st, summary=summary['fantasy'])
        render_standard_prop_cards(st, records=summary['props'])
    else:
        sharp_rows = summary['sharp']
        st.caption('Frozen pregame sportsbook quotes. Sharp and Pinnacle buckets use the offered sharp side; aligned/opposition buckets use the frozen model side.')
        sharp_lookup = {row['Category']: row for row in sharp_rows}
        sharp_labels = ('🔥 Sharp +EV (54%+ · sharp side)',
                        '✓ Sharp aligned (53.5%+ · model side)',
                        '🎯 Pinnacle-backed (53.5%+ · sharp side)',
                        '⚠️ Sharp opposition (<49% · model side)')
        sharp_cards = '<div class="sl-results-kpi" style="display:block;margin:8px 0 14px;padding:14px"><strong>Sharp Market Performance</strong>'
        for i, label in enumerate(sharp_labels):
            row = sharp_lookup.get(label, {})
            settled = int(row.get('Settled', 0))
            wins_bucket = int(row.get('Wins', 0))
            losses_bucket = int(row.get('Losses', 0))
            rate = wins_bucket / settled if settled else None
            color = '#23e689' if rate is not None and rate >= .542 else '#e04f5f' if rate is not None and rate < .5 else '#f3f8ff'
            value = f'{rate:.1%}' if rate is not None else '—'
            sharp_cards += '<div style="border-top:1px solid #334155;margin-top:10px;padding-top:10px">'
            sharp_cards += f'<div style="display:flex;justify-content:space-between;gap:8px;align-items:center"><span>{ui_text(label)}</span><strong style="color:{color};font-size:1.1rem">{ui_text(value)}</strong></div>'
            if settled:
                sharp_cards += result_win_loss_bar(wins_bucket, losses_bucket)
            sharp_cards += f'<div style="display:flex;justify-content:space-between;gap:8px;flex-wrap:wrap"><span><span style="color:#22c55e;display:inline">{wins_bucket}W</span>–<span style="color:#ef4444;display:inline">{losses_bucket}L</span></span><span>{settled} settled</span></div></div>'
        st.markdown(ui_html(sharp_cards + '</div>'), unsafe_allow_html=True)
        st.download_button('Download Sharp +EV CSV',
                           pd.DataFrame(sharp_rows, columns=['Category','Settled','Wins','Losses','Hit rate']).to_csv(index=False),
                           'nba_sharp_market.csv', 'text/csv', key='results_sharp_csv')

    with st.expander('Individual Pick Log'):
        if st.checkbox('Load individual picks', key='load_individual_pick_log'):
            outcome = st.selectbox('Result', ['All results', 'WIN', 'LOSS', 'PENDING', 'TIE', 'DNP',
                                               'LATE_EXCLUDED', 'EXCLUDED_INSUFFICIENT_EVIDENCE'], key='results_outcome')
            count = sum(counts.values()) if outcome == 'All results' else counts[outcome]
            page_key = f'results_page:{date}:{outcome}'
            page = page_number(st, count, page_key, 'Results page')
            page_rows, _ = paginated((results_slate_rows(wf, day) for day in selected_dates),
                                     (page - 1) * PAGE_SIZE,
                                     lambda row: outcome == 'All results' or row['Outcome'] == outcome,
                                     count_all=False) if count else ([], 0)
            if page_rows:
                st.markdown(ui_html(result_table_html(page_rows)), unsafe_allow_html=True)
                st.download_button('Download this page (CSV)', pd.DataFrame(page_rows).to_csv(index=False),
                                   'nba_results_page.csv', 'text/csv')
                st.caption(f"{count} matching picks · 50 per page")
                players = sorted({row['Player'] for row in page_rows})
                player = st.selectbox('Player breakdown on this page', players, format_func=ui_name)
                selected = pd.DataFrame([row for row in page_rows if row['Player'] == player])
                prop = st.selectbox('Prop', sorted(selected['Stat'].unique()))
                bars = results_comparison_rows(selected[selected['Stat'] == prop])
                if bars:
                    st.bar_chart(pd.DataFrame(bars), x='Pick', y='Value', color='Series', stack=False)
            else:
                st.info('No results match these filters.')


def render_workflow(wf, st, rows, mode="settings"):
    if mode == 'results':
        render_results_dashboard(wf, st)
        return
    st.subheader("NBA workflow")

    st.caption(
        "Saved scans → complete supported board → "
        "frozen forecasts → completed-game grades → "
        "learning review. No odds calls are made here."
    )

    if wf.store.remote:
        st.caption(
            "Permanent database storage connected."
        )
    else:
        st.caption(
            "Temporary session storage active. Download a workspace backup "
            "after each slate; data may not survive restarts or redeploys."
        )

    with st.expander("Diagnostics · audit status and unresolved forecasts", expanded=False):
        status = wf.store.get("maintenance", "last") or {}
        st.caption("Last maintenance: " + str(status.get("run_at", "Never")))
        if status.get("grading"):
            g = status["grading"]
            st.caption("This check only — these counts are not your lifetime results.")
            checks = st.columns(3)
            checks[0].metric("Newly graded", g.get("graded", 0))
            checks[1].metric("Still pending", g.get("pending", 0))
            checks[2].metric("Errors this check", g.get("errors", 0))
            if not g.get("attempted", 0) and not g.get("pending", 0):
                st.info("No additional pending picks found in this check. Previous grades remain in Results.")
            elif g.get("remaining", 0):
                st.caption(f"{g['remaining']} picks still queued for the next automatic grading pass.")
            if g.get("DNP", 0) or g.get("ties", 0):
                st.caption(f"DNP: {g.get('DNP', 0)} · Ties: {g.get('ties', 0)}")
            if g.get("future_start", 0) and not g.get("due", 0):
                st.info(
                    f"All {g['future_start']} pending forecasts have recorded start times in the future "
                    f"(earliest: {g.get('earliest_future_start')}). "
                    "No ESPN boxscore requests are made until the recorded start passes. "
                    "If the games already happened, the saved event/start mapping needs correction."
                )
            if g.get("late_excluded", 0):
                st.warning(f"{g['late_excluded']} post-start forecasts excluded from pregame scoring.")
        errors = [{"Forecast ID": key, **value}
                  for key, value in wf.store.items("audit_error")
                  if not value.get("resolved") and not value.get("legacy_retired")]
        if errors:
            st.warning(f"{len(errors)} forecast(s) need another grading attempt")
            st.caption("Original picks are retained. Recheck completed games to retry eligible records.")
            st.download_button("Download grading error details", pd.DataFrame(errors).to_csv(index=False),
                               "nba_grading_errors.csv", "text/csv")
        else:
            st.caption("No unresolved grading errors recorded.")
        if st.button("Recheck all completed games", key="audit_retry_now"):
            st.session_state['_audit_checked_ids'] = []
            st.session_state['_audit_force_retry'] = True
            st.session_state['_audit_active'] = True
            st.rerun()

    if mode == "settings":
        with st.expander("Full workspace backup / restore"):
            if st.button("Prepare full workspace backup", key="prepare_full_backup"):
                st.session_state["_prepared_full_backup"] = wf.store.export()
                st.session_state["_prepared_full_backup_at"] = now()
            backup = st.session_state.get("_prepared_full_backup")
            if backup:
                st.caption("Backup snapshot prepared (UTC): " + st.session_state["_prepared_full_backup_at"])
                st.download_button(
                    "Download forecasts, grades, model and board", backup,
                    "sports_lab_workspace.json", "application/json",
                )
            st.caption("Preparing a full backup downloads the workspace once. Browsing this panel does not download the database.")

            uploaded = st.file_uploader(
                "Restore full workspace",
                type=["json"],
                key="full_restore",
            )

            if st.button(
                "Restore missing workspace records",
                disabled=uploaded is None,
            ):
                try:
                    if uploaded.size > 50 * 1024 * 1024:
                        raise ValueError(
                            "Maximum backup size is 50 MB."
                        )

                    count = wf.store.restore(
                        json.loads(uploaded.getvalue())
                    )

                    restored_board = wf.store.get("board", "board")
                    if restored_board:
                        st.session_state.update(validate_board(restored_board))
                    restored_count = len(wf.store.items("forecast"))
                    st.success(f"Checked {count} records. {restored_count} saved forecasts available. "
                               "Open Results to view earlier picks. No browser refresh needed.")

                except Exception as error:
                    st.error(str(error))

    if mode == "settings":
        projection_v2.render_backtest_panel(wf.store, st)
    if (mode == "settings" or rows) and st.checkbox("Show calculated board table", key="show_calculated_board_table"):
        saved_index = forecast_index(saved_forecast_records(wf.store,combo_clock())) if rows else {}
        calculated = wf.board(
            [card for card in preparation_rows(rows)
             if saved_prediction(saved_index, card)],
            wf.e["current_season"]()) if rows else []
        st.session_state["calculated_board"] = calculated

        calculated = st.session_state.get(
            "calculated_board",
            [],
        )

        if calculated:
            frame = pd.DataFrame(calculated)

            if "Ranking score" in frame:
                frame = frame.sort_values(
                    "Ranking score",
                    ascending=False,
                    na_position="last",
                )

            st.dataframe(
                frame,
                hide_index=True,
                use_container_width=True,
            )

            st.download_button(
                "Download calculated board",
                frame.to_csv(index=False),
                "nba_calculated_board.csv",
                "text/csv",
            )

            st.caption(
                "Rank uses projected distance from the line "
                "divided by recent stat variability. "
                "It is not a calibrated win probability "
                "or a profit ranking. Unavailable players "
                "stay visible with the reason; supported "
                "calculations receive MORE or LESS."
            )

    if mode == "settings":
        return

    with st.expander("PrizePicks estimate accuracy", expanded=False):
        st.caption("Compare saved pregame estimates with actual results. Line types stay separate; Unverified means the original tier was not confirmed. These estimates are experimental.")
        calibration = wf.probability_calibration()
        if calibration:
            calibration_frame = pd.DataFrame(calibration)
            st.markdown(compact_audit_table(calibration, [
                ('Tier', 'Line type'), ('Predicted bucket', 'Estimated range'),
                ('Decided', 'Decided'), ('Hits', 'Wins'), ('Misses', 'Losses'),
                ('Actual hit rate', 'Actual hit rate')]), unsafe_allow_html=True)
            st.caption("Hit rate = wins ÷ (wins + losses). Small groups are uncertain; ties, DNP and pending picks are excluded.")
            with st.expander("Sample size and uncertainty"):
                st.markdown(compact_audit_table(calibration, [
                    ('Tier', 'Line type'), ('Predicted bucket', 'Estimated range'),
                    ('Average predicted (decided)', 'Average estimate'),
                    ('Actual 95% interval', '95% interval'), ('Forecasts', 'All picks'),
                    ('Ties', 'Ties'), ('DNP', 'DNP'), ('Pending', 'Pending')]), unsafe_allow_html=True)
            st.download_button("Download estimate accuracy CSV", calibration_frame.to_csv(index=False),
                               "prizepicks_probability_audit.csv", "text/csv")
        else:
            st.info("No saved PrizePicks estimates to compare yet. Missing historical percentages are not invented.")

    with st.expander("Paper performance by platform", expanded=False):
        st.caption("Hypothetical performance of frozen picks. The direction benchmark and returns using saved prices are shown separately.")
        roi_rows = wf.model_roi_rows()
        if not roi_rows:
            st.info("No paper results yet. Saved forecasts populate this section as games finish.")
        else:
            frame = pd.DataFrame(roi_rows)
            for platform, group in frame.groupby("Platform"):
                title = {'prizepicks': 'PrizePicks', 'draftkings': 'DraftKings', 'kalshi': 'Kalshi'}.get(str(platform), str(platform))
                st.markdown('#### ' + title)
                stake = float(group["Benchmark stake (units)"].sum())
                profit = float(group["Benchmark profit (units)"].sum())
                metrics = st.columns(3)
                metrics[0].metric("Benchmark picks", int(stake))
                metrics[1].metric("Net benchmark units", f"{profit:+.1f}")
                metrics[2].metric("Even-money benchmark", f"{profit / stake:.1%}" if stake else "—")
                st.caption("Direction benchmark: +1 unit per win, −1 per loss. This is not a platform payout.")
                priced = group[group["Paper settled"]]
                cash_cost = float(priced["Priced paper cost ($)"].sum())
                cash_profit = float(priced["Priced paper profit ($)"].sum())
                if cash_cost:
                    metrics = st.columns(3)
                    metrics[0].metric("Priced settled picks", len(priced))
                    metrics[1].metric("Paper profit", f"${cash_profit:+.2f}")
                    metrics[2].metric("Priced paper ROI", f"{cash_profit / cash_cost:.1%}")
                else:
                    st.info("Priced paper ROI unavailable — no settled entries with a usable saved cost. This does not mean a 0% return.")
            with st.expander("Individual paper results"):
                platform = st.selectbox("Paper platform", ['All platforms'] + sorted(frame['Platform'].unique().tolist()), key='paper_platform')
                detail = frame if platform == 'All platforms' else frame[frame['Platform'] == platform]
                detail = detail.copy()
                detail['Stat'] = detail['Stat'].map(compact_result_stat)
                detail['Benchmark profit (units)'] = detail['Benchmark profit (units)'].map(lambda value: f'{float(value):+.1f}')
                pages = max(1, math.ceil(len(detail) / 50))
                if st.session_state.get('_paper_filter') != platform or int(st.session_state.get('paper_page', 1)) > pages:
                    st.session_state.pop('paper_page', None)
                    st.session_state['_paper_filter'] = platform
                page = int(st.number_input('Paper results page', min_value=1, max_value=pages, value=1, step=1, key='paper_page'))
                st.markdown(compact_audit_table(detail.iloc[(page-1)*50:page*50].to_dict('records'), [
                    ('Player', 'Player'), ('Stat', 'Prop'), ('Line', 'Line'),
                    ('Model side', 'Pick'), ('Result', 'Result'),
                    ('Benchmark profit (units)', 'Net units'), ('Platform', 'Platform')]), unsafe_allow_html=True)
                st.caption(f'{len(detail)} matching picks · up to 50 per page. Internal IDs and pricing details remain in the CSV.')
            st.download_button("Download full paper performance CSV", frame.to_csv(index=False),
                               "model_paper_roi.csv", "text/csv")

        st.caption(
            "The 1:1 benchmark compares model directions; "
            "it is not a PrizePicks payout. DraftKings "
            "priced paper ROI uses a captured same-line "
            "price and flat $1 stake. Kalshi uses one "
            "hypothetical contract, verified displayed "
            "depth and an estimated taker fee; its "
            "official final value handles fair-price "
            "settlements. Missing or stale prices are "
            "never invented. PrizePicks entry ROI remains "
            "separate until a multi-pick entry and "
            "payout rules are frozen."
        )


# ================= STREAMLIT APPLICATION =================

from datetime import datetime, timedelta, timezone
from pathlib import Path
import html
import json
import re
import sqlite3
import unicodedata

import pandas as pd
import requests
import streamlit as st
import streamlit.components.v1 as components


st.set_page_config(
    page_title="Elite Individual Analytics Lab",
    page_icon="🎯",
    layout="wide",
)

# Keep native controls readable even when the browser selected a light theme.
st.markdown("""<style id="sports-lab-readable-controls">
[data-baseweb="popover"] [role="listbox"] {background:#102234!important;border:1px solid #45647c;border-radius:10px;color:#f1f6fc!important;}
[data-baseweb="popover"] [role="option"] {background:#102234!important;color:#f1f6fc!important;font-size:14px;}
[data-baseweb="popover"] [role="option"]:hover,[data-baseweb="popover"] [role="option"][aria-selected="true"] {background:#24465b!important;color:#fff!important;}

[data-testid="stHeader"] {background:#07121f !important;color:#f3f8ff !important;}
[data-testid="stToolbar"] button, [data-testid="stMainMenu"] button {
 color:#f3f8ff !important;background:#142536 !important;}
.stApp [data-testid="stAlertContainer"], .stApp [data-testid="stAlert"] {
 background:#15283a !important;color:#f3f8ff !important;border-radius:12px;}
.stApp [data-testid="stAlertContainer"] p,
.stApp [data-testid="stAlertContainer"] li,
.stApp [data-testid="stAlertContainer"] span,
.stApp [data-testid="stAlert"] p,
.stApp [data-testid="stAlert"] a {color:#f3f8ff !important;}
.stApp [data-testid="stDownloadButton"] button,
.stApp [data-testid="stButton"] button,
.stApp [data-testid="stFormSubmitButton"] button {
 background:#142536 !important;color:#f3f8ff !important;border:1px solid #63829c !important;}
.stApp [data-testid="stDownloadButton"] button p,
.stApp [data-testid="stButton"] button p {color:inherit !important;}
.stApp button:disabled {opacity:.55;}
.stApp [data-testid="stTextInput"] input,
.stApp [data-testid="stNumberInput"] input,
.stApp [data-testid="stTextArea"] textarea,
.stApp [data-baseweb="select"] > div {
 background:#142536 !important;color:#f3f8ff !important;}
.stApp input::placeholder, .stApp textarea::placeholder {color:#b6c7d7 !important;}
.stApp [data-testid="stExpander"] details,
.stApp [data-testid="stFileUploaderDropzone"] {
 background:#102234 !important;color:#f3f8ff !important;}
.stApp [data-testid="stFileUploader"] button,
.stApp [data-testid="stFileUploaderDropzone"] button,
.stApp [data-testid="stFileUploaderDropzoneButton"],
.stApp [data-testid="stNumberInput"] button {
 background:#142536 !important;color:#f3f8ff !important;
 border:1px solid #63829c !important;border-radius:10px;}
.stApp [data-testid="stFileUploader"] button:hover {
 background:#203e55 !important;border-color:#37d6f7 !important;}
.stApp [data-testid="stFileUploader"] button p,
.stApp [data-testid="stFileUploader"] button span,
.stApp [data-testid="stFileUploader"] button svg,
.stApp [data-testid="stFileUploaderDropzone"] p,
.stApp [data-testid="stFileUploaderDropzone"] span,
.stApp [data-testid="stFileUploaderDropzone"] small,
.stApp [data-testid="stFileUploaderFileName"],
.stApp [data-testid="stFileUploaderFileData"] small {
 color:#f3f8ff !important;}
.stApp [data-testid="stTextInput"] [data-baseweb="base-input"],
.stApp [data-testid="stNumberInput"] [data-baseweb="base-input"],
.stApp [data-testid="stFileUploaderFile"] {
 background:#142536 !important;color:#f3f8ff !important;}
</style>""", unsafe_allow_html=True)

BASE = "https://api.oddspapi.io/v4"
BOOKS = ("prizepicks",)

ESPN_BASE = (
    "https://site.api.espn.com/apis/site/v2/"
    "sports/basketball/nba/"
)

HISTORY_DB = Path("sports_lab_history.sqlite3")


def setting(name, default=""):
    import os

    if os.getenv(name):
        return os.environ[name]

    try:
        return st.secrets.get(name, default)
    except Exception:
        return default


# ---------------- ODDS CONNECTION ----------------

def odds_cache_key(path, params, api_key=None):
    credential = api_key if api_key is not None else setting('ODDS_API_KEY','')
    return hashlib.sha256(encode([hashlib.sha256(credential.encode()).hexdigest(),path,params]).encode()).hexdigest()


def odds_daily_cap():
    try:return max(1,min(100,int(setting('ODDSPAPI_DAILY_REQUEST_CAP','34'))))
    except (ValueError,TypeError):return 34


def odds_account_snapshot(store, force=False, reference=None):
    """Unmetered account endpoint. Persist only quota numbers, never credentials."""
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    credential=setting('ODDS_API_KEY','')
    if not credential:raise ValueError('Set ODDS_API_KEY in Streamlit Secrets.')
    fingerprint=hashlib.sha256(credential.encode()).hexdigest()
    cached=store.get('odds_status','account') or {}
    stamp=utc_timestamp(cached.get('checked_at'))
    if (not force and cached.get('credential')==fingerprint and pd.notna(stamp)
            and cached.get('month')==current.strftime('%Y-%m')
            and 0 <= (current-stamp).total_seconds()<3600):return cached
    # A separate lease keeps this unmetered call from stampeding across workers.
    lease=store.query('INSERT INTO sports_records VALUES (?,?,?,?) '
        'ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload,updated=excluded.updated '
        'WHERE sports_records.updated<? RETURNING key',
        ('odds_lock','account','{}',current.isoformat(),(current-pd.Timedelta(seconds=90)).isoformat()),fetch=True)
    if not lease:raise ValueError('Account usage check already running; saved lines retained.')
    try:
        try:response=requests.get(BASE+'/account',params={'apiKey':credential},timeout=25)
        except requests.RequestException:raise ValueError('Account usage unavailable; paid downloads paused.') from None
        if response.status_code!=200:raise ValueError('Account usage unavailable; paid downloads paused.')
        try:
            payload=response.json()
            subscriptions=[s for s in payload.get('subscriptions',[]) if s.get('is_active') is True]
            selected=[s for s in subscriptions if s.get('subscription_id')==payload.get('current_subscription_id')]
            subscription=(selected if selected else subscriptions)
            if len(subscription)!=1:raise ValueError()
            count=subscription[0]['request_count'];limit=subscription[0]['request_limit']
            if type(count) is not int or type(limit) is not int or count<0 or limit<0:raise ValueError()
        except (ValueError,TypeError,KeyError,AttributeError):
            raise ValueError('Account quota response unrecognized; paid downloads paused.') from None
        snapshot={'credential':fingerprint,'checked_at':current.isoformat(),'month':current.strftime('%Y-%m'),
            'used':count,'limit':limit,'reset_at':(current.normalize()+pd.offsets.MonthBegin(1)).isoformat()}
        # Reconciliation can raise the local count, never lower reservations made
        # concurrently or refunds that the provider has not confirmed yet.
        budget_key=snapshot['month']+':oddspapi:'+fingerprint[:16]
        store.query('INSERT INTO sports_records VALUES (?,?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET '
            'payload=CASE WHEN CAST(sports_records.payload AS INTEGER)<CAST(excluded.payload AS INTEGER) '
            'THEN excluded.payload ELSE sports_records.payload END RETURNING payload',
            ('request_budget',budget_key,str(count),current.isoformat()),fetch=True)
        store.put('odds_status','account',snapshot)
        return snapshot
    finally:store.query('DELETE FROM sports_records WHERE namespace=? AND key=?',('odds_lock','account'))


def odds_monthly_budget(store, account, reference=None):
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    if account.get('month')!=current.strftime('%Y-%m'):raise ValueError('New month: check account usage before downloading.')
    cap=account['limit']
    configured=setting('ODDSPAPI_MONTHLY_REQUEST_CAP','')
    if configured:
        try:cap=min(cap,max(0,int(configured)))
        except (ValueError,TypeError):raise ValueError('Invalid monthly request cap.') from None
    budget_key=account['month']+':oddspapi:'+account['credential'][:16]
    used=max(account['used'],int(store.get('request_budget',budget_key,account['used'])))
    remaining=max(0,cap-used)
    days=(current.normalize()+pd.offsets.MonthBegin(1)-current.normalize()).days
    today=int(store.get('request_budget',slate_day(current)+':oddspapi',0))
    # Include today's spending to avoid repeatedly shrinking today's allocation.
    daily=min(odds_daily_cap(),max(1,(remaining+today)//max(1,days))) if remaining else 0
    return {'key':budget_key,'limit':cap,'used':used,'remaining':remaining,'daily_cap':daily,
            'days_remaining':days,'reset_at':account['reset_at'],'checked_at':account['checked_at']}


def reserve_odds_request(store, reference=None):
    from daily_capture import require_capture
    day=slate_day(reference)
    require_capture(store,day)
    key=day+':oddspapi'
    account=odds_account_snapshot(store,reference=reference)
    monthly=odds_monthly_budget(store,account,reference)
    cap=monthly['daily_cap']
    if not cap:raise ValueError('Monthly OddsPAPI allowance exhausted; use saved or manually entered lines.')
    caps=store.query('INSERT INTO sports_records VALUES (?,?,?,?) '
        'ON CONFLICT(namespace,key) DO UPDATE SET payload=CASE '
        'WHEN CAST(sports_records.payload AS INTEGER)>CAST(excluded.payload AS INTEGER) '
        'THEN excluded.payload ELSE sports_records.payload END RETURNING payload',
        ('request_budget',day+':oddspapi_cap',str(cap),now()),fetch=True)
    cap=min(cap,int(caps[0][0]))
    # Migrate today's old worker reservations conservatively. Earlier manual
    # downloads were not counted; this cannot reconstruct the provider quota.
    old=store.get('automation',day) or {}
    initial=max(0,int(old.get('odds_requests',0)))
    store.query('INSERT INTO sports_records VALUES (?,?,?,?) ON CONFLICT(namespace,key) DO NOTHING',
        ('request_budget',key,str(min(initial,cap)),now()))
    rows=store.query('UPDATE sports_records SET payload=CAST(CAST(payload AS INTEGER)+1 AS TEXT),updated=? '
        'WHERE namespace=? AND key=? AND CAST(payload AS INTEGER)<? RETURNING payload',
        (now(),'request_budget',key,cap),fetch=True)
    if not rows:raise ValueError('Daily OddsPAPI request guard reached; saved lines retained.')
    reserved=store.query('UPDATE sports_records SET payload=CAST(CAST(payload AS INTEGER)+1 AS TEXT),updated=? '
        'WHERE namespace=? AND key=? AND CAST(payload AS INTEGER)<? RETURNING payload',
        (now(),'request_budget',monthly['key'],monthly['limit']),fetch=True)
    if not reserved:raise ValueError('Monthly OddsPAPI allowance exhausted; use saved or manually entered lines.')
    return int(rows[0][0])


def api_get(path, params, force=False):
    key=setting('ODDS_API_KEY','')
    if not key:raise ValueError('Set ODDS_API_KEY in Streamlit Secrets.')
    store=globals().get('workflow_store')
    if store is None or not hasattr(store,'query'):
        raise ValueError('Permanent storage is required before downloading odds.')
    if path=='/account':return odds_account_snapshot(store,force=force)
    cache_key=odds_cache_key(path,params,key)
    cache=store.get('odds_cache',cache_key) or {}
    stamp=utc_timestamp(cache.get('fetched_at'))
    current=pd.Timestamp.now(tz='UTC')
    # Reuse each successful paid response for the whole Pacific slate day.
    # The source timestamp remains unchanged: consumers must still distinguish
    # a cached line from a verified current offer. An explicit force refresh
    # is allowed only through the existing shared quota reservation.
    paid_slate_cache = path not in ('/markets', '/fixtures')
    same_slate = (pd.notna(stamp) and
        stamp.tz_convert(SLATE_TIMEZONE).date() == current.tz_convert(SLATE_TIMEZONE).date())
    ttl={'/markets':86400,'/fixtures':1800}.get(path,900)
    if 'payload' in cache and pd.notna(stamp) and (
        same_slate or
        (not paid_slate_cache and 0 <= (current-stamp).total_seconds()<ttl)):
        return cache['payload']
    paused=store.get('odds_status','provider') or {}
    resume=utc_timestamp(paused.get('resume_after'))
    if pd.notna(resume) and current<resume:
        raise ValueError('OddsPAPI downloads paused after an account or rate-limit error; cached lines retained.')
    attempted=utc_timestamp(cache.get('failed_at'))
    if pd.notna(attempted) and slate_day(attempted)==slate_day(current):
        raise ValueError('OddsPAPI request is cooling down after an error; saved lines retained.')
    cutoff=(current-pd.Timedelta(seconds=120)).isoformat()
    locked=store.query('INSERT INTO sports_records VALUES (?,?,?,?) '
        'ON CONFLICT(namespace,key) DO UPDATE SET payload=excluded.payload,updated=excluded.updated '
        'WHERE sports_records.updated<? RETURNING key',
        ('odds_lock',cache_key,'{}',now(),cutoff),fetch=True)
    if not locked:raise ValueError('Another worker is updating these lines; saved lines retained.')
    try:
        reserve_odds_request(store)
        try:
            response=requests.get(BASE+path,params={**params,'apiKey':key},timeout=60)
        except requests.RequestException:
            raise ValueError('Unable to connect to OddsPAPI.') from None
        if response.status_code!=200:
            if response.status_code in (401,402,403,429):
                store.put('odds_status','provider',{'http_status':response.status_code,
                    'resume_after':(current+pd.Timedelta(hours=1)).isoformat()})
            raise ValueError(f'OddsPAPI {path}: HTTP {response.status_code}.')
        try:payload=response.json()
        except ValueError:raise ValueError('OddsPAPI returned invalid JSON.') from None
        if not isinstance(payload,(dict,list)):
            raise ValueError('OddsPAPI returned an invalid response structure.')
        store.put('odds_cache',cache_key,{'path':path,'params':params,'fetched_at':now(),'payload':payload})
        return payload
    except ValueError:
        store.put('odds_cache',cache_key,dict(cache,failed_at=now(),path=path,params=params))
        raise
    finally:
        store.query('DELETE FROM sports_records WHERE namespace=? AND key=?',('odds_lock',cache_key))


def batch_fixture_objects(payload):
    """Accept common documented collection envelopes; do not invent fixture IDs."""
    if isinstance(payload,list):items=payload
    elif isinstance(payload,dict):
        if payload.get('fixtureId'):items=[payload]
        else:
            items=next((payload[k] for k in ('fixtures','events','data') if isinstance(payload.get(k),list)),None)
            if items is None and payload and all(isinstance(v,dict) and v.get('fixtureId') for v in payload.values()):items=list(payload.values())
            if items is None:raise ValueError('League response structure not recognized.')
    else:raise ValueError('League response structure not recognized.')
    if any(not isinstance(v,dict) or not v.get('fixtureId') or not isinstance(v.get('bookmakerOdds'),dict) for v in items):
        raise ValueError('League response lacks fixture identities or odds.')
    return items


def batch_verified_games(wf, reference=None):
    games=[]
    for _,game in wf.store.items('odds_fixture'):
        if not game.get('tournamentId') or not today_pregame(game.get('startTime'),reference):continue
        card={'Game':str(game.get('participant1Name',''))+' vs '+str(game.get('participant2Name','')),
              'Start (UTC)':game['startTime']}
        try:
            event,_=wf.event_for(card)
            if event.get('id') and (event.get('status') or {}).get('type',{}).get('state')=='pre':games.append(game)
        except (ValueError,KeyError,TypeError):continue
    return games


def probe_batch_odds(wf):
    """At most one guarded PrizePicks league probe per account/month."""
    account=odds_account_snapshot(wf.store,force=True)
    monthly=odds_monthly_budget(wf.store,account)
    report={'quota':{k:monthly[k] for k in ('limit','used','remaining','daily_cap','reset_at')},'checked_at':now()}
    games=batch_verified_games(wf)
    if not games:
        report['batch']='No saved upcoming fixtures matched the ESPN NBA schedule; no paid probe made.';return report
    tournaments={str(g['tournamentId']) for g in games}
    if len(tournaments)>3:
        report['batch']='More than three verified league IDs; no paid probe made.';return report
    marker='batch-probe:'+account['month']+':'+account['credential'][:16]
    inserted=wf.store.query('INSERT INTO sports_records VALUES (?,?,?,?) ON CONFLICT(namespace,key) DO NOTHING RETURNING key',
        ('odds_status',marker,encode({'attempted_at':now()}),now()),fetch=True)
    if not inserted:
        report['batch']=wf.store.get('odds_status',marker);return report
    result={'attempted_at':now(),'bookmaker':'prizepicks','tournament':','.join(sorted(tournaments))}
    try:
        params={'tournamentIds':result['tournament'],'bookmaker':'prizepicks','language':'en','verbosity':3}
        payload=api_get('/odds-by-tournaments',params)
        fixtures=batch_fixture_objects(payload)
        known={str(g['fixtureId']) for g in games}
        named=0;matched=0
        for fixture in fixtures:
            if str(fixture['fixtureId']) in known:matched+=1
            book=fixture['bookmakerOdds'].get('prizepicks') or {}
            for market in (book.get('markets') or {}).values():
                for outcome in (market.get('outcomes') or {}).values():
                    for player in (outcome.get('players') or {}).values():
                        if player.get('active') is True and player.get('playerName'):named+=1
        result.update(state='received',fixtures=len(fixtures),matched_saved_fixtures=matched,named_prop_outcomes=named,
            note='Coverage probe only. Native tiers, offered sides and Fantasy coverage still require validation before automatic replacement.')
    except ValueError as error:
        result.update(state='unavailable',note=str(error))
    wf.store.put('odds_status',marker,result)
    wf.store.put('odds_status','batch_probe',result)
    report['batch']=result
    return report


def odds_fixture_params(fixture_id):
    return {'fixtureId':str(fixture_id),'bookmakers':','.join(BOOKS),'language':'en','verbosity':3}


def line_freshness(card, reference=None, refresh_checks=None, allow_daily_capture=False):
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    if not today_pregame(card.get('Start (UTC)'),current):return not allow_daily_capture,'Saved pregame record; game started or outside today.'
    field='Tier Fetched At' if card.get('Tier Source')=='prizepicksapi.com' else 'Odds checked (UTC)'
    stamp=utc_timestamp(card.get(field))
    observed=utc_timestamp(card.get('Tier Observed At'))
    if card.get('Tier Source')=='prizepicksapi.com' and pd.notna(observed) and pd.notna(stamp):stamp=min(stamp,observed)
    check=(refresh_checks or {}).get(str(card.get('Fixture ID'))) or {}
    attempted=utc_timestamp(check.get('attempted_at'))
    if pd.notna(attempted) and (pd.isna(stamp) or attempted>stamp):
        if check.get('state')=='retained':
            return False,'Required game line check did not complete; review needed.'
        if card.get('Tier Source')=='prizepicksapi.com':
            return False,'Native tier line predates the latest game change/check; verify PrizePicks.'
    limit=1800 if (utc_timestamp(card.get('Start (UTC)'))-current).total_seconds()<=3600 else 7200
    if pd.isna(stamp):
        return False,'Quote capture time is missing; verify the exact offered line.'
    age=(current-stamp).total_seconds()
    captured=stamp.tz_convert('America/Los_Angeles')
    if (allow_daily_capture and age>=0 and captured.hour>=12
            and captured.date()==current.tz_convert('America/Los_Angeles').date()):
        return True,'Saved quote captured '+captured.strftime('%b %d, %I:%M %p PT')+'; daily board retained. Confirm the posted line before playing.'
    if not 0 <= age<=limit:
        captured=stamp.tz_convert('America/Los_Angeles').strftime('%b %d, %I:%M %p PT')
        return False,'Saved quote captured '+captured+'; current offer is unverified. Browsing keeps the daily cache and makes no paid refresh.'
    return True,'Line source checked '+stamp.tz_convert('America/Los_Angeles').strftime('%I:%M %p PT')+'.'


def odds_refresh_plan(board,health,previous,attempts,reference=None):
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    grouped={}
    for c in board.get('v4_rows') or []:
        if c.get('Fixture ID') and c.get('Line Source')!='Manual confirmation' and today_pregame(c.get('Start (UTC)'),current):
            grouped.setdefault(str(c['Fixture ID']),[]).append(c)
    plan=[]
    for fixture,cards in grouped.items():
        attempted=utc_timestamp((attempts.get(fixture) or {}).get('attempted_at'))
        if pd.notna(attempted) and (current-attempted).total_seconds()<900:continue
        changes=[]
        for c in cards:
            name=player_health_key(c);new=(health.get('players') or {}).get(name) or {}
            old=(previous.get('players') or {}).get(name) or {}
            if (new.get('injuries_available') and old.get('injuries_available') and
                (sorted(new.get('statuses') or [])!=sorted(old.get('statuses') or []) or
                 new.get('blocked')!=old.get('blocked'))):changes.append(name)
        start=min(utc_timestamp(c['Start (UTC)']) for c in cards)
        quote_times=[utc_timestamp(c.get('Odds checked (UTC)')) for c in cards if c.get('Tier Source')!='prizepicksapi.com']
        last=max([v for v in quote_times if pd.notna(v)],default=pd.NaT)
        age=(current-last).total_seconds() if pd.notna(last) else float('inf')
        if changes or (0<(start-current).total_seconds()<=3600 and age>=900):
            plan.append({'fixture':fixture,'reason':'Player status changed' if changes else 'Pregame line check',
                         'start':start.isoformat(),'quote_age':age,'priority':0 if changes else 1})
    return sorted(plan,key=lambda item:(item['priority'],item['start'],-item['quote_age'],item['fixture']))[:3]


def refresh_saved_game_lines(wf,board,previous_health,health):
    plan=odds_refresh_plan(board,health,previous_health,dict(wf.store.items('odds_refresh')))
    report=[]
    if not plan:return board,report
    catalog=market_catalog()
    for item in plan:
        fixture=item['fixture'];attempt=dict(item,attempted_at=now(),state='pending')
        wf.store.put('odds_refresh',fixture,attempt)
        try:
            representative=next(c for c in board['v4_rows'] if str(c.get('Fixture ID'))==fixture)
            # Cached provider fixture metadata was captured when this game was imported.
            game=wf.store.get('odds_fixture',fixture)
            if not game:raise ValueError('Fixture metadata unavailable; wait for the next schedule download.')
            rows,summaries=decode_game(game,game_odds(fixture,force=True),catalog)
            if not rows:raise ValueError('No active lines returned; saved board retained.')
            board['v4_rows']=merge_scan_rows(board.get('v4_rows',[]),rows,{fixture})
            board['v4_scan_at']=now()
            attempt.update(state='updated',lines=len(rows))
        except (ValueError,KeyError,TypeError) as error:
            attempt.update(state='retained',note=str(error))
        wf.store.put('odds_refresh',fixture,attempt);report.append(attempt)
    wf.store.put('board','board',board)
    return board,report


MANUAL_STATS = ('Points','Rebounds','Assists','Steals','Blocks','Turnovers','3 Point FG',
    'Points + Rebounds','Points + Assists','Assists + Rebounds',
    'Points + Assists + Rebounds','Blocks + Steals','Fantasy Score')


def manual_games(fetch, reference=None):
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    begin=pd.Timestamp(slate_day(current),tz=SLATE_TIMEZONE)
    dates=begin.strftime('%Y%m%d')+'-'+(begin+pd.DateOffset(days=1)).strftime('%Y%m%d')
    data=fetch(ESPN_BASE+'scoreboard',{'dates':dates,'limit':1000},ttl_seconds=300)
    games=[]
    for event in data.get('events',[]):
        if not today_pregame(event.get('date'),current):continue
        if (event.get('status') or {}).get('type',{}).get('state')!='pre':continue
        for competition in event.get('competitions',[]):
            teams=[c.get('team') or {} for c in competition.get('competitors',[])]
            if len(teams)!=2 or any(not t.get('id') or not t.get('displayName') for t in teams):continue
            games.append({'id':str(event['id']),'start':event['date'],'teams':teams,
                'game':' vs '.join(t['displayName'] for t in teams)})
    return games


def manual_line_cards(wf, game, entries, confirmed, reference=None):
    """Validate the entire upload before changing the saved board."""
    current=pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    if not confirmed:raise ValueError('Confirm the exact current lines, tiers and available directions in PrizePicks.')
    if not today_pregame(game.get('start'),current):raise ValueError('Only upcoming games today can be imported.')
    if not entries or len(entries)>50:raise ValueError('Enter between 1 and 50 lines at a time.')
    board=wf.store.get('board','board') or {}
    rows=[];seen=set()
    for entry in entries:
        if not isinstance(entry.get('Player'),str) or not entry['Player'].strip():raise ValueError('Choose a roster player for every line.')
        stat=entry.get('Stat');tier=entry.get('Tier');sides=entry.get('Sides')
        if stat not in MANUAL_STATS or tier not in ('Standard','Goblin','Demon') or sides not in ('MORE','LESS','BOTH'):
            raise ValueError('Each line needs a supported stat, actual tier and offered directions.')
        line=numeric_line(entry.get('Line'))
        if line is None or line<=0:raise ValueError('Enter the actual positive line shown by PrizePicks.')
        card={'Game':game['game'],'Fixture ID':'espn:'+str(game['id']),'Start (UTC)':game['start'],
            'Platform':'prizepicks','Player':str(entry.get('Player','')).strip(),'Stat':stat,
            'Stat Key':'fantasy_score' if stat=='Fantasy Score' else stat.lower().replace(' ','_'),
            'Period':'result','Line':line,'Raw Handicap':line,'Direction':sides if sides!='BOTH' else 'MORE',
            'Available Sides':['MORE','LESS'] if sides=='BOTH' else [sides],
            'Line Status':'Manually confirmed by user','Line Type':tier,'Odds':None,
            'Market ID':'manual:'+stat,'Outcome ID':'manual','Player ID':'', 'Decoded':True,
            'Line Source':'Manual confirmation','Odds checked (UTC)':current.isoformat(),
            'Manual observed at':current.isoformat()}
        event,competition=wf.event_for(card)
        if str(event.get('id'))!=str(game['id']) or (event.get('status') or {}).get('type',{}).get('state')!='pre':
            raise ValueError('Game identity or pregame status could not be confirmed.')
        team,athlete,_=wf.player(card)
        if str(team.get('id')) not in {str(t['id']) for t in game['teams']} or not athlete.get('id'):
            raise ValueError('Player must uniquely match this game’s current roster.')
        card['Player']=athlete['displayName'];card['Player ID']=str(athlete['id'])
        # Reuse a uniquely verified provider game identity when present, so
        # existing exact-market forecasts and audit history can be found.
        fixtures={str(c['Fixture ID']) for c in board.get('v4_rows') or []
            if str(c.get('Fixture ID','')).startswith('espn:') is False
            and {wf.e['engine_team_key'](v) for v in str(c.get('Game','')).split(' vs ')}
                == {wf.e['engine_team_key'](v) for v in game['game'].split(' vs ')}
            and pd.notna(utc_timestamp(c.get('Start (UTC)')))
            and abs((utc_timestamp(c['Start (UTC)'])-utc_timestamp(game['start'])).total_seconds())<=900}
        if len(fixtures)==1:card['Fixture ID']=next(iter(fixtures))
        signature=market_signature(card)
        if signature in seen:raise ValueError('Duplicate player/stat/line in this import; remove the extra row.')
        seen.add(signature);rows.append(card)
    return rows


def import_manual_lines(wf, game, entries, confirmed):
    cards=manual_line_cards(wf,game,entries,confirmed)
    # Validation may take time; never stamp a line after its recorded start.
    if any(not today_pregame(c['Start (UTC)']) for c in cards):raise ValueError('Game started during validation; no lines imported.')
    board=wf.store.get('board','board') or dict(v4_rows=[],v4_summary=[],v4_errors=[],v4_scan_at=None)
    replacements={market_signature(c) for c in cards}
    board['v4_rows']=[c for c in board.get('v4_rows',[]) if market_signature(c) not in replacements]+cards
    wf.store.put('board','board',board)
    # Only the imported lines are calculated. No OddsPAPI endpoint is involved.
    outcomes=wf.board(cards,current_season())
    health=wf.store.get('health',slate_day()) or {'players':{}}
    health.setdefault('players',{})
    for card in cards:
        key=player_health_key(card)
        try:
            team,athlete,roster_time=wf.player(card)
            availability=wf.availability(str(athlete['id']),str(team['id']))
            statuses=sorted({str(v.get('status') or 'Unknown') for v in availability.get('entries') or []})
            health['players'][key]={'player_id':str(athlete['id']),'team_id':str(team['id']),
                'checked_at':now(),'roster_checked_at':roster_time,'injuries_available':bool(availability.get('available')),
                'statuses':statuses,'blocked':any(s.lower() in ('out','suspended') for s in statuses)}
        except Exception:
            health['players'][key]={'checked_at':now(),'injuries_available':False,'blocked':True,
                'note':'Roster or injury check unavailable; no combo eligibility granted.'}
    wf.store.put('health',slate_day(),health)
    update_combos(wf.store,generate=True)
    return cards,outcomes


def render_manual_import(wf, st):
    with st.expander('Enter current PrizePicks lines — no odds requests'):
        st.caption('Copy lines from PrizePicks. This imports only what you enter; it does not claim full-board coverage. ESPN checks the game and roster. Normal projection and combo checks still apply.')
        if st.button('Load today’s upcoming games',key='manual_games_load'):
            try:st.session_state['_manual_games']=manual_games(saved_fetch)
            except Exception:st.warning('ESPN schedule unavailable. No lines imported.')
        games=st.session_state.get('_manual_games') or []
        if not games:
            st.caption('Load games first. No upcoming games means imports are closed for today.')
            return
        labels=[g['game']+' · '+utc_timestamp(g['start']).tz_convert(SLATE_TIMEZONE).strftime('%I:%M %p PT') for g in games]
        label=st.selectbox('Game',labels,key='manual_game_choice')
        game=games[labels.index(label)]
        if st.button('Load players for this game',key='manual_players_load'):
            try:
                names=[]
                for team in game['teams']:
                    roster=saved_fetch(ESPN_BASE+f"teams/{team['id']}/roster",{},ttl_seconds=300)
                    names.extend(a['displayName'] for a in roster.get('athletes',[]) if a.get('displayName'))
                st.session_state['_manual_roster']={'event':game['id'],'names':sorted(set(names))}
            except Exception:st.warning('Roster unavailable. No lines imported.')
        roster=st.session_state.get('_manual_roster') or {}
        if roster.get('event')!=game['id'] or not roster.get('names'):return
        st.caption('Add one row per actual line. BOTH means PrizePicks offers both MORE and LESS for that exact line. Fantasy Score requires its own posted line.')
        with st.form('manual_lines_form'):
            edited=st.data_editor(pd.DataFrame([{'Player':None,'Stat':None,'Line':None,'Tier':None,'Sides':None}]),
                column_config={
                    'Player':st.column_config.SelectboxColumn(options=roster['names'],required=True),
                    'Stat':st.column_config.SelectboxColumn(options=list(MANUAL_STATS),required=True),
                    'Line':st.column_config.NumberColumn(min_value=.1,max_value=1000.0,step=.5,required=True),
                    'Tier':st.column_config.SelectboxColumn(options=['Standard','Goblin','Demon'],required=True),
                    'Sides':st.column_config.SelectboxColumn(options=['MORE','LESS','BOTH'],required=True)},
                num_rows='dynamic',hide_index=True,key='manual_rows_'+game['id'],use_container_width=True)
            confirmed=st.checkbox('I just checked these exact pregame lines, tiers and available directions in PrizePicks.',key='manual_confirm')
            submit=st.form_submit_button('Import and calculate these lines')
        if submit:
            try:
                with st.spinner('Checking players and calculating your entered lines…'):
                    cards,outcomes=import_manual_lines(wf,game,edited.to_dict('records'),confirmed)
                for field,value in (wf.store.get('board','board') or {}).items():
                    if field in BOARD_FIELDS:st.session_state[field]=value
                st.success(f'{len(cards)} lines imported. Combos rebuilt with all eligibility checks applied.')
                st.dataframe(pd.DataFrame(outcomes),hide_index=True,use_container_width=True)
            except (ValueError,TypeError,KeyError):st.warning('Import could not finish. Check every row, pregame status and unique roster match. Saved forecasts are retained.')


def odds_usage_panel(store,st):
    from audit_display import display_time, display_name, render_fact_cards
    count=store.get('request_budget',slate_day()+':oddspapi')
    cap=min(odds_daily_cap(),int(store.get('request_budget',slate_day()+':oddspapi_cap',odds_daily_cap())))
    account=store.get('odds_status','account') or {}
    if account:
        try:
            monthly=odds_monthly_budget(store,account)
            st.info(f"OddsPAPI: {monthly['remaining']} requests left under your monthly limit · paced to {monthly['daily_cap']} per day · resets {monthly['reset_at'][:10]} (UTC).")
            cap=min(cap,monthly['daily_cap'])
            st.caption('Usage checked '+display_time(monthly['checked_at'])+'. Local reservations may conservatively exceed provider usage. Other applications using this key can spend requests between checks.')
        except ValueError as error:st.info(str(error))
    else:st.info('Monthly allowance has not been checked. Paid downloads wait for a successful account check.')
    if st.button('Check account usage — no quota cost',key='check_odds_account'):
        try:
            odds_account_snapshot(store,force=True)
            st.rerun()
        except ValueError as error:st.warning(str(error))
    st.caption('OddsPAPI shared guard: '+(str(count) if count is not None else 'not yet initialized')+
        f' / {cap} reserved requests today · Includes manual/worker attempts and conservative prior-worker estimates; cache hits do not spend requests. This is not your provider’s remaining quota.')
    st.caption('Response cache: game odds 15 minutes, schedule 30 minutes, market definitions 24 hours. Status changes and near-tipoff checks can request a targeted refresh; at most three games per worker pass. No generic news-to-minutes model is connected.')
    latest=store.items('odds_refresh')
    if latest:
        with st.expander('Recent targeted line checks'):
            board=store.get('board','board') or {}
            names={str(card.get('Fixture ID')):card.get('Game') for card in board.get('v4_rows') or [] if card.get('Game')}
            render_fact_cards(st,[{'Game':names.get(str(key)) or 'Saved game '+str(key),
                'Reason':value.get('reason') or '—','Status':display_name(value.get('state') or 'Unavailable'),
                'Checked':display_time(value.get('attempted_at')),'Note':value.get('note') or '—'}
                for key,value in sorted(latest,key=lambda item:item[1].get('attempted_at',''),reverse=True)[:12]])



SLATE_TIMEZONE = "America/Los_Angeles"


def slate_day(reference=None):
    stamp = pd.Timestamp.now(tz="UTC") if reference is None else pd.to_datetime(reference, utc=True)
    return stamp.tz_convert(SLATE_TIMEZONE).date().isoformat()


def today_pregame(start_value, reference=None):
    """A future tipoff on the user's Pacific calendar date, never a UTC-date guess."""
    current = pd.Timestamp.now(tz="UTC") if reference is None else pd.to_datetime(reference, utc=True)
    start = utc_timestamp(start_value)
    return bool(pd.notna(start) and start > current
                and start.tz_convert(SLATE_TIMEZONE).date() == current.tz_convert(SLATE_TIMEZONE).date())


def is_nba_fixture(game):
    name=str(game.get('tournamentName','')).strip().lower()
    slug=str(game.get('tournamentSlug','')).strip().lower()
    return not any(word in name+' '+slug for word in ('g league','g-league','summer','development')) and (slug=='nba' or name in ('nba','national basketball association'))


def _today_nba_fixtures(day):
    # The Pacific day is part of the cache key, so yesterday's slate cannot leak
    # across local midnight. The final filter also removes games that have begun.
    begin = pd.Timestamp(day, tz=SLATE_TIMEZONE)
    end = begin + pd.DateOffset(days=1)
    data = api_get("/fixtures", {
        "sportId": 11,
        "from": begin.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "to": end.tz_convert("UTC").strftime("%Y-%m-%dT%H:%M:%SZ"),
        "statusId": 0,
    })
    if not isinstance(data, list):
        raise ValueError("Unexpected fixtures response structure.")
    games = []
    for game in data:
        if not isinstance(game, dict) or not game.get("fixtureId"):
            continue
        if not is_nba_fixture(game):
            continue
        start = pd.to_datetime(game.get("startTime"), utc=True, errors="coerce")
        if pd.notna(start) and begin <= start < end:
            games.append(game)
    for game in games:
        workflow_store.put('odds_fixture',str(game['fixtureId']),game)
    return sorted(games, key=lambda game: str(game.get("startTime", "")))


def scan_schedule_preview(day, fetch, reference=None):
    """Estimate coverage from public ESPN schedules, without an odds request."""
    begin = pd.Timestamp(day, tz=SLATE_TIMEZONE)
    end = begin + pd.DateOffset(days=1)
    # Include the next UTC date, then enforce the Pacific calendar boundary.
    dates = begin.strftime('%Y%m%d') + '-' + end.strftime('%Y%m%d')
    payload = fetch(ESPN_BASE + 'scoreboard', {'dates': dates, 'limit': 1000}, ttl_seconds=300)
    if not isinstance(payload, dict) or not isinstance(payload.get('events'), list):
        raise ValueError('Schedule preview unavailable')
    games = {}
    for event in payload['events']:
        start = pd.to_datetime(event.get('date'), utc=True, errors='coerce')
        status = (event.get('status') or {}).get('type') or {}
        if (event.get('id') and today_pregame(start, reference)
                and status.get('state') == 'pre' and not status.get('completed')):
            games[str(event['id'])] = {'Game': event.get('name', 'NBA game'),
                'Tipoff (Pacific)': start.tz_convert(SLATE_TIMEZONE).strftime('%b %d · %I:%M %p')}
    return list(games.values())


def merge_scan_rows(previous, decoded, successful_fixtures):
    """Replace only successful scans; retain native imports and failed-game data."""
    successful = {str(value) for value in successful_fixtures}
    retained = [row for row in previous
        if str(row.get('Platform','')).lower() != 'kalshi' and today_pregame(row.get('Start (UTC)')) and (
            str(row.get('Fixture ID')) not in successful
            or row.get('Tier Source') == 'prizepicksapi.com'
            or row.get('Kalshi Source') == 'public API'
            or row.get('Line Source') == 'Manual confirmation')]
    return retained + decoded


def upcoming_nba():
    return [game for game in _today_nba_fixtures(slate_day())
            if today_pregame(game.get("startTime"))]




def market_catalog():
    data = api_get(
        "/markets",
        {"language": "en"},
    )

    if isinstance(data, dict):
        data = data.get(
            "markets",
            data.get("data", []),
        )

    if not isinstance(data, list):
        raise ValueError(
            "Unexpected market catalog structure."
        )

    return {
        str(market["marketId"]): market
        for market in data
        if isinstance(market, dict)
        and market.get("marketId") is not None
        and str(market.get("sportId")) == "11"
    }


def game_odds(fixture_id, force=False):
    return api_get('/odds',odds_fixture_params(fixture_id),force=force)


def numeric_line(value):
    if isinstance(value, bool) or value is None:
        return None

    try:
        number = float(value)
        return (
            number
            if 0 <= number <= 1000
            else None
        )
    except (ValueError, TypeError):
        return None


def outcome_direction(definition, outcome_id):
    options = definition.get("outcomes", [])

    if not isinstance(options, list):
        return None

    for option in options:
        if (
            isinstance(option, dict)
            and str(option.get("outcomeId"))
            == str(outcome_id)
        ):
            name = str(
                option.get("outcomeName", "")
            ).strip().lower()

            return {
                "over": "MORE",
                "under": "LESS",
            }.get(name)

    return None


def explicit_tier(*records):
    fields = (
        "lineType",
        "tier",
        "label",
        "badge",
        "projectionType",
    )

    text = " ".join(
        str(record[field]).lower()
        for record in records
        if isinstance(record, dict)
        for field in fields
        if record.get(field) is not None
    )

    for token, label in (
        ("goblin", "Goblin"),
        ("demon", "Demon"),
        ("standard", "Standard"),
        ("regular", "Standard"),
    ):
        if re.search(
            r"\b" + token + r"\b",
            text,
        ):
            return label

    return "Unverified"
def decode_game(game, odds, catalog):
    fixture_id = str(game["fixtureId"])
    matchup = (
        f"{game.get('participant1Name', '?')} vs "
        f"{game.get('participant2Name', '?')}"
    )
    books = odds.get("bookmakerOdds", {}) if isinstance(odds, dict) else {}
    if not isinstance(books, dict):
        books = {}

    rows, summaries, seen = [], [], set()

    for book in BOOKS:
        book_data = books.get(book, {})
        if not isinstance(book_data, dict):
            book_data = {}
        markets = book_data.get("markets", {})
        if not isinstance(markets, dict):
            markets = {}

        count = 0
        for market_id, market in markets.items():
            if not isinstance(market, dict):
                continue
            definition = catalog.get(str(market_id), {})
            if definition.get("playerProp") is not True:
                continue
            if market.get("marketActive") is not True:
                continue

            raw_line = numeric_line(definition.get("handicap"))
            line = raw_line if raw_line is not None and raw_line > 0 else None
            outcomes = market.get("outcomes", {})
            if not isinstance(outcomes, dict):
                continue

            for outcome_id, outcome in outcomes.items():
                if not isinstance(outcome, dict):
                    continue
                direction = outcome_direction(definition, outcome_id)
                players = outcome.get("players", {})
                if not isinstance(players, dict):
                    continue

                for player_id, player in players.items():
                    if not isinstance(player, dict):
                        continue
                    if player.get("active") is not True:
                        continue
                    name = player.get("playerName")
                    if not isinstance(name, str) or not name.strip():
                        continue

                    key = (
                        fixture_id, book, str(market_id),
                        str(outcome_id), str(player_id),
                    )
                    if key in seen:
                        continue
                    seen.add(key)
                    count += 1

                    rows.append({
                        "Game": matchup,
                        "Fixture ID": fixture_id,
                        "Start (UTC)": game.get("startTime"),
                        "Platform": book,
                        "Player": name.strip(),
                        "Stat": definition.get("marketName", "Unknown"),
                        "Stat Key": definition.get("marketType", "Unknown"),
                        "Period": definition.get("period", "Unknown"),
                        "Line": line,
                        "Raw Handicap": raw_line,
                        "Direction": direction,
                        "Line Status": (
                            "Verified positive threshold"
                            if line is not None
                            else "Review: zero or missing threshold"
                        ),
                        "Line Type": explicit_tier(
                            player, outcome, market, definition
                        ),
                        "Odds": player.get("priceAmerican"),
                        "Market ID": str(market_id),
                        "Outcome ID": str(outcome_id),
                        "Player ID": str(player_id),
                        "mainLine Flag": player.get(
                            "mainLine", player.get("mainline")
                        ),
                        "Decoded": line is not None and direction is not None,
                    })

        summaries.append({
            "Game": matchup,
            "Platform": book,
            "Returned Markets": len(markets),
            "Active Named Prop Outcomes": count,
            "Bookmaker Active Flag": book_data.get("bookmakerIsActive"),
        })

    cached=workflow_store.get('odds_cache',odds_cache_key('/odds',odds_fixture_params(fixture_id))) or {}
    for row in rows:row['Odds checked (UTC)']=cached.get('fetched_at')
    return rows, summaries


# ---------------- ESPN RESPONSE CACHE ----------------

def history_connection():
    con = sqlite3.connect(str(HISTORY_DB), timeout=30)
    con.execute(
        "CREATE TABLE IF NOT EXISTS responses "
        "(key TEXT PRIMARY KEY, fetched TEXT, payload TEXT)"
    )
    return con


def saved_fetch(url, params, ttl_seconds=3600):
    key = url + "?" + json.dumps(params, sort_keys=True)
    con = history_connection()
    try:
        found = con.execute(
            "SELECT fetched, payload FROM responses WHERE key=?",
            (key,),
        ).fetchone()
    finally:
        con.close()

    fetched_now = datetime.now(timezone.utc)
    if found:
        age = (
            fetched_now - datetime.fromisoformat(found[0])
        ).total_seconds()
        if 0 <= age < ttl_seconds:
            return json.loads(found[1])

    response = requests.get(url, params=params, timeout=25)
    response.raise_for_status()
    payload = response.json()
    fetched_at = datetime.now(timezone.utc).isoformat()

    con = history_connection()
    try:
        with con:
            con.execute(
                "INSERT OR REPLACE INTO responses VALUES (?,?,?)",
                (key, fetched_at, json.dumps(payload)),
            )
    finally:
        con.close()

    return payload


def cached_response_time(url, params):
    key = url + "?" + json.dumps(params, sort_keys=True)
    con = history_connection()
    try:
        row = con.execute(
            "SELECT fetched FROM responses WHERE key=?",
            (key,),
        ).fetchone()
    finally:
        con.close()
    return row[0] if row else None


def stat_number(value):
    text = str(value).strip()
    if text in ("", "--", "-", "None"):
        return None
    return float(text)


def stat_minutes(value):
    text = str(value).strip()
    if ":" in text:
        parts = text.split(":")
        return float(parts[0]) + float(parts[1]) / 60
    return stat_number(text)


# ---------------- PLAYER DISCOVERY ----------------

@st.cache_data(ttl=3600, max_entries=3, show_spinner=False)
def load_nba_player_logs(season):
    year = int(season.split("-")[0])
    season_start = datetime(year, 10, 1, tzinfo=timezone.utc)
    season_end = datetime(year + 1, 7, 1, tzinfo=timezone.utc)
    current_time = datetime.now(timezone.utc)
    if current_time < season_start:
        raise ValueError("The selected season has not started.")

    end = min(current_time, season_end - timedelta(days=1))
    start = max(season_start, end - timedelta(days=6))
    games = {}
    day = start

    while day.date() <= end.date():
        board = saved_fetch(
            ESPN_BASE + "scoreboard",
            {"dates": day.strftime("%Y%m%d")},
        )
        if "events" not in board:
            raise ValueError("ESPN returned an unexpected scoreboard.")

        for event in board["events"]:
            completed = event.get("status", {}).get(
                "type", {}
            ).get("completed", False)
            regular = event.get("season", {}).get("type") == 2
            if completed and regular:
                games[str(event["id"])] = event
        day += timedelta(days=1)

    if not games:
        raise ValueError(
            "No completed regular-season games returned for "
            f"{start:%Y-%m-%d} through {end:%Y-%m-%d}."
        )

    rows = []
    for game_id, event in games.items():
        summary = saved_fetch(
            ESPN_BASE + "summary", {"event": game_id}
        )
        competitors = event["competitions"][0]["competitors"]
        teams = {str(item["team"]["id"]): item for item in competitors}
        groups = summary.get("boxscore", {}).get("players", [])
        if not groups:
            raise ValueError(f"No player box score for game {game_id}.")

        game_rows = []
        for group in groups:
            team_id = str(group["team"]["id"])
            team = teams[team_id]
            opponent = next(
                item for key, item in teams.items() if key != team_id
            )
            home = team["homeAway"] == "home"
            team_name = team["team"]["abbreviation"]
            opponent_name = opponent["team"]["abbreviation"]

            for section in group.get("statistics", []):
                labels = section.get("labels", [])
                required = {
                    "MIN", "PTS", "REB", "AST",
                    "STL", "BLK", "TO", "3PT",
                }
                if not required.issubset(labels):
                    raise ValueError(
                        f"Unexpected stat columns: game {game_id}."
                    )

                for athlete in section.get("athletes", []):
                    if athlete.get("didNotPlay"):
                        continue
                    values = athlete.get("stats", [])
                    if not values:
                        continue
                    if len(values) != len(labels):
                        raise ValueError(
                            f"Incomplete stat row: game {game_id}."
                        )

                    stats = dict(zip(labels, values))
                    played = stat_minutes(stats["MIN"])
                    if played is None:
                        raise ValueError(
                            f"Missing minutes: game {game_id}."
                        )
                    player = athlete["athlete"]

                    game_rows.append({
                        "PLAYER_ID": str(player["id"]),
                        "PLAYER_NAME": player["displayName"],
                        "GAME_ID": game_id,
                        "GAME_DATE": event["date"],
                        "TEAM_ID": team_id,
                        "OPPONENT_ID": str(opponent["team"]["id"]),
                        "HOME_AWAY": "Home" if home else "Away",
                        "MATCHUP": (
                            f"{team_name} "
                            f"{'vs.' if home else '@'} {opponent_name}"
                        ),
                        "MIN": played,
                        "PTS": stat_number(stats["PTS"]),
                        "REB": stat_number(stats["REB"]),
                        "AST": stat_number(stats["AST"]),
                        "STL": stat_number(stats["STL"]),
                        "BLK": stat_number(stats["BLK"]),
                        "TOV": stat_number(stats["TO"]),
                        "FG3M": stat_number(
                            str(stats["3PT"]).split("-")[0]
                        ),
                        "SOURCE": "ESPN",
                    })

        if not game_rows:
            raise ValueError(
                f"No usable player records: game {game_id}."
            )
        rows.extend(game_rows)

    logs = pd.DataFrame(rows)
    logs["GAME_DATE"] = pd.to_datetime(
        logs["GAME_DATE"], utc=True, errors="raise"
    )
    logs = logs.drop_duplicates(["PLAYER_ID", "GAME_ID"])

    return {
        "logs": logs.sort_values("GAME_DATE", ascending=False),
        "retrieved_at": datetime.now(timezone.utc).isoformat(),
        "coverage_start": start.strftime("%Y-%m-%d"),
        "coverage_end": end.strftime("%Y-%m-%d"),
    }


# ---------------- DEEP PLAYER HISTORY ----------------

def normalize_player(name):
    from market_compare import normalize_player_name
    return normalize_player_name(name)


@st.cache_data(ttl=3600, max_entries=3, show_spinner=False)
def espn_teams():
    data = saved_fetch(ESPN_BASE + "teams", {"limit": 100})
    return [
        item["team"]
        for item in data["sports"][0]["leagues"][0]["teams"]
    ]


def resolve_player(name):
    seed = st.session_state.get(
        "nba_history", {}
    ).get("logs", pd.DataFrame())
    if seed.empty:
        return None

    matches = seed[
        seed["PLAYER_NAME"].map(normalize_player)
        == normalize_player(name)
    ]
    ids = matches["PLAYER_ID"].astype(str).unique()
    if len(ids) == 1:
        return ids[0], matches.iloc[0]["PLAYER_NAME"]
    return None


def parse_player_log(data, player_id, player_name, season):
    required = {
        "MIN", "PTS", "REB", "AST", "STL", "BLK", "TO", "3PT",
    }
    if not required.issubset(data.get("labels", [])):
        raise ValueError(
            "ESPN game-log fields are missing. "
            "No averages were substituted."
        )

    rows = []
    for part in data.get("seasonTypes", []):
        if "Regular Season" not in part.get("displayName", ""):
            continue
        for category in part.get("categories", []):
            for item in category.get("events", []):
                game_id = str(item["eventId"])
                event = data.get("events", {}).get(game_id)
                if not event:
                    raise ValueError(
                        "ESPN returned a game without matchup metadata."
                    )
                values = item.get("stats", [])
                if len(values) != len(data["labels"]):
                    raise ValueError("Incomplete player game-log row.")

                stats = dict(zip(data["labels"], values))
                minute = stat_minutes(stats["MIN"])
                if minute is None or minute <= 0:
                    continue
                if event.get("atVs") not in ("vs", "@"):
                    raise ValueError("Unknown home/away marker.")

                home = event["atVs"] == "vs"
                team = event.get("team", {})
                opponent = event["opponent"]
                rows.append({
                    "PLAYER_ID": str(player_id),
                    "PLAYER_NAME": player_name,
                    "GAME_ID": game_id,
                    "GAME_DATE": event["gameDate"],
                    "SEASON": season,
                    "TEAM_ID": str(team.get("id", "")),
                    "OPPONENT_ID": str(opponent["id"]),
                    "HOME_AWAY": "Home" if home else "Away",
                    "MATCHUP": (
                        f"{team.get('abbreviation', '?')} "
                        f"{'vs.' if home else '@'} "
                        f"{opponent['abbreviation']}"
                    ),
                    "MIN": minute,
                    "PTS": stat_number(stats["PTS"]),
                    "REB": stat_number(stats["REB"]),
                    "AST": stat_number(stats["AST"]),
                    "STL": stat_number(stats["STL"]),
                    "BLK": stat_number(stats["BLK"]),
                    "TOV": stat_number(stats["TO"]),
                    "FG3M": stat_number(
                        str(stats["3PT"]).split("-")[0]
                    ),
                    "SOURCE": "ESPN",
                })
    return rows


@st.cache_data(ttl=900, max_entries=50, show_spinner=False)
def fetch_player_history(player_id, player_name, season):
    year = int(season.split("-")[0])
    rows = []
    warnings = []
    for start in (year, year - 1):
        label = f"{start}-{str(start + 1)[-2:]}"
        url = (
            "https://site.web.api.espn.com/apis/common/v3/"
            "sports/basketball/nba/athletes/"
            f"{player_id}/gamelog"
        )
        try:
            data = saved_fetch(url, {"season": start + 1})
            parsed = parse_player_log(data, player_id, player_name, label)
        except Exception:
            if start == year:
                # Current-season data is required. Never replace it with old
                # averages after an error, and never accept malformed rows.
                raise
            warnings.append('Prior-season history unavailable; verified current-season data retained.')
            continue
        rows.extend(parsed)

    if not rows:
        raise ValueError(
            "No regular-season appearances returned "
            "for these two seasons."
        )
    frame = pd.DataFrame(rows).drop_duplicates(
        ["PLAYER_ID", "GAME_ID"]
    )
    frame["GAME_DATE"] = pd.to_datetime(
        frame["GAME_DATE"], utc=True, errors="raise"
    )
    frame = frame.sort_values("GAME_DATE", ascending=False)
    frame.attrs['history_warnings'] = warnings
    return frame


def market_columns(card):
    if str(card["Period"]).lower() != "result":
        return None
    name = str(card["Stat"]).lower()
    name = re.sub(r"\s*\(incl\.?\s*overtime\)\s*", "", name)
    name = name.replace("over under player ", "").strip()
    mapping = {
        "points": ["PTS"],
        "rebounds": ["REB"],
        "assists": ["AST"],
        "steals": ["STL"],
        "blocks": ["BLK"],
        "turnovers": ["TOV"],
        "3 point fg": ["FG3M"],
        "3 point field goals": ["FG3M"],
        "points + rebounds": ["PTS", "REB"],
        "points + assists": ["PTS", "AST"],
        "assists + rebounds": ["AST", "REB"],
        "rebounds + assists": ["REB", "AST"],
        "points + assists + rebounds": ["PTS", "AST", "REB"],
        "points + rebounds + assists": ["PTS", "REB", "AST"],
        "blocks + steals": ["BLK", "STL"],
        "steals + blocks": ["STL", "BLK"],
    }
    return mapping.get(name)


def window_summary(frame, line, label):
    count = len(frame)
    if not count:
        return {
            "Window": label, "Games": 0, "Average": None,
            "MORE": "Unavailable", "LESS": "Unavailable", "Ties": 0,
        }
    more = int((frame["VALUE"] > line).sum())
    less = int((frame["VALUE"] < line).sum())
    return {
        "Window": label,
        "Games": count,
        "Average": round(frame["VALUE"].mean(), 2),
        "MORE": f"{more/count:.1%} ({more}/{count})",
        "LESS": f"{less/count:.1%} ({less}/{count})",
        "Ties": count - more - less,
    }


# ---------------- ROSTER AND INJURIES ----------------
def render_player_availability(card):
    st.markdown("#### Roster & availability")
    identity = resolve_player(card["Player"])
    if identity is None:
        st.info(
            "A unique current ESPN player match is required. "
            "The roster feed may be unavailable or the name ambiguous."
        )
        return

    player_id, player_name = identity
    state_key = f"availability_v3_{card['Fixture ID']}_{player_id}"

    if st.button(
        "Refresh roster & injury report",
        key=f"refresh_{state_key}",
    ):
        st.session_state.pop(state_key, None)
        try:
            names = {
                normalize_player(name)
                for name in str(card["Game"]).split(" vs ")
            }
            teams = [
                team for team in espn_teams()
                if normalize_player(team["displayName"]) in names
            ]
            if len(teams) != 2:
                raise ValueError("Could not identify both matchup teams.")

            matches = []
            with st.spinner("Checking ESPN roster..."):
                for team in teams:
                    roster_url = ESPN_BASE + f"teams/{team['id']}/roster"
                    roster = saved_fetch(
                        roster_url, {}, ttl_seconds=300
                    )
                    for athlete in roster.get("athletes", []):
                        if str(athlete.get("id")) == str(player_id):
                            matches.append({
                                "team": team["displayName"],
                                "team_id": str(team["id"]),
                                "position": athlete.get(
                                    "position", {}
                                ).get("abbreviation", "Unavailable"),
                                "status": athlete.get(
                                    "status", {}
                                ).get("name", "Unavailable"),
                                "roster_timestamp": roster.get(
                                    "timestamp", "Unavailable"
                                ),
                                "roster_fetched_at": cached_response_time(
                                    roster_url, {}
                                ),
                            })

            if len(matches) != 1:
                raise ValueError(
                    "Player was not uniquely matched "
                    "to either matchup roster."
                )

            result = matches[0]
            result.update({
                "injuries": [],
                "injury_error": None,
                "injury_timestamp": "Unavailable",
                "injury_fetched_at": None,
            })

            try:
                injury_url = ESPN_BASE + "injuries"
                with st.spinner("Checking ESPN injury report..."):
                    report = saved_fetch(
                        injury_url, {}, ttl_seconds=60
                    )
                groups = report.get("injuries")
                if not isinstance(groups, list):
                    raise ValueError("Unexpected injury report format.")

                for group in groups:
                    for injury in group.get("injuries", []):
                        athlete = injury.get("athlete", {})
                        athlete_id = athlete.get("id")
                        if athlete_id is not None:
                            is_match = str(athlete_id) == str(player_id)
                        else:
                            is_match = (
                                normalize_player(
                                    athlete.get("displayName", "")
                                ) == normalize_player(player_name)
                                and str(group.get("id", ""))
                                == result["team_id"]
                            )
                        if is_match:
                            result["injuries"].append(injury)

                result["injury_timestamp"] = report.get(
                    "timestamp", "Unavailable"
                )
                result["injury_fetched_at"] = cached_response_time(
                    injury_url, {}
                )
            except Exception as error:
                result["injury_error"] = str(error)

            result["checked_at"] = datetime.now(timezone.utc).isoformat()
            st.session_state[state_key] = result

        except Exception as error:
            st.error(f"Availability check failed: {error}")

    result = st.session_state.get(state_key)
    if result is None:
        st.caption(
            "Use Refresh for the detailed report. "
            "The projection workflow also checks injuries automatically."
        )
        return

    st.write(f"**Player:** {player_name}")
    st.write(f"**Listed team:** {result['team']}")
    st.write(f"**Position:** {result['position']}")
    st.write(f"**Roster status:** {result['status']}")

    if result["injury_error"]:
        st.warning("Injury report unavailable: " + result["injury_error"])
    elif result["injuries"]:
        for injury in result["injuries"]:
            st.write(
                "**ESPN injury designation:** "
                + str(injury.get("status", "Unavailable"))
            )
            st.caption(
                "Injury entry updated: "
                + str(injury.get("date", "Unavailable"))
            )
            note = injury.get("shortComment") or injury.get("longComment")
            if note:
                st.write(str(note))
    else:
        st.info(
            "No matching injury entry was returned. "
            "This does not confirm availability for this game."
        )

    st.write("**Confirmed starter:** Unavailable")
    st.caption(
        f"Roster response timestamp: {result['roster_timestamp']} · "
        f"Injury feed timestamp: {result['injury_timestamp']}"
    )
    st.caption(
        "Roster fetched by app (UTC): "
        f"{result['roster_fetched_at'] or 'Unavailable'}"
    )
    st.caption(
        "Injury feed fetched by app (UTC): "
        f"{result['injury_fetched_at'] or 'Unavailable'}"
    )
    st.caption(f"Last button check (UTC): {result['checked_at']}")

    if result["injury_fetched_at"]:
        age = (
            datetime.now(timezone.utc)
            - datetime.fromisoformat(result["injury_fetched_at"])
        ).total_seconds()
        if age >= 60:
            st.warning(
                "The injury response is over 60 seconds old. "
                "Click Refresh to check again."
            )

    st.caption(
        "Manual refresh · Injury cache: up to 60 seconds · "
        "Roster cache: up to 5 minutes. "
        "Feed timestamps are not individual news-update times. "
        "Active roster status does not confirm playing or starting."
    )


# ---------------- TEAM SCORING ----------------

def render_team_scoring(card):
    st.markdown("#### Team scoring matchup")
    matchup_key = f"team_scoring_{card['Fixture ID']}"

    if st.button(
        "Load team scoring comparison",
        key=f"load_{matchup_key}",
    ):
        st.session_state.pop(matchup_key, None)
        try:
            participant_names = {
                normalize_player(name)
                for name in str(card["Game"]).split(" vs ")
            }
            matchup_teams = [
                team for team in espn_teams()
                if normalize_player(team["displayName"]) in participant_names
            ]
            if len(matchup_teams) != 2:
                raise ValueError("Could not identify both matchup teams.")

            team_rows, response_times = [], []
            with st.spinner("Loading ESPN team records..."):
                for team in matchup_teams:
                    team_url = ESPN_BASE + f"teams/{team['id']}"
                    team_params = {"enable": "stats"}
                    response = saved_fetch(
                        team_url, team_params, ttl_seconds=3600
                    )
                    returned_team = response.get("team", {})
                    if str(returned_team.get("id")) != str(team["id"]):
                        raise ValueError("ESPN returned an unexpected team.")

                    overall_records = [
                        record
                        for record in returned_team.get(
                            "record", {}
                        ).get("items", [])
                        if record.get("type") == "total"
                    ]
                    if len(overall_records) != 1:
                        raise ValueError("Overall team record unavailable.")

                    stats = {
                        item["name"]: item.get("value")
                        for item in overall_records[0].get("stats", [])
                    }
                    required = (
                        "gamesPlayed", "avgPointsFor", "avgPointsAgainst"
                    )
                    if any(stats.get(field) is None for field in required):
                        raise ValueError(
                            "Required team scoring fields are missing."
                        )
                    if float(stats["gamesPlayed"]) <= 0:
                        raise ValueError("No team games are available.")

                    team_rows.append({
                        "Team": team["displayName"],
                        "Games": int(stats["gamesPlayed"]),
                        "Points scored / game": round(
                            float(stats["avgPointsFor"]), 2
                        ),
                        "Points allowed / game": round(
                            float(stats["avgPointsAgainst"]), 2
                        ),
                    })
                    response_times.append(
                        cached_response_time(team_url, team_params)
                    )

            st.session_state[matchup_key] = {
                "rows": team_rows,
                "fetched": response_times,
            }
        except Exception as error:
            st.error(f"Team scoring comparison unavailable: {error}")

    result = st.session_state.get(matchup_key)
    if result:
        st.dataframe(
            pd.DataFrame(result["rows"]),
            hide_index=True,
            use_container_width=True,
        )
        for row, fetched in zip(result["rows"], result["fetched"]):
            st.caption(
                f"{row['Team']} · App fetched (UTC): "
                f"{fetched or 'Unavailable'}"
            )
        st.caption(
            "Source: ESPN current overall team records. "
            "This is not filtered to the historical-season selector "
            "or reconstructed as of an earlier fixture. "
            "Points allowed per game is not defensive efficiency "
            "or defense versus position."
        )


# ---------------- STATIC HISTORY GRAPH ----------------



# ---------------- TEAM EFFICIENCY ----------------
@st.cache_data(ttl=3600, max_entries=5, show_spinner=False)
def load_team_advanced(season):
    from html.parser import HTMLParser

    class TeamTables(HTMLParser):
        def __init__(self):
            super().__init__()
            self.tables = []
            self.table = None
            self.row = None
            self.cell = None

        def handle_starttag(self, tag, attrs):
            if tag == "table":
                self.table = []
            elif tag == "tr" and self.table is not None:
                self.row = []
            elif tag in ("td", "th") and self.row is not None:
                self.cell = []

        def handle_data(self, data):
            if self.cell is not None:
                self.cell.append(data)

        def handle_endtag(self, tag):
            if tag in ("td", "th") and self.cell is not None:
                self.row.append(
                    " ".join("".join(self.cell).split())
                )
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.table.append(self.row)
                self.row = None
            elif tag == "table" and self.table is not None:
                self.tables.append(self.table)
                self.table = None

    year = int(season.split("-")[0])
    if season != f"{year}-{str(year + 1)[-2:]}":
        raise ValueError("Invalid season format.")

    url = (
        f"https://www.nbastuffer.com/"
        f"{year}-{year + 1}-nba-team-stats/"
    )
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(5, 15),
    )
    response.raise_for_status()

    parser = TeamTables()
    parser.feed(response.text)

    required = {"TEAM", "GP", "PACE", "oEFF", "dEFF"}
    table = next(
        (
            table for table in parser.tables
            if table and required.issubset(table[0])
        ),
        None,
    )
    if table is None:
        raise ValueError(
            "The expected regular-season team table was not found."
        )

    headers = table[0]
    records = []
    for values in table[1:]:
        if values == headers:
            continue
        if len(values) != len(headers):
            raise ValueError("Incomplete team statistics row.")
        records.append(dict(zip(headers, values)))

    names = {
        "Atlanta": "Atlanta Hawks",
        "Boston": "Boston Celtics",
        "Brooklyn": "Brooklyn Nets",
        "Charlotte": "Charlotte Hornets",
        "Chicago": "Chicago Bulls",
        "Cleveland": "Cleveland Cavaliers",
        "Dallas": "Dallas Mavericks",
        "Denver": "Denver Nuggets",
        "Detroit": "Detroit Pistons",
        "Golden State": "Golden State Warriors",
        "Houston": "Houston Rockets",
        "Indiana": "Indiana Pacers",
        "LA Clippers": "Los Angeles Clippers",
        "LA Lakers": "Los Angeles Lakers",
        "Memphis": "Memphis Grizzlies",
        "Miami": "Miami Heat",
        "Milwaukee": "Milwaukee Bucks",
        "Minnesota": "Minnesota Timberwolves",
        "New Orleans": "New Orleans Pelicans",
        "New York": "New York Knicks",
        "Oklahoma City": "Oklahoma City Thunder",
        "Orlando": "Orlando Magic",
        "Philadelphia": "Philadelphia 76ers",
        "Phoenix": "Phoenix Suns",
        "Portland": "Portland Trail Blazers",
        "Sacramento": "Sacramento Kings",
        "San Antonio": "San Antonio Spurs",
        "Toronto": "Toronto Raptors",
        "Utah": "Utah Jazz",
        "Washington": "Washington Wizards",
    }

    if (
        len(records) != 30
        or {row["TEAM"] for row in records} != set(names)
    ):
        raise ValueError(
            "Expected 30 unique NBA teams. No substitute data used."
        )

    rows = []
    for record in records:
        games, pace, offense, defense = (
            float(record[column])
            for column in ("GP", "PACE", "oEFF", "dEFF")
        )

        if not all(
            math.isfinite(value) and value > 0
            for value in (games, pace, offense, defense)
        ):
            raise ValueError("Missing or invalid team statistic.")

        if not games.is_integer():
            raise ValueError("Invalid game count.")

        rows.append({
            "TEAM_NAME": names[record["TEAM"]],
            "GP": int(games),
            "OFF_RATING": offense,
            "DEF_RATING": defense,
            "PACE": pace,
        })

    frame = pd.DataFrame(rows)

    for value, rank, ascending in (
        ("OFF_RATING", "OFF_RATING_RANK", False),
        ("DEF_RATING", "DEF_RATING_RANK", True),
        ("PACE", "PACE_RANK", False),
    ):
        frame[rank] = frame[value].rank(
            ascending=ascending,
            method="min",
        ).astype(int)

    return {
        "data": frame,
        "source_url": url,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def render_team_advanced(card):
    st.markdown("#### Team efficiency & pace")
    season = st.session_state.get(
        "nba_history_season", current_season()
    )

    try:
        with st.spinner("Loading team efficiency and rankings..."):
            result = load_team_advanced(season)

        def team_key(name):
            return normalize_player(name).replace(
                "losangeles", "la"
            )

        names = {
            team_key(name)
            for name in str(card["Game"]).split(" vs ")
        }

        frame = result["data"]
        matched = frame[
            frame["TEAM_NAME"].map(team_key).isin(names)
        ].copy()

        if len(names) != 2 or len(matched) != 2:
            raise ValueError(
                "Both matchup teams could not be matched."
            )

    except Exception as error:
        st.error(
            "Team efficiency data unavailable. "
            "Other research remains available."
        )
        st.code(
            f"{type(error).__name__}: {error}",
            language="text",
        )
        return

    labels = {
        "TEAM_NAME": "Team",
        "GP": "Games",
        "OFF_RATING": "Offensive efficiency",
        "OFF_RATING_RANK": "Offense rank",
        "DEF_RATING": "Defensive efficiency",
        "DEF_RATING_RANK": "Defense rank",
        "PACE": "Pace",
        "PACE_RANK": "Pace rank",
    }

    st.dataframe(
        matched[list(labels)].rename(columns=labels),
        hide_index=True,
        use_container_width=True,
    )

    st.caption(
        f"Source: NBAstuffer · {season} regular season · "
        f"App fetched (UTC): {result['fetched_at']}."
    )
    st.markdown(
        f"[View source table]({result['source_url']})"
    )
    st.caption(
        "Offense/defense: points scored/allowed per 100 possessions. "
        "Pace: possessions per 48 minutes. "
        "Rankings calculated across all 30 teams; ties share a rank. "
        "Rank 1 means highest offense, lowest defense, or fastest pace."
    )
    st.caption(
        "Loads automatically when you open a breakdown. "
        "Shared responses cached for one hour. No OddsPAPI calls. "
        "Fetch time is not the publisher update time; "
        "source freshness is unconfirmed. "
        "These figures may differ from NBA Stats."
    )
    st.caption(
        "Season-to-date team figures, not reconstructed as of an "
        "earlier fixture. The projection below shows which "
        "matchup factors were available."
    )


@st.cache_data(ttl=3600, max_entries=3, show_spinner=False)
def load_position_defense():
    from html.parser import HTMLParser

    class PositionTableParser(HTMLParser):
        def __init__(self):
            super().__init__()
            self.rows = []
            self.row = None
            self.cell = None

        def handle_starttag(self, tag, attrs):
            if tag == "tr":
                self.row = []
            elif tag in ("td", "th"):
                self.cell = []

        def handle_data(self, data):
            if self.cell is not None:
                self.cell.append(data)

        def handle_endtag(self, tag):
            if tag in ("td", "th") and self.cell is not None:
                if self.row is not None:
                    self.row.append(
                        " ".join(" ".join(self.cell).split())
                    )
                self.cell = None
            elif tag == "tr" and self.row is not None:
                self.rows.append(self.row)
                self.row = None

    url = "https://hashtagbasketball.com/nba-defense-vs-position"
    response = requests.get(
        url,
        headers={"User-Agent": "Mozilla/5.0"},
        timeout=(5, 20),
    )
    response.raise_for_status()

    parser = PositionTableParser()
    parser.feed(response.text)

    team_names = {
        "ATL": "Atlanta Hawks",
        "BOS": "Boston Celtics",
        "BKN": "Brooklyn Nets",
        "CHA": "Charlotte Hornets",
        "CHI": "Chicago Bulls",
        "CLE": "Cleveland Cavaliers",
        "DAL": "Dallas Mavericks",
        "DEN": "Denver Nuggets",
        "DET": "Detroit Pistons",
        "GS": "Golden State Warriors",
        "HOU": "Houston Rockets",
        "IND": "Indiana Pacers",
        "LAC": "Los Angeles Clippers",
        "LAL": "Los Angeles Lakers",
        "MEM": "Memphis Grizzlies",
        "MIA": "Miami Heat",
        "MIL": "Milwaukee Bucks",
        "MIN": "Minnesota Timberwolves",
        "NO": "New Orleans Pelicans",
        "NY": "New York Knicks",
        "OKC": "Oklahoma City Thunder",
        "ORL": "Orlando Magic",
        "PHI": "Philadelphia 76ers",
        "PHO": "Phoenix Suns",
        "POR": "Portland Trail Blazers",
        "SAC": "Sacramento Kings",
        "SA": "San Antonio Spurs",
        "TOR": "Toronto Raptors",
        "UTA": "Utah Jazz",
        "WAS": "Washington Wizards",
    }

    stat_indexes = {
        "Points": 2,
        "Threes made": 5,
        "Rebounds": 6,
        "Assists": 7,
        "Steals": 8,
        "Blocks": 9,
        "Turnovers": 10,
    }
    records = {}

    for cells in parser.rows:
        if len(cells) != 11:
            continue
        position = cells[0]
        if position not in ("PG", "SG", "SF", "PF", "C"):
            continue

        abbreviation = cells[1].split()[0]
        if abbreviation not in team_names:
            raise ValueError(
                f"Unrecognized source team: {abbreviation}"
            )

        record = {
            "Team": team_names[abbreviation],
            "Position": position,
        }
        for stat, index in stat_indexes.items():
            value = float(cells[index].split()[0])
            if not math.isfinite(value) or value < 0:
                raise ValueError("Invalid position-defense value.")
            record[stat] = value

        row_identity = (abbreviation, position)
        previous = records.get(row_identity)
        if previous is not None and previous != record:
            raise ValueError("Conflicting position-defense rows.")
        records[row_identity] = record

    expected = {
        (team, position)
        for team in team_names
        for position in ("PG", "SG", "SF", "PF", "C")
    }
    if set(records) != expected:
        raise ValueError(
            "The source did not return all 30 teams and 5 positions."
        )

    frame = pd.DataFrame(records.values())
    for stat in stat_indexes:
        frame[stat + " rank"] = (
            frame.groupby("Position")[stat]
            .rank(
                method="min",
                ascending=(stat != "Turnovers"),
            )
            .astype(int)
        )

    return {
        "data": frame,
        "url": url,
        "fetched_at": datetime.now(timezone.utc).isoformat(),
    }


def render_position_defense(card):
    st.markdown("#### Defense versus position")

    try:
        with st.spinner("Loading defense versus position..."):
            result = load_position_defense()

        def team_key(name):
            return normalize_player(name).replace(
                "losangeles", "la"
            )

        names = {
            team_key(name)
            for name in str(card["Game"]).split(" vs ")
        }
        frame = result["data"]
        matched = frame[
            frame["Team"].map(team_key).isin(names)
        ].copy()

        if len(names) != 2 or len(matched) != 10:
            raise ValueError(
                "Both matchup teams could not be matched."
            )

    except Exception as error:
        st.warning(
            "Defense versus position unavailable. "
            "Other research remains available."
        )
        st.code(
            f"{type(error).__name__}: {error}",
            language="text",
        )
        return

    stat = st.selectbox(
        "Position-defense statistic",
        [
            "Points", "Rebounds", "Assists", "Threes made",
            "Steals", "Blocks", "Turnovers",
        ],
        key=f"dvp_stat_{card['Fixture ID']}",
    )

    display = matched[
        ["Team", "Position", stat, stat + " rank"]
    ].rename(columns={
        stat: "Allowed per 48 minutes",
        stat + " rank": "Rank within position",
    })

    position_order = {
        "PG": 0, "SG": 1, "SF": 2, "PF": 3, "C": 4,
    }
    display["_order"] = display["Position"].map(position_order)
    display = display.sort_values(
        ["_order", "Team"]
    ).drop(columns="_order")

    st.dataframe(
        display,
        hide_index=True,
        use_container_width=True,
    )
    st.caption(
        "PG: point guard · SG: shooting guard · "
        "SF: small forward · PF: power forward · C: center."
    )
    st.caption(
        "Rank compares all 30 defenses against the same position. "
        "Rank 1 means fewest allowed; for turnovers, it means "
        "most opponent turnovers. Ties share a rank."
    )
    st.caption(
        "These are position-group statistics per 48 minutes, "
        "not an individual player's expected game total or "
        "a specific defender assignment."
    )
    st.caption(
        "Source: Hashtag Basketball live table. "
        "Not filtered by your historical-season selector or "
        "reconstructed for an earlier fixture. "
        "Publisher update time is not verified by this app."
    )
    st.caption(
        f"App fetched (UTC): {result['fetched_at']} · "
        "Shared cache: up to one hour · No OddsPAPI calls."
    )
    st.markdown(f"[View source table]({result['url']})")


# ---------------- CONNECTED PROJECTION ENGINE ----------------

ENGINE_VERSION = "minutes-rates-matchup-v1"


def engine_team_key(name):
    from team_normalization import normalize_team
    return normalize_team(name)
def engine_game_context(card):
    try:
        start = pd.to_datetime(
            card["Start (UTC)"], utc=True, errors="raise"
        )
        if start <= pd.Timestamp.now(tz="UTC"):
            raise ValueError(
                "Game has reached its listed start time."
            )

        names = {
            engine_team_key(name)
            for name in str(card["Game"]).split(" vs ")
        }
        if len(names) != 2 or not all(names):
            raise ValueError(
                "Two distinct matchup teams are required."
            )

        date = start.tz_convert(
            "America/New_York"
        ).strftime("%Y%m%d")

        url = ESPN_BASE + "scoreboard"
        params = {"dates": date}
        board = saved_fetch(url, params, ttl_seconds=300)
        matches = []

        for event in board.get("events", []):
            event_start = pd.to_datetime(
                event.get("date"), utc=True, errors="coerce"
            )
            if pd.isna(event_start):
                continue
            if abs((event_start - start).total_seconds()) > 900:
                continue

            for competition in event.get("competitions", []):
                competitors = competition.get("competitors", [])
                returned_names = {
                    engine_team_key(
                        item.get("team", {}).get("displayName", "")
                    )
                    for item in competitors
                }
                if returned_names == names and len(competitors) == 2:
                    matches.append((event, competition))

        if len(matches) != 1:
            raise ValueError(
                "No unique ESPN game matched both teams "
                "and the fixture start time."
            )

        event, competition = matches[0]
        status = competition.get(
            "status", event.get("status", {})
        )
        if status.get("type", {}).get("state") != "pre":
            raise ValueError(
                "ESPN does not identify this game as pregame."
            )

        teams = {
            item["homeAway"]: item["team"]
            for item in competition["competitors"]
        }
        if set(teams) != {"home", "away"}:
            raise ValueError(
                "Home and away teams are not identified."
            )

        quote_url = url
        quote_params = params
        quote_feed = "ESPN scoreboard"

        def draftkings_quotes(items):
            unique = {}

            for quote in items:
                if not isinstance(quote, dict):
                    continue

                provider = quote.get("provider", {})
                name = (
                    provider.get("name")
                    or provider.get("displayName", "")
                )

                if normalize_player(name) not in (
                    "draftkings", "draftkingssportsbook"
                ):
                    continue

                unique[json.dumps(quote, sort_keys=True)] = quote

            return list(unique.values())

        books = draftkings_quotes(
            competition.get("odds") or []
        )

        if len(books) != 1:
            quote_url = ESPN_BASE + "summary"
            quote_params = {"event": str(event["id"])}
            summary = saved_fetch(
                quote_url, quote_params, ttl_seconds=300
            )

            if str(summary.get("header", {}).get("id")) != (
                str(event["id"])
            ):
                raise ValueError(
                    "ESPN summary returned a different game."
                )

            books = draftkings_quotes(
                summary.get("pickcenter") or []
            )
            quote_feed = "ESPN game summary"

        if len(books) != 1:
            raise ValueError(
                "Neither ESPN feed returned one unique "
                "DraftKings quote. No spread or blowout-risk "
                "estimate was substituted."
            )

        odds = books[0]
        spreads = odds.get("pointSpread", {})

        home_spread = float(
            spreads.get("home", {}).get("close", {}).get("line")
        )
        away_spread = float(
            spreads.get("away", {}).get("close", {}).get("line")
        )

        if not all(
            math.isfinite(value) and abs(value) <= 100
            for value in (home_spread, away_spread)
        ):
            raise ValueError("Invalid spread values.")

        if abs(home_spread + away_spread) > 0.001:
            raise ValueError(
                "Home and away spreads do not match."
            )

        total = None
        if odds.get("overUnder") is not None:
            total = float(odds["overUnder"])
            if not math.isfinite(total) or not 0 < total < 500:
                raise ValueError("Invalid game total.")

        if home_spread < 0:
            favorite = teams["home"]["displayName"]
        elif home_spread > 0:
            favorite = teams["away"]["displayName"]
        else:
            favorite = "Pick'em"

        spread_size = abs(home_spread)
        if spread_size >= 10:
            risk = "Higher"
        elif spread_size >= 5:
            risk = "Moderate"
        else:
            risk = "Lower"

        moneyline = odds.get("moneyline", {})
        implied = {}

        for side in ("home", "away"):
            try:
                price = float(
                    moneyline.get(side, {})
                    .get("close", {})
                    .get("odds")
                )
                if math.isfinite(price) and abs(price) >= 100:
                    implied[side] = (
                        100 / (price + 100)
                        if price > 0
                        else -price / (-price + 100)
                    )
            except (TypeError, ValueError):
                pass

        no_vig = None
        if len(implied) == 2:
            denominator = sum(implied.values())
            no_vig = {
                side: probability / denominator
                for side, probability in implied.items()
            }

        return {
            "available": True,
            "event_id": str(event["id"]),
            "start": start.isoformat(),
            "home": teams["home"]["displayName"],
            "away": teams["away"]["displayName"],
            "home_spread": home_spread,
            "away_spread": away_spread,
            "favorite": favorite,
            "total": total,
            "risk": risk,
            "moneyline_no_vig": no_vig,
            "source": "DraftKings via " + quote_feed,
            "fetched_at": cached_response_time(
                quote_url, quote_params
            ),
            "feed_timestamp": board.get("timestamp"),
            "quote": odds,
        }

    except Exception as error:
        return {
            "available": False,
            "reason": f"{type(error).__name__}: {error}",
        }


def render_game_context(context):
    st.markdown("#### Game market & blowout risk")

    if not context["available"]:
        st.write("**Blowout risk: Unavailable**")
        st.caption(context["reason"])
        return

    color = {
        "Lower": "🟢",
        "Moderate": "🟡",
        "Higher": "🔴",
    }[context["risk"]]

    st.write(
        f"**Blowout risk: {color} {context['risk']}**"
    )
    st.write(f"**Favorite:** {context['favorite']}")
    st.write(
        f"**Spread:** "
        f"{context['home']} {context['home_spread']:+g} · "
        f"{context['away']} {context['away_spread']:+g}"
    )

    if context["total"] is not None:
        st.write(f"**Game total:** {context['total']:g}")
    else:
        st.caption("Game total unavailable.")

    no_vig = context["moneyline_no_vig"]
    if no_vig:
        st.write(
            "**No-vig game-win market:** "
            f"{context['home']} {no_vig['home']:.1%} · "
            f"{context['away']} {no_vig['away']:.1%}"
        )
        st.caption(
            "Game-win market estimates only. "
            "These are not player-prop probabilities."
        )

    st.caption(
        "Spread-based indicator: Lower below 5 points; "
        "Moderate from 5 to below 10; Higher at 10 or more. "
        "These are initial display thresholds, not calibrated "
        "blowout probabilities. Lower does not mean no risk."
    )
    st.caption(
        "Displayed and saved as game context. "
        "No blowout minutes deduction or automatic UNDER "
        "rule is applied."
    )
    st.caption(
        f"Source: {context['source']} · "
        f"App fetched (UTC): "
        f"{context['fetched_at'] or 'Unavailable'} · "
        "Cache: up to 5 minutes. Fetch time is not the "
        "sportsbook quote-update time. No OddsPAPI calls."
    )


def engine_position(team, athlete, season):
    roster_position = athlete.get("position", {}).get(
        "abbreviation", "Unavailable"
    )
    evidence = {
        "source": "ESPN roster",
        "position": roster_position,
        "candidates": [],
        "note": "Roster position; not a confirmed game assignment.",
    }

    url = ESPN_BASE + f"teams/{team['id']}/depthcharts"

    try:
        data = saved_fetch(url, {}, ttl_seconds=300)

        if str(data.get("team", {}).get("id")) != str(team["id"]):
            raise ValueError("Depth-chart team did not match.")

        expected_year = int(season.split("-")[0]) + 1

        if str(data.get("season", {}).get("year")) != str(expected_year):
            raise ValueError("Depth-chart season did not match.")

        ranks = {}

        for chart in data.get("depthchart", []):
            for entry in chart.get("positions", {}).values():
                position = entry.get("position", {}).get(
                    "abbreviation"
                )

                if position not in ("PG", "SG", "SF", "PF", "C"):
                    continue

                for rank, player in enumerate(
                    entry.get("athletes", []), 1
                ):
                    if str(player.get("id")) == str(athlete["id"]):
                        ranks[position] = min(
                            rank, ranks.get(position, rank)
                        )

        evidence.update({
            "url": url,
            "source_timestamp": data.get("timestamp"),
            "fetched_at": cached_response_time(url, {}),
            "candidates": [
                {"position": position, "depth_order": rank}
                for position, rank in sorted(ranks.items())
            ],
        })

        if ranks:
            best_rank = min(ranks.values())
            best = [
                position
                for position, rank in ranks.items()
                if rank == best_rank
            ]

            if len(best) == 1:
                position = best[0]
                evidence.update({
                    "source": "ESPN depth chart",
                    "position": position,
                    "note": (
                        "Unique highest depth-chart placement. "
                        "Not confirmed starting status or "
                        "position minutes."
                    ),
                })
                return position, evidence

        evidence["note"] = (
            "No unique depth-chart role. Using roster position; "
            "broad G/F labels receive no position adjustment."
        )

    except Exception as error:
        evidence["note"] = (
            "Depth-chart lookup unavailable: "
            f"{type(error).__name__}. Using roster position."
        )

    return roster_position, evidence


def engine_no_vig(card, rows=None):
    from market_compare import compare_no_vig
    return compare_no_vig(card,(st.session_state.get("v4_rows",[]) if rows is None else rows) + (card.get("Sportsbook Quotes") or []),
                          normalize_player,engine_team_key,market_columns,fantasy_weights)


def calculate_player_projection(
    history, card, season, team_name, position,
    advanced=None, position_data=None,
):
    current_time = pd.Timestamp.now(tz="UTC")
    start = pd.to_datetime(
        card["Start (UTC)"], utc=True, errors="coerce"
    )

    if pd.isna(start) or start <= current_time:
        raise ValueError(
            "New projections require a future fixture start time."
        )

    current_year = (
        current_time.year
        if current_time.month >= 10
        else current_time.year - 1
    )
    current_season_label = (
        f"{current_year}-{str(current_year + 1)[-2:]}"
    )

    if season != current_season_label:
        raise ValueError(
            "Choose the current season for a pregame projection."
        )

    columns = market_columns(card)
    if not columns:
        raise ValueError(
            "This market's scoring is not mapped yet."
        )

    line = float(card["Line"])
    if not math.isfinite(line) or line <= 0:
        raise ValueError(
            "A verified positive prop line is required."
        )

    sample = history.copy()
    sample["GAME_DATE"] = pd.to_datetime(
        sample["GAME_DATE"], utc=True
    )
    sample = sample[
        (sample["GAME_DATE"] < current_time)
        & (sample["SEASON"] == season)
    ]
    sample["MIN"] = pd.to_numeric(
        sample["MIN"], errors="coerce"
    )
    sample = sample[
        sample["MIN"].between(0.01, 70)
    ]
    sample = (
        sample.drop_duplicates("GAME_ID")
        .sort_values("GAME_DATE", ascending=False)
    )

    if len(sample) < 3:
        raise ValueError(
            "At least 3 current-season appearances are needed."
        )

    # Shrink recent playing time toward a starter-role prior before
    # applying pace or positional matchup adjustments.
    minute_sample = pd.to_numeric(sample.head(5)["MIN"], errors="coerce").dropna()
    n = len(minute_sample)
    if not n:
        raise ValueError("Missing usable recent minutes.")
    mean_min = float(minute_sample.mean())
    k = 5.0
    # Position-defense data does not supply positional playing-time means.
    prior_mean = 28.0
    minutes = min((n * mean_min + k * prior_mean) / (n + k), 48.0)
    estimates = {}
    components = []
    warnings = []

    if len(sample) < 10:
        warnings.append(
            "Small sample: fewer than 10 current-season appearances."
        )

    pace_factor = 1.0
    opponent = None
    advanced_frame = None

    if advanced is not None:
        advanced_frame = advanced["data"].copy()
        advanced_frame["_key"] = (
            advanced_frame["TEAM_NAME"].map(engine_team_key)
        )
        lookup = advanced_frame.set_index("_key")

        names = [
            engine_team_key(name)
            for name in str(card["Game"]).split(" vs ")
        ]
        own = engine_team_key(team_name)
        opponents = [
            name for name in names if name != own
        ]

        if (
            len(names) == 2
            and own in names
            and len(opponents) == 1
        ):
            candidate = opponents[0]

            if own in lookup.index and candidate in lookup.index:
                opponent = candidate
                own_pace = float(lookup.loc[own, "PACE"])
                opponent_pace = float(
                    lookup.loc[opponent, "PACE"]
                )
                game_pace = (own_pace + opponent_pace) / 2
                pace_factor = max(
                    0.90,
                    min(1.10, game_pace / own_pace),
                )

    if opponent is None:
        warnings.append(
            "Pace adjustment unavailable; pace factor is 1.0."
        )

    stat_labels = {
        "PTS": "Points",
        "REB": "Rebounds",
        "AST": "Assists",
        "FG3M": "Threes made",
        "STL": "Steals",
        "BLK": "Blocks",
        "TOV": "Turnovers",
    }

    position_rows = None

    if (
        position_data is not None
        and position in ("PG", "SG", "SF", "PF", "C")
    ):
        position_rows = position_data["data"]
        position_rows = position_rows[
            position_rows["Position"] == position
        ].copy()
        position_rows["_key"] = (
            position_rows["Team"].map(engine_team_key)
        )
    else:
        warnings.append(
            "Exact position or position-defense data unavailable; "
            "no position adjustment applied."
        )

    for stat in columns:
        values = pd.to_numeric(
            sample[stat], errors="coerce"
        )
        games = sample[
            values.notna() & values.ge(0)
        ].head(15).copy()

        if len(games) < 3:
            raise ValueError(
                f"Fewer than 3 usable {stat} appearances."
            )

        games[stat] = pd.to_numeric(games[stat])
        rate = float(
            games[stat].sum() / games["MIN"].sum()
        )
        matchup = 1.0

        if position_rows is not None and opponent is not None:
            label = stat_labels[stat]
            allowed = position_rows[
                position_rows["_key"] == opponent
            ]

            if len(allowed) == 1 and advanced_frame is not None:
                mean_allowed = float(
                    position_rows[label].mean()
                )
                pace_lookup = advanced_frame.set_index(
                    "_key"
                )["PACE"]
                opponent_pace = float(
                    pace_lookup.loc[opponent]
                )
                league_pace = float(
                    advanced_frame["PACE"].mean()
                )

                if mean_allowed > 0:
                    # Pace is applied separately in the final estimate.
                    residual = float(allowed.iloc[0][label]) / mean_allowed

                    matchup = max(
                        0.90,
                        min(
                            1.10,
                            1 + 0.25 * (residual - 1),
                        ),
                    )

        estimate = minutes * rate * pace_factor * matchup

        if not math.isfinite(estimate):
            raise ValueError(
                "Calculation produced an invalid value."
            )

        estimates[stat] = estimate
        components.append({
            "Stat": stat,
            "Games": len(games),
            "Per minute": rate,
            "Expected minutes": minutes,
            "Pace factor": pace_factor,
            "Position factor": matchup,
            "Projection": estimate,
        })

    projection = sum(estimates.values())

    # Evidence only: retain prior-season appearances already fetched by ESPN.
    # The current-season analytical sample and all calculations stay unchanged.
    frozen_history = history.copy()
    frozen_history["GAME_DATE"] = pd.to_datetime(frozen_history["GAME_DATE"], utc=True, errors="coerce")
    frozen_history["MIN"] = pd.to_numeric(frozen_history["MIN"], errors="coerce")
    frozen_history = frozen_history[
        (frozen_history["GAME_DATE"] < current_time)
        & frozen_history["MIN"].between(0.01, 70)
    ].sort_values("GAME_DATE", ascending=False).drop_duplicates("GAME_ID")

    return {
        "version": ENGINE_VERSION,
        "projection": projection,
        "direction": "MORE" if projection > line else "LESS",
        "line": line,
        "gap": projection - line,
        "tie": abs(projection - line) < 1e-9,
        "minutes": minutes,
        "team": team_name,
        "position": position,
        "components": components,
        "warnings": warnings,
        "games": frozen_history.head(30).to_json(
            orient="records", date_format="iso"
        ),
        "advanced": (
            None if advanced is None else {
                "fetched_at": advanced["fetched_at"],
                "rows": advanced["data"].to_dict(
                    orient="records"
                ),
            }
        ),
        "position_data": (
            None if position_data is None else {
                "fetched_at": position_data["fetched_at"],
                "rows": position_data["data"].to_dict(
                    orient="records"
                ),
            }
        ),
    }


def render_calculated_pick(history, card, season):
    st.markdown("#### Calculated projection")

    try:
        matched_identity = resolve_player(card["Player"])
        if matched_identity is None:
            raise ValueError(
                "A unique ESPN player identity is required."
            )

        names = {
            engine_team_key(name)
            for name in str(card["Game"]).split(" vs ")
        }
        teams = [
            team for team in espn_teams()
            if engine_team_key(team["displayName"]) in names
        ]

        if len(teams) != 2:
            raise ValueError(
                "Both fixture teams must be identified."
            )

        matches = []

        for team in teams:
            url = ESPN_BASE + f"teams/{team['id']}/roster"
            roster = saved_fetch(
                url, {}, ttl_seconds=300
            )

            for athlete in roster.get("athletes", []):
                if str(athlete.get("id")) == str(matched_identity[0]):
                    matches.append((
                        team,
                        athlete,
                        cached_response_time(url, {}),
                    ))

        if len(matches) != 1:
            raise ValueError(
                "Player must match exactly one fixture roster."
            )

        team, athlete, roster_time = matches[0]
        position, position_evidence = engine_position(
            team, athlete, season
        )
        st.caption(
            f"Position source: {position_evidence['source']} · "
            f"{position_evidence['note']}"
        )

        advanced = None
        position_data = None
        missing = []

        try:
            advanced = load_team_advanced(season)
        except Exception:
            missing.append(
                "Team pace feed unavailable; no pace adjustment."
            )

        try:
            position_data = load_position_defense()
        except Exception:
            missing.append(
                "Position-defense feed unavailable; "
                "no position adjustment."
            )

        result = calculate_player_projection(
            history,
            card,
            season,
            team["displayName"],
            position,
            advanced,
            position_data,
        )

        market = engine_no_vig(card)
        result["position_evidence"] = position_evidence
        result["market"] = market
        result["kalshi"] = render_kalshi(card)
        result["game_context"] = engine_game_context(card)
        render_game_context(result["game_context"])
        result["roster"] = {
            "fetched_at": roster_time,
            "athlete": athlete,
        }
        result["availability_check"] = st.session_state.get(
            f"availability_v3_{card['Fixture ID']}_{matched_identity[0]}"
        )
        result["warnings"].extend(missing)
        result["warnings"].append(
            "Conditional on playing the estimated minutes. "
            "Injury-driven role changes, confirmed lineups, "
            "and blowout minutes changes are not modeled."
        )

        event, competition = workflow.event_for(card)
        availability = workflow.availability(
            matched_identity[0], team["id"]
        )
        result = workflow.enrich(
            result, history, card, athlete, event["id"],
            result["game_context"], availability
        )
        frozen = workflow.freeze(
            card, result, season,
            {"roster": athlete, "roster_fetched_at": roster_time}
        )
        result = frozen["result"]
        saved = True

    except Exception as error:
        st.error(
            "Projection unavailable: "
            f"{type(error).__name__}: {error}"
        )
        return

    icon = (
        "🟢 ↑" if result["direction"] == "MORE" else "🔴 ↓"
    )
    st.subheader(
        f"{icon} {result['direction']} · "
        f"Projection {result['projection']:.2f}"
    )
    st.write(
        f"Line: **{result['line']:g}** · "
        f"Projected difference: **{result['gap']:+.2f}**"
    )
    st.write(
        f"Estimated minutes: **{result['minutes']:.1f}** · "
        f"Matchup position: **{position}**"
    )

    if __import__("probability_calibration").display_probability(result) is not None:
        st.write(
            "**Calibrated hit probability:** "
            f"{__import__('probability_calibration').display_probability(result):.1%} · "
            f"{result.get('probability_sample_games', 0)} recent games"
        )
        st.caption(result.get(
            "probability_note",
            "Experimental estimate; see the hit-rate tracker "
            "for realized performance."
        ))

    if result["tie"]:
        st.caption(
            "Projection equals line. LESS is only a fixed "
            "tie-break, with no projected edge."
        )

    st.dataframe(
        pd.DataFrame(result["components"]).round(4),
        hide_index=True,
        use_container_width=True,
    )

    if market:
        st.write(
            f"DraftKings no-vig MORE: **{market['more']:.1%}** · "
            f"LESS: **{market['less']:.1%}**"
        )
        st.caption(
            "Matching same-market prices only. "
            "These are market estimates, not the model's "
            "win probabilities. They are not blended into "
            "the projection."
        )
    else:
        st.caption(
            "No-vig unavailable: no unique matching "
            "DraftKings over/under price pair."
        )

    st.caption(
        "Initial formula: last-5 mean minutes × pooled last-15 "
        "stat/minute, using available current-season appearances. "
        "Pace adjustment capped at ±10%. Position adjustment "
        "uses 25% of the tempo-adjusted difference from the "
        "position average, capped at ±10%. These initial "
        "settings have not been validated."
    )

    for warning in dict.fromkeys(result["warnings"]):
        st.caption(warning)

    st.caption(
        "No OddsPAPI requests are made by this section. "
        "Learning reviews settled forecasts; initial formulas "
        "remain until a model passes its chronological holdout."
    )
    st.caption(
        "Pregame calculation recorded. The first frozen forecast "
        "is retained for official grading; reopening does not rewrite it."
        if saved else
        "Fixture started before saving; no pregame record saved."
    )
    st.caption(
        "Use the full workspace backup for forecasts, grades, "
        "paper records and models. Configure DATABASE_URL "
        "for permanent storage."
    )
def render_card_history(card):
    columns = market_columns(card)
    if columns is None:
        st.info(
            "History unavailable for this market or period. "
            "Scoring mapping needs verification."
        )
        return

    matched = resolve_player(str(card["Player"]))
    if matched is None:
        st.info(
            "No unique current roster match was found. "
            "Unmatched or ambiguous players remain unavailable."
        )
        return

    player_id, name = matched
    season = st.session_state.get(
        "nba_history_season", current_season()
    )
    key = f"{player_id}:{season}"
    history = st.session_state.get("deep_history", {}).get(key)

    if history is None:
        try:
            with st.spinner(
                "Loading this player's current and previous season..."
            ):
                history = fetch_player_history(player_id, name, season)
            history_cache = st.session_state.setdefault("deep_history", {})
            history_cache.pop(key, None)
            history_cache[key] = history
            while len(history_cache) > 3:
                history_cache.pop(next(iter(history_cache)))
        except Exception as error:
            st.error(
                "Historical data unavailable: "
                f"{type(error).__name__}: {error}"
            )
            return

    cutoff = pd.to_datetime(
        card["Start (UTC)"], utc=True, errors="coerce"
    )
    if pd.isna(cutoff):
        st.info(
            "Missing fixture start time: "
            "historical comparison unavailable."
        )
        return

    cutoff = min(cutoff, pd.Timestamp.now(tz="UTC"))
    sample = history[history["GAME_DATE"] < cutoff].copy()
    sample["VALUE"] = score_frame(sample, card)
    missing = int(sample["VALUE"].isna().sum())
    sample = sample.dropna(subset=["VALUE"]).sort_values(
        "GAME_DATE", ascending=False
    )

    summaries = []
    for n in (5, 10, 15, 20):
        label = (
            f"Last {n}" if len(sample) >= n
            else f"Last {n} ({len(sample)} available)"
        )
        summaries.append(
            window_summary(sample.head(n), float(card["Line"]), label)
        )

    current = sample[sample["SEASON"] == season]
    summaries.append(
        window_summary(current, float(card["Line"]), f"{season} season")
    )
    for location in ("Home", "Away"):
        summaries.append(
            window_summary(
                current[current["HOME_AWAY"] == location],
                float(card["Line"]),
                f"{season} {location}",
            )
        )

    h2h_games = None
    try:
        participants = str(card["Game"]).split(" vs ")
        lookup = {
            normalize_player(team["displayName"]): str(team["id"])
            for team in espn_teams()
        }
        ids = [
            lookup.get(normalize_player(participant))
            for participant in participants
        ]
        latest_team = (
            str(sample.iloc[0]["TEAM_ID"]) if not sample.empty else None
        )
        opponents = [
            team_id for team_id in ids
            if team_id and team_id != latest_team
        ]
        if (
            len(ids) == 2 and all(ids)
            and latest_team in ids and len(opponents) == 1
        ):
            h2h_games = sample[
                sample["OPPONENT_ID"] == opponents[0]
            ].head(15)
            summaries.append(
                window_summary(
                    h2h_games, float(card["Line"]), "H2H (up to 15 available)"
                )
            )
        else:
            st.caption(
                "H2H unavailable: current matchup/team "
                "mapping needs confirmation."
            )
    except Exception:
        st.caption("H2H unavailable: ESPN team mapping did not load.")

    st.markdown("#### Recent form & splits")
    summary_columns = st.columns(3)
    for column, label, frame in zip(summary_columns, ['Last 5 average','Last 15 average','H2H average'],
                                    [sample.head(5), sample.head(15), h2h_games]):
        value = None if frame is None or frame.empty else float(frame['VALUE'].mean())
        column.metric(label, f'{value:.2f}' if value is not None else '—')
    with st.expander("Game log · recent appearances"):
        limit = st.selectbox('Games to show', [15, 5, 10, 20, 50], key='detail_log_count_' + identity(card))
        log = sample.head(limit)[['GAME_DATE', 'MATCHUP', 'MIN', 'VALUE']].copy()
        log['GAME_DATE'] = pd.to_datetime(log['GAME_DATE'], utc=True).dt.tz_convert('America/Los_Angeles').dt.strftime('%b %d, %Y')
        log = log.rename(columns={'GAME_DATE':'Date (Pacific)','MATCHUP':'Opponent','MIN':'Minutes','VALUE':ui_stat(card)})
        st.dataframe(log, hide_index=True, use_container_width=True, height=350)
        st.caption(f'{len(log)} displayed · {len(sample)} verified appearances loaded across the selected seasons.')
    st.markdown("#### Window averages & home/away")
    st.dataframe(
        pd.DataFrame(summaries),
        hide_index=True,
        use_container_width=True,
    )
    st.caption(
        "Regular-season appearances only. Rolling windows may span "
        "two seasons. Home/away uses the selected season. MORE/LESS "
        "percentages include ties in the denominator; platform "
        "settlement is not applied. Historical rates are not "
        "predicted probabilities."
    )
    if missing:
        st.warning(
            f"{missing} games excluded because a required stat was missing."
        )
    if sample.empty:
        return

    st.caption(
        f"Loaded coverage: {sample['GAME_DATE'].min():%Y-%m-%d} "
        f"to {sample['GAME_DATE'].max():%Y-%m-%d}."
    )
    if not current.empty:
        st.caption(
            f"Current season average minutes: {current['MIN'].mean():.1f}"
        )
    else:
        st.caption("No selected-season appearances returned.")

    st.markdown("#### Head-to-head stat averages")
    if h2h_games is None:
        st.info("H2H unavailable: opponent mapping could not be confirmed.")
    elif h2h_games.empty:
        st.info("No H2H appearances found in the loaded seasons.")
    else:
        labels = {
            "MIN": "Minutes", "PTS": "Points", "REB": "Rebounds",
            "AST": "Assists", "STL": "Steals", "BLK": "Blocks",
            "TOV": "Turnovers", "FG3M": "Threes made",
        }
        h2h_rows = []
        for column, label in labels.items():
            if column in (["MIN"] + columns) and column in h2h_games.columns:
                values = pd.to_numeric(
                    h2h_games[column], errors="coerce"
                ).dropna()
                h2h_rows.append({
                    "Stat": label,
                    "Average": (
                        round(float(values.mean()), 2)
                        if not values.empty else None
                    ),
                    "Games with data": len(values),
                })

        st.dataframe(
            pd.DataFrame(h2h_rows),
            hide_index=True,
            use_container_width=True,
        )
        seasons_shown = ", ".join(
            sorted(h2h_games["SEASON"].dropna().unique())
        )
        st.caption(
            f"{len(h2h_games)} H2H appearances · Seasons: {seasons_shown} · "
            f"{h2h_games['GAME_DATE'].min():%Y-%m-%d} to "
            f"{h2h_games['GAME_DATE'].max():%Y-%m-%d}. "
            "Historical results against the team, not a specific defender."
        )



# ---------------- SAVED WORKSPACE AND KALSHI ----------------

def workspace_store(key, value):
    con = history_connection()
    try:
        with con:
            con.execute(
                "CREATE TABLE IF NOT EXISTS workspace "
                "(key TEXT PRIMARY KEY, payload TEXT)"
            )
            con.execute(
                "INSERT OR REPLACE INTO workspace VALUES (?,?)",
                (key, encode(value)),
            )
    finally:
        con.close()


def workspace_load(key):
    con = history_connection()
    try:
        con.execute(
            "CREATE TABLE IF NOT EXISTS workspace "
            "(key TEXT PRIMARY KEY, payload TEXT)"
        )
        row = con.execute(
            "SELECT payload FROM workspace WHERE key=?",
            (key,),
        ).fetchone()
        return json.loads(row[0]) if row else None
    finally:
        con.close()


BOARD_FIELDS = (
    "v4_rows", "v4_summary", "v4_errors", "v4_scan_at",
)


def validate_board(board):
    if (
        not isinstance(board, dict)
        or not all(key in board for key in BOARD_FIELDS)
    ):
        raise ValueError("Not a Sports Lab board backup.")

    if (
        not isinstance(board["v4_rows"], list)
        or len(board["v4_rows"]) > 100000
    ):
        raise ValueError("Invalid board rows.")

    required = {
        "Game", "Fixture ID", "Start (UTC)", "Platform",
        "Player", "Stat", "Stat Key", "Period", "Line",
        "Raw Handicap", "Direction", "Line Status", "Line Type",
        "Odds", "Market ID", "Outcome ID", "Player ID", "Decoded",
    }

    for row in board["v4_rows"]:
        if (
            not isinstance(row, dict)
            or not required.issubset(row)
        ):
            raise ValueError("Board row fields are missing.")

        if (
            row["Platform"] not in BOOKS
            or type(row["Decoded"]) is not bool
        ):
            raise ValueError("Invalid platform or decoding flag.")

        if row["Decoded"]:
            line = float(row["Line"])
            if (
                not 0 < line <= 1000
                or row["Direction"] not in ("MORE", "LESS")
            ):
                raise ValueError("Invalid decoded threshold.")

    if (
        not isinstance(board["v4_summary"], list)
        or not isinstance(board["v4_errors"], list)
    ):
        raise ValueError("Invalid board metadata.")

    stamp = pd.to_datetime(
        board["v4_scan_at"], utc=True, errors="raise"
    )
    if (
        pd.isna(stamp)
        or stamp > pd.Timestamp.now(tz="UTC") + pd.Timedelta(minutes=5)
    ):
        raise ValueError("Invalid scan time.")

    return {key: board[key] for key in BOARD_FIELDS}


def render_saved_workspace(controls=True):
    # Scheduled workers write the shared store, not Streamlit's local SQLite file.
    # Always prefer the newer shared board so browser sessions see imported plays.
    try:
        remote = workflow_store.get("board", "board") or {}
        if remote.get("v4_rows"):
            remote_stamp = str(remote.get("v4_scan_at") or "")
            session_stamp = str(st.session_state.get("v4_scan_at") or "")
            if ("v4_rows" not in st.session_state or remote_stamp > session_stamp
                    or remote.get("_side_metadata_revision")!=st.session_state.get("_ui_side_metadata_revision")
                    or (remote_stamp == session_stamp and
                        len(remote.get("v4_rows") or []) != len(st.session_state.get("v4_rows") or []))):
                st.session_state.update(validate_board(remote))
                st.session_state["_ui_side_metadata_revision"]=remote.get("_side_metadata_revision")
                gc.collect()
        elif "v4_rows" not in st.session_state:
            local = workspace_load("board")
            if local:
                st.session_state.update(validate_board(local))
    except Exception as error:
        if "v4_rows" not in st.session_state:
            st.warning(f"Saved board could not be restored: {error}")

    if not controls:
        return

    with st.expander("Save / restore scanned board — no odds calls"):
        st.caption(
            "Download this backup before updating code. "
            "Restore it if local storage was reset. "
            "Original scan times are preserved; restoring "
            "does not refresh prices."
        )
        if "v4_rows" in st.session_state:
            board = {
                key: st.session_state.get(key)
                for key in BOARD_FIELDS
            }
            st.download_button(
                "Download board backup",
                encode(board),
                "sports_lab_board.json",
                "application/json",
            )

        uploaded = st.file_uploader(
            "Restore board backup",
            type=["json"],
            key="restore_board_upload",
        )
        if st.button(
            "Restore saved board",
            disabled=uploaded is None,
        ):
            try:
                if uploaded.size > 25 * 1024 * 1024:
                    raise ValueError("Backup exceeds 25 MB.")

                board = validate_board(
                    json.loads(uploaded.getvalue())
                )
                workspace_store("board", board)
                st.session_state.update(board)
                st.session_state.pop("selected_prop_card", None)
                st.rerun()
            except Exception as error:
                st.error(f"Restore failed: {error}")

    if "v4_scan_at" in st.session_state:
        stamp = pd.to_datetime(
            st.session_state["v4_scan_at"], utc=True
        )
        age = max(
            0,
            (pd.Timestamp.now(tz="UTC") - stamp).total_seconds() / 60,
        )
        st.caption(
            f"Saved board age: {age:.0f} minutes. "
            "New prices require the explicit scan button."
        )
        if age > 30:
            st.warning(
                "Saved odds are over 30 minutes old. "
                "Projections can use this board, but confirm "
                "current lines and prices before acting."
            )


@st.cache_data(ttl=60, max_entries=5, show_spinner=False)
def kalshi_public(path, params=None):
    # Provider retired; preserve historical compatibility without network calls.
    return {}


def native_kalshi_quote(card):
    columns = market_columns(card)
    series_map = {
        "KXNBAPTS": ["PTS"],
        "KXNBAREB": ["REB"],
        "KXNBAAST": ["AST"],
        "KXNBA3PT": ["FG3M"],
        "KXNBASTL": ["STL"],
        "KXNBABLK": ["BLK"],
        "KXNBAPA": ["PTS", "AST"],
        "KXNBAPR": ["PTS", "REB"],
        "KXNBARA": ["REB", "AST"],
        "KXNBAPRA": ["PTS", "REB", "AST"],
    }
    series = {
        frozenset(value): key
        for key, value in series_map.items()
    }.get(frozenset(columns or []))

    if not series:
        raise ValueError(
            "Native contract mapping is not available for this stat."
        )

    line = float(card["Line"])
    if (
        not math.isfinite(line)
        or abs((line + 0.5) - round(line + 0.5)) > 1e-6
    ):
        raise ValueError(
            "Only exact half-point thresholds map "
            "to these Kalshi contracts."
        )

    start = pd.to_datetime(card["Start (UTC)"], utc=True)
    if pd.Timestamp.now(tz="UTC") >= start:
        raise ValueError("Pregame quotes are closed for this fixture.")

    names = {
        engine_team_key(name)
        for name in str(card["Game"]).split(" vs ")
    }
    teams = [
        team for team in espn_teams()
        if engine_team_key(team["displayName"]) in names
    ]
    if len(teams) != 2:
        raise ValueError(
            "Matchup teams could not be uniquely verified."
        )

    aliases = {
        "GS": "GSW", "NY": "NYK", "NO": "NOP", "SA": "SAS",
        "WSH": "WAS", "PHO": "PHX", "UTAH": "UTA",
    }
    codes = [
        aliases.get(team["abbreviation"], team["abbreviation"])
        for team in teams
    ]
    date = start.tz_convert(
        "America/New_York"
    ).strftime("%y%b%d").upper()

    found = {}
    for first, second in (codes, codes[::-1]):
        event_ticker = f"{series}-{date}{first}{second}"
        event = kalshi_public("events/" + event_ticker)
        metadata = event.get("event", {})

        if (
            metadata.get("event_ticker") != event_ticker
            or metadata.get("series_ticker") != series
        ):
            continue

        for market in event.get(
            "markets", metadata.get("markets", [])
        ):
            title = str(
                market.get("title")
                or market.get("yes_sub_title", "")
            )
            player_name = title.split(":", 1)[0]

            if (
                normalize_player(player_name)
                != normalize_player(card["Player"])
            ):
                continue
            if (
                market.get("strike_type") != "greater"
                or market.get("market_type") != "binary"
            ):
                continue
            if abs(
                float(market.get("floor_strike", -999)) - line
            ) > 1e-6:
                continue
            if market.get("event_ticker") != event_ticker:
                continue

            found[market["ticker"]] = market

    if len(found) != 1:
        raise ValueError(
            "No unique native Kalshi contract matches "
            "this player, fixture and exact line."
        )

    ticker = next(iter(found))
    market = kalshi_public("markets/" + ticker).get("market", {})

    if (
        market.get("ticker") != ticker
        or market.get("status") not in ("active", "open")
    ):
        raise ValueError("Matched contract is not active.")

    if (
        pd.to_datetime(market["close_time"], utc=True)
        <= pd.Timestamp.now(tz="UTC")
    ):
        raise ValueError("Matched contract has closed.")

    if float(market.get("notional_value_dollars", "1")) != 1:
        raise ValueError("Unsupported contract payout.")

    quotes = []
    for side, direction in (("yes", "MORE"), ("no", "LESS")):
        ask = float(market.get(side + "_ask_dollars") or "nan")
        if math.isfinite(ask) and 0 < ask < 1:
            quotes.append({
                "Contract": side.upper(),
                "Direction": direction,
                "Ask ($ / contract)": ask,
                "Break-even before fees": f"{ask:.1%}",
            })

    return {
        "ticker": ticker,
        "quotes": quotes,
        "rules": market.get("rules_primary", ""),
        "secondary_rules": market.get("rules_secondary", ""),
        "raw": market,
        "read_at": datetime.now(timezone.utc).isoformat(),
    }


def render_kalshi(card):
    if str(card.get("Platform", "")).lower() != "kalshi":
        return None

    st.markdown("#### Kalshi contract pricing")
    try:
        quote = native_kalshi_quote(card)
        st.caption(quote["ticker"])

        if quote["quotes"]:
            st.dataframe(
                pd.DataFrame(quote["quotes"]),
                hide_index=True,
                use_container_width=True,
            )
        else:
            st.info("No valid ask quote returned.")

        st.caption(
            "Indicative public quotes, cached up to 60 seconds. "
            "Exchange prices are separate from sportsbook "
            "no-vig estimates and the model projection."
        )

        with st.expander("Kalshi cost and fee estimate"):
            quantity = int(st.number_input(
                "Contracts",
                min_value=1,
                max_value=10000,
                value=1,
                key="kalshi_qty",
            ))
            precision = st.selectbox(
                "Balance rounding",
                [
                    "Direct member ($0.0001)",
                    "Non-direct member ($0.01)",
                ],
                key="kalshi_precision",
            )

            try:
                fees = kalshi_fee_metadata(
                    kalshi_public, quote["ticker"]
                )
                book = kalshi_public(
                    "markets/" + quote["ticker"] + "/orderbook"
                ).get("orderbook_fp", {})

                costs = []
                for row in quote["quotes"]:
                    side = row["Contract"].lower()
                    opposite = "no" if side == "yes" else "yes"
                    ask = row["Ask ($ / contract)"]

                    depth = sum(
                        float(level[1])
                        for level in book.get(
                            opposite + "_dollars", []
                        )
                        if abs(
                            1 - float(level[0]) - ask
                        ) < 1e-6
                    )

                    estimate = fee_estimate(
                        ask,
                        quantity,
                        fees["multiplier"],
                        ".0001" if precision.startswith("Direct")
                        else ".01",
                    )
                    costs.append({
                        "Side": side.upper(),
                        "Contracts": quantity,
                        "At best ask": depth,
                        "Enough displayed depth": depth >= quantity,
                        "Fee estimate ($)": estimate["fee"],
                        "Total cost estimate ($)": estimate["total"],
                        "Break-even with fee": (
                            f"{estimate['break_even']:.2%}"
                        ),
                    })

                quote["fee_metadata"] = fees
                st.dataframe(
                    pd.DataFrame(costs),
                    hide_index=True,
                    use_container_width=True,
                )
                st.caption(
                    "Estimate assumes one all-taker fill at the "
                    "displayed ask and selected balance precision. "
                    "Partial fills, rebates and broker-specific "
                    "fees may differ. No order is submitted."
                )
            except Exception as error:
                st.info(
                    f"Fee/depth estimate unavailable: {error}"
                )

        with st.expander("Kalshi settlement rules"):
            st.write(quote["rules"])
            st.write(quote["secondary_rules"])

        return quote

    except Exception as error:
        st.info(f"Kalshi price unavailable: {error}")
        return {
            "available": False,
            "reason": str(error),
        }


# Resolve directly against current matchup rosters.

_seed_resolve_player = resolve_player


def _resolve_player_current(name):
    card = st.session_state.get("selected_prop_card", {})
    if not card:
        return _seed_resolve_player(name)

    names = {
        engine_team_key(value)
        for value in str(card.get("Game", "")).split(" vs ")
    }
    matches = {}

    for team in espn_teams():
        if engine_team_key(team["displayName"]) not in names:
            continue

        roster = saved_fetch(
            ESPN_BASE + f"teams/{team['id']}/roster",
            {},
            ttl_seconds=300,
        )
        for athlete in roster.get("athletes", []):
            if (
                normalize_player(athlete.get("displayName", ""))
                == normalize_player(name)
            ):
                matches[str(athlete["id"])] = athlete["displayName"]

    return next(iter(matches.items())) if len(matches) == 1 else None


def resolve_player(name):
    try:
        return _resolve_player_current(name)
    except Exception:
        return None


# ---------------- PRIZEPICKS FANTASY SCORING ----------------

_base_market_columns = market_columns


def fantasy_weights(card):
    name = str(card.get("Stat", "")).lower()
    if (
        "fantasy" in name
        and card.get("Platform") == "prizepicks"
        and str(card.get("Period", "")).lower() == "result"
    ):
        return {
            "PTS": 1.0,
            "REB": 1.2,
            "AST": 1.5,
            "STL": 3.0,
            "BLK": 3.0,
            "TOV": -1.0,
        }
    return None


def market_columns(card):
    weights = fantasy_weights(card)
    return list(weights) if weights else _base_market_columns(card)


def score_frame(frame, card):
    columns = market_columns(card)
    weights = fantasy_weights(card) or {
        column: 1.0 for column in columns
    }
    numeric = frame[columns].apply(
        pd.to_numeric, errors="coerce"
    )
    return numeric.mul(
        pd.Series(weights)
    ).sum(axis=1, min_count=len(columns))


_base_calculate_player_projection = calculate_player_projection


def calculate_player_projection(
    history, card, season, team_name, position,
    advanced=None, position_data=None, news_context=None,
):
    result = _base_calculate_player_projection(
        history, card, season, team_name, position,
        advanced, position_data,
    )
    from season_anchors import pregame_season_totals
    result.update(pregame_season_totals(history,season,min(pd.Timestamp.now(tz='UTC'),pd.to_datetime(card['Start (UTC)'],utc=True))))
    weights = fantasy_weights(card)

    if weights:
        for component in result["components"]:
            component["Fantasy weight"] = weights[component["Stat"]]

        result["projection"] = sum(
            component["Projection"] * weights[component["Stat"]]
            for component in result["components"]
        )
        result["gap"] = result["projection"] - float(card["Line"])
        result["direction"] = (
            "MORE" if result["gap"] > 0 else "LESS"
        )
        result["tie"] = abs(result["gap"]) < 1e-9
        result["scoring"] = {
            "platform": "PrizePicks",
            "weights": weights,
            "source": (
                "https://www.prizepicks.com/playbook-article/"
                "how-to-play-prizepicks-nba-fantasy-scoring-system"
            ),
        }

    if news_context:
        from injury_news import apply_usage
        apply_usage(result, news_context, weights)
        result["gap"] = result["projection"] - float(card["Line"])
        result["direction"] = "MORE" if result["gap"] > 0 else "LESS"
        result["tie"] = abs(result["gap"]) < 1e-9
    return result


# Emergency mode deliberately uses only browser-session memory.
# It never creates a second permanent database or changes Neon records.
class OfflineSessionStore:
    remote = False
    offline = True

    def __init__(self):
        self.records = st.session_state.setdefault("_sports_lab_offline_records_v1", {})

    def put(self, namespace, key, value, immutable=False):
        record_key = (namespace, key)
        if not immutable or record_key not in self.records:
            self.records[record_key] = value

    def get(self, namespace, key, default=None):
        return self.records.get((namespace, key), default)

    def items(self, namespace):
        return [(key, value) for (ns, key), value in self.records.items() if ns == namespace]

    def forecast_dates(self):
        return sorted({slate_day(stamp) for ns, key in self.records
                       if ns == 'forecast' and pd.notna(stamp := utc_timestamp(
                           self.records[ns, key].get('card', {}).get('Start (UTC)')))}, reverse=True)

    def forecast_items(self, day=None, metadata_only=False, upcoming_after=None):
        records = []
        for (namespace, key), value in self.records.items():
            if namespace != 'forecast':
                continue
            stamp = utc_timestamp(value.get('card', {}).get('Start (UTC)'))
            if day is not None and (pd.isna(stamp) or slate_day(stamp) != day):
                continue
            if upcoming_after is not None and (pd.isna(stamp) or stamp < utc_timestamp(upcoming_after)):
                continue
            records.append((key, compact_forecast(value)))
        return records

    def research_forecast_items(self, day=None):
        return self.forecast_items(day=day)

    def items_by_keys(self, namespace, keys):
        return {key: self.records[namespace, key] for key in keys if (namespace, key) in self.records}

    def namespace_count(self, namespace):
        return sum(ns == namespace for ns, _ in self.records)

    def page_items(self, namespace, page=1):
        from itertools import islice

        records = ((key, value) for (ns, key), value in self.records.items() if ns == namespace)
        return list(islice(records, (page - 1) * 50, page * 50))

    def combo_dates(self):
        return sorted({combo['day'] for _, combo in self.items('combo') if combo.get('day')}, reverse=True)

    def combo_audit_items(self, day=None, recent_limit=None, *, after=None):
        combos = [(key, combo, self.get('combo_grade', key, {}))
                  for key, combo in self.items('combo')
                  if key != 'dashboard:goblin-suggestions' and (day is None or combo.get('day') == day)]
        if after is not None:
            return sorted((item for item in combos if item[0] > after), key=lambda item: item[0])[:50]
        if recent_limit is not None:
            return sorted(combos, key=lambda item: item[1].get('created_at', ''), reverse=True)[:recent_limit]
        return combos

    def moved_line_previews(self, day, published_at, offset=0):
        return []

    def export(self):
        return encode({"format": "sports-lab-workspace-v2", "records": [
            [ns, key, encode(value), now()] for (ns, key), value in self.records.items()
        ]})

    def restore(self, value):
        if value.get("format") != "sports-lab-workspace-v2":
            raise ValueError("Unsupported workspace backup")
        checked = []
        for entry in value.get("records", []):
            if not isinstance(entry, list) or len(entry) != 4:
                raise ValueError("Invalid workspace record")
            ns, key, payload, _updated = entry
            if not isinstance(ns, str) or not isinstance(key, str) or not isinstance(payload, str):
                raise ValueError("Invalid workspace record")
            checked.append((ns, key, json.loads(payload)))
        for ns, key, payload in checked:
            self.put(ns, key, payload, immutable=True)
        return len(checked)

# ---------------- COMPLETE NBA WORKFLOW ----------------

def current_season():
    stamp = datetime.now(timezone.utc)
    year = stamp.year if stamp.month >= 10 else stamp.year - 1
    return f"{year}-{str(year + 1)[-2:]}"


_database_url = (
    os.getenv("DATABASE_URL")
    or setting("DATABASE_URL", "")
)

# Prefer Turso when configured; otherwise use PostgreSQL. The UI remains
# available with an explicitly temporary browser-session workspace.
_database_online = False
_db_failure = None
_turso_url = setting('TURSO_DATABASE_URL', '')
_turso_token = setting('TURSO_AUTH_TOKEN', '')
if _turso_url or (_database_url and str(_database_url).strip()):
    try:
        workflow_store = TursoStore(_turso_url, _turso_token) if _turso_url else Store(url=_database_url)
        _database_online = True
    except Exception as exc:
        _db_failure = type(exc).__name__
        _db_hint = str(exc) if _turso_url and type(exc) in (RuntimeError, ValueError) else storage_failure_hint(exc)
        print(f"SPORTS_LAB_DB_DIAGNOSTIC stage=connect exception_type={_db_failure} mode=offline_session", flush=True)

if not _database_online:
    workflow_store = OfflineSessionStore()
    st.info(globals().get("_db_hint", "Add top-level TURSO_DATABASE_URL and TURSO_AUTH_TOKEN in Streamlit Secrets for permanent storage."))
    st.caption('Storage configuration detected: Turso URL ' + ('present' if _turso_url else 'missing') +
               ' · Turso token ' + ('present' if _turso_token else 'missing') +
               ' · Attempted provider: ' + ('Turso' if _turso_url else 'PostgreSQL' if _database_url else 'none'))
    st.warning(
        "Permanent storage is unavailable. Sports Lab is running in "
        "TEMPORARY SESSION MODE: new saves, frozen picks and ROI changes "
        "are NOT stored permanently and may disappear when the session ends. "
        "Existing remote records have not been changed."
    )
    st.download_button(
        "Download temporary workspace backup",
        data=workflow_store.export(),
        file_name="sports_lab_temporary_workspace.json",
        mime="application/json",
        key="offline_backup_top",
    )

workflow = Workflow(globals(), workflow_store)
import projection_v2
projection_v2.install(globals())  # Offline replay only; live engine is unchanged.
_local_workspace_load = workspace_load


def workspace_store(key, value):
    workflow_store.put("board", key, value)
def workspace_load(key):
    value = workflow_store.get("board", key)
    if value is None:
        value = _local_workspace_load(key)
        if value is not None:
            workspace_store(key, value)
    return value


def pp_stat_key(label):
    label = re.sub(r"[^a-z0-9]", "", str(label).lower())
    mapping = {
        "points": ("PTS",), "rebounds": ("REB",),
        "assists": ("AST",), "steals": ("STL",),
        "blocks": ("BLK",), "turnovers": ("TOV",),
        "3ptmade": ("FG3M",), "3pointersmade": ("FG3M",),
        "ptsrebs": ("PTS", "REB"),
        "ptsasts": ("PTS", "AST"),
        "rebsasts": ("REB", "AST"),
        "ptsrebsasts": ("PTS", "REB", "AST"),
        "blksstls": ("BLK", "STL"),
        "fantasyscore": ("FANTASY",),
        "nbafantasyscore": ("FANTASY",),
    }
    return tuple(sorted(mapping.get(label, ())))


def pp_card_key(card):
    columns = (
        ("FANTASY",) if fantasy_weights(card)
        else tuple(sorted(market_columns(card) or ()))
    )
    start = pd.to_datetime(card.get("Start (UTC)"), utc=True)
    return normalize_player(card["Player"]), columns, start.isoformat()


def pp_nba_team_code(value):
    if isinstance(value, dict):
        value = value.get('abbreviation') or value.get('displayName') or value.get('name')
    key = normalize_player(value or '')
    teams = {
        'ATL':'Atlanta Hawks', 'BOS':'Boston Celtics', 'BKN':'Brooklyn Nets',
        'CHA':'Charlotte Hornets', 'CHI':'Chicago Bulls', 'CLE':'Cleveland Cavaliers',
        'DAL':'Dallas Mavericks', 'DEN':'Denver Nuggets', 'DET':'Detroit Pistons',
        'GSW':'Golden State Warriors', 'HOU':'Houston Rockets', 'IND':'Indiana Pacers',
        'LAC':'Los Angeles Clippers', 'LAL':'Los Angeles Lakers', 'MEM':'Memphis Grizzlies',
        'MIA':'Miami Heat', 'MIL':'Milwaukee Bucks', 'MIN':'Minnesota Timberwolves',
        'NOP':'New Orleans Pelicans', 'NYK':'New York Knicks', 'OKC':'Oklahoma City Thunder',
        'ORL':'Orlando Magic', 'PHI':'Philadelphia 76ers', 'PHX':'Phoenix Suns',
        'POR':'Portland Trail Blazers', 'SAC':'Sacramento Kings', 'SAS':'San Antonio Spurs',
        'TOR':'Toronto Raptors', 'UTA':'Utah Jazz', 'WAS':'Washington Wizards',
    }
    aliases = {'gs':'GSW','ny':'NYK','no':'NOP','sa':'SAS','wsh':'WAS','pho':'PHX','utah':'UTA','laclippers':'LAC'}
    if key in aliases:
        return aliases[key]
    for code,name in teams.items():
        if key in (normalize_player(code),normalize_player(name)):
            return code
    return None


def pp_nearby_fantasy_candidates(rows, item, source_start):
    """Allow a small feed-time offset only with independent two-team agreement."""
    player = item.get('player') or {}
    event = item.get('event') or {}
    team = pp_nba_team_code(player.get('team'))
    opponent = pp_nba_team_code(event.get('opponent'))
    if not team or not opponent or team == opponent:
        return []
    name = normalize_player(player.get('name',''))
    candidates = []
    for row in rows:
        if not row.get('Decoded') or str(row.get('Period','')).lower() != 'result':
            continue
        if normalize_player(row.get('Player','')) != name:
            continue
        if str(row.get('Player ID','')).lower() in ('','none','nan'):
            continue
        scheduled = pd.to_datetime(row.get('Start (UTC)'),utc=True,errors='coerce')
        if pd.isna(scheduled) or not today_pregame(scheduled):
            continue
        if scheduled.tz_convert(SLATE_TIMEZONE).date() != source_start.tz_convert(SLATE_TIMEZONE).date():
            continue
        if abs((scheduled-source_start).total_seconds()) > 15*60:
            continue
        teams = [pp_nba_team_code(t) for t in str(row.get('Game','')).split(' vs ')]
        if len(teams) != 2 or None in teams or set(teams) != {team,opponent}:
            continue
        candidates.append(row)
    return candidates


def pp_native_game_templates(rows, item, source_start):
    """Use independently saved game metadata; roster identity is checked later."""
    player=item.get('player') or {};event=item.get('event') or {}
    team=pp_nba_team_code(player.get('team'));opponent=pp_nba_team_code(event.get('opponent'))
    if not team or not opponent or team==opponent:return []
    games={}
    for row in rows:
        start=utc_timestamp(row.get('Start (UTC)'))
        teams={pp_nba_team_code(t) for t in str(row.get('Game','')).split(' vs ')}
        if (pd.isna(start) or not today_pregame(start) or teams!={team,opponent}
                or abs((start-source_start).total_seconds())>900):continue
        key=(str(row.get('Fixture ID')),start.isoformat())
        if not row.get('Fixture ID'):continue
        games[key]={'Fixture ID':row['Fixture ID'],'Game':row['Game'],
            'Start (UTC)':row['Start (UTC)'],'Player':player.get('name'),
            'Player ID':'','Period':'result','Platform':'prizepicks','Decoded':True}
    return list(games.values()) if len(games)==1 else []


def pp_merge_tiers(rows, projections, fetched, fantasy_only=False):
    templates = {}
    player_games = {}
    for row in rows:
        row_key = pp_card_key(row)
        if row.get("Platform") == "prizepicks":
            templates.setdefault(row_key, []).append(row)
        if (row.get("Decoded") and str(row.get("Period", "")).lower() == "result"
                and str(row.get("Player ID", "")).lower() not in ("", "none", "nan")):
            player_games.setdefault((row_key[0], row_key[2]), []).append(row)
    imported, matched = [], set()
    labels = {"standard": "Standard", "goblin": "Goblin", "demon": "Demon"}
    for item in projections:
        if item.get("is_demo") is not False or item.get("status") != "active":
            continue
        if str(item.get("league", "")).upper() != "NBA":
            continue
        market = item.get("market") or {}
        if str(market.get("period", "")).lower() != "full game":
            continue
        start = pd.to_datetime((item.get("event") or {}).get("starts_at"), utc=True, errors="coerce")
        if pd.isna(start) or start <= pd.Timestamp.now(tz="UTC"):
            continue
        key = (
            normalize_player((item.get("player") or {}).get("name", "")),
            pp_stat_key(market.get("stat")), start.isoformat(),
        )
        candidates = templates.get(key, [])
        if not candidates and key[1] == ("FANTASY",):
            # Borrow only a uniquely matched player/game identity; never its stat or line.
            candidates = player_games.get((key[0], key[2]), [])
        if not candidates and key[1] == ("FANTASY",):
            candidates = pp_nearby_fantasy_candidates(rows, item, start)
        if not candidates and key[1]:
            candidates = pp_native_game_templates(rows,item,start)
        if not key[1] or not candidates:
            continue
        if len({str(c["Player ID"]) for c in candidates}) != 1:
            continue
        if len({str(c["Fixture ID"]) for c in candidates}) != 1:
            continue
        line = numeric_line(item.get("line"))
        if line is None or not item.get("id"):
            continue
        from pp_side_fields import projection_sides
        selections,sides_known=projection_sides(item)
        groups = {}
        for selection in selections:
            side = str(selection.get("side", "")).upper()
            tier = labels.get(selection.get("tier"))
            if selection.get("available") is True and side in ("MORE", "LESS") and tier:
                groups.setdefault(tier, set()).add(side)
        if not groups and str(item.get('tier','')).lower()=='standard':
            # Preserve the threshold without falsely calling unknown sides a model PASS.
            groups['Standard']=set() if sides_known else None
        for tier, sides in groups.items():
            for side in sorted(sides or ()) or ['MORE']:
                row = dict(candidates[0])
                # Native data must never inherit a manual-observation claim.
                row.pop('Line Source',None);row.pop('Manual observed at',None)
                stat_names={('FANTASY',):'Fantasy Score',('PTS',):'Points',('REB',):'Rebounds',
                    ('AST',):'Assists',('STL',):'Steals',('BLK',):'Blocks',('TOV',):'Turnovers',
                    ('FG3M',):'3 Point FG',('PTS','REB'):'Points + Rebounds',
                    ('AST','PTS'):'Points + Assists',('AST','REB'):'Assists + Rebounds',
                    ('AST','PTS','REB'):'Points + Assists + Rebounds',('BLK','STL'):'Blocks + Steals'}
                row.update({'Platform':'prizepicks','Stat':stat_names[key[1]],
                    'Stat Key':'fantasy_score' if key[1]==('FANTASY',) else '+'.join(key[1]),'Period':'result'})
                row.update({
                    "Line": line, "Raw Handicap": line,
                    "Line Type": tier, "Direction": side,
                    "Market ID": "ppfeed:" + str(item["id"]),
                    "Outcome ID": "ppfeed:" + str(item["id"]) + ":" + side,
                    "Odds": None, "mainLine Flag": None,
                    "Decoded": True, "Line Status": "Provider tier-labelled threshold",
                    "Available Sides": sorted(sides) if sides is not None else None,
                    "Tier Source": "prizepicksapi.com",
                    "Tier Observed At": item.get("observed_at"),
                    "Tier Fetched At": item.get("_sports_lab_fetched_at") or fetched,
                    "Tier Projection ID": str(item["id"]),
                    "Tier Source Start (UTC)": start.isoformat(),
                    "Tier Time Match": ("Exact" if pd.to_datetime(row["Start (UTC)"],utc=True) == start else "Two-team verified; within 15 minutes"),
                })
                imported.append(row)
                matched.add((key, line))
    manual_newer={market_signature(r) for r in rows if r.get('Line Source') in ('Manual confirmation','PrizePicks web verification')
        and pd.notna(utc_timestamp(r.get('Web verified at') or r.get('Manual observed at')))
        and (pd.isna(utc_timestamp(fetched)) or utc_timestamp(r.get('Web verified at') or r.get('Manual observed at'))>=utc_timestamp(fetched))}
    imported=[r for r in imported if market_signature(r) not in manual_newer]
    replaced_projection_ids={str(r.get('Tier Projection ID')) for r in imported}
    kept = [r for r in rows if market_signature(r) in manual_newer or not (
        r.get("Platform") == "prizepicks"
        and (not fantasy_only or bool(fantasy_weights(r)))
        and (r.get("Tier Source") == "prizepicksapi.com" and str(r.get("Tier Projection ID")) in replaced_projection_ids or
             (pp_card_key(r), numeric_line(r.get("Line"))) in matched)
    )]
    if not imported:
        raise ValueError("No unique future player/game/stat matches. Existing board preserved.")
    return kept + imported, len(imported)


def fantasy_saved_records(records, grades, reference=None):
    current = pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    values = []
    for key, frozen in unique_forecasts(records):
        card = frozen.get('card') or {}
        if not fantasy_weights(card):
            continue
        start = utc_timestamp(card.get('Start (UTC)'))
        created = utc_timestamp(frozen.get('created_at'))
        result = frozen.get('result') or {}
        projection = ui_number(result.get('projection'))
        # Display only verifiable original predictions. Never generate a
        # retroactive forecast from an expired feed quote or final boxscore.
        if pd.isna(start) or pd.isna(created) or created >= start or projection is None:
            continue
        grade = grades.get(key) or {}
        outcome = grade.get('outcome', 'PENDING')
        if outcome == 'LATE_EXCLUDED':
            continue
        actual = ui_number(grade.get('actual')) if outcome in ('WIN', 'LOSS', 'TIE') else None
        values.append({'id':key, 'frozen':frozen, 'card':card,
            'date':start.tz_convert(SLATE_TIMEZONE).date().isoformat(),
            'start':start.isoformat(), 'upcoming':bool(start > current),
            'projection':projection, 'actual':actual, 'outcome':outcome})
    return sorted(values, key=lambda item:(item['start'],str(item['card'].get('Player')),float(item['card']['Line'])), reverse=True)


def earliest_game_first(cards):
    """Stable display order: earliest tipoff first, existing rank within each game."""
    def key(card):
        start = utc_timestamp(card.get('Start (UTC)'))
        return start.value if pd.notna(start) else float('inf')
    return sorted(cards, key=key)


def current_fantasy_records(rows, records, grades, reference=None):
    """Join current board quotes to immutable predictions; retired quotes stay in history."""
    index = forecast_index(records)
    joined = []
    for card in rows:
        if not fantasy_weights(card):
            continue
        frozen = saved_prediction(index, card)
        if frozen:
            key = frozen.get('id') or identity(frozen.get('card') or {})
            joined.append((key, dict(frozen, card=card)))
    values = fantasy_saved_records(joined, grades, reference)
    return sorted(values, key=lambda item: utc_timestamp(item['start']).value)


def fantasy_saved_summary(rows, records, grades, reference=None):
    current = pd.Timestamp.now(tz='UTC') if reference is None else utc_timestamp(reference)
    day = slate_day(current)
    saved = fantasy_saved_records(records, grades, current)
    today = [item for item in saved if item['date'] == day]
    imported = {}
    for card in rows:
        start = utc_timestamp(card.get('Start (UTC)'))
        if fantasy_weights(card) and pd.notna(start) and slate_day(start) == day:
            imported.setdefault(market_signature(card), card)
    return {'Imported Fantasy lines today (including started)':len(imported),
            'Upcoming imported Fantasy lines':sum(today_pregame(c.get('Start (UTC)'), current) for c in imported.values()),
            'Saved pregame Fantasy forecasts today':len(today),
            'Started Fantasy forecasts today':sum(not item['upcoming'] for item in today),
            'Settled Fantasy forecasts today':sum(item['outcome'] in ('WIN','LOSS','TIE','DNP') for item in today),
            'Saved pregame Fantasy forecasts, all dates':len(saved)}, saved


def fantasy_date_label(value, reference=None):
    stamp = pd.Timestamp(str(value))
    today = pd.Timestamp(slate_day(reference)).date()
    prefix = 'Today · ' if stamp.date() == today else 'Yesterday · ' if (today-stamp.date()).days == 1 else ''
    return prefix + stamp.strftime('%b ') + str(stamp.day) + (f', {stamp.year}' if stamp.year != today.year else '')


def fantasy_quote_review_note(item, card, line_checks, reference=None):
    if not item.get('upcoming'):return 'Saved pregame projection: this game has started.'
    fresh,note=line_freshness(card,reference,line_checks)
    if fresh:return None
    if note.startswith('Saved quote captured '):
        field='Tier Fetched At' if card.get('Tier Source')=='prizepicksapi.com' else 'Odds checked (UTC)'
        stamp=utc_timestamp(card.get(field))
        if pd.notna(stamp) and slate_day(stamp)==slate_day(reference):
            return 'Daily saved board · Captured '+stamp.tz_convert(SLATE_TIMEZONE).strftime('%I:%M %p PT')
    return note


def compact_fantasy_card_html(item, status=None):
    from html import escape
    card = item['card']
    result = item['frozen'].get('result') or {}
    text = lambda value: escape(str(value if value is not None else ''))
    direction = result.get('direction')
    side = model_direction_label(result) if pick_is_selectable(card,result) else pick_display_label(card,result)
    side_class = 'fc-more' if direction == 'MORE' else 'fc-less' if direction == 'LESS' else ''
    if not pick_is_selectable(card,result):side_class = ''
    outcome = item.get('outcome', 'PENDING')
    label = {'WIN':'✓ WIN', 'LOSS':'✕ LOSS', 'TIE':'Tie', 'DNP':'DNP', 'PENDING':'Pending'}.get(outcome,outcome)
    outcome_class = 'fc-more' if outcome == 'WIN' else 'fc-less' if outcome == 'LOSS' else ''
    actual = '—' if item.get('actual') is None else f"{item['actual']:.2f}"
    phase = 'Upcoming' if item.get('upcoming') else 'Saved pregame'
    status = status or {}
    note = ''
    if item.get('upcoming') and status.get('blocked'):
        phase = 'Unavailable'
        note = '<div class="fc-note">' + text(status.get('note','Player status needs review')) + '</div>'
    if not pick_is_selectable(card, result):
        note += '<div class="fc-note">' + text(pick_side_note(card, result)) + '</div>'
    if item.get('review_note'):
        captured=str(item['review_note']).startswith('Daily saved board')
        note_class='fc-capture' if captured else 'fc-note'
        note += '<div class="'+note_class+'">' + text(item['review_note']) + ('' if captured else ' Saved model direction: ' + text(direction) + '.') + '</div>'
    marker = ui_tier_marker(card)
    tier = card.get('Line Type') or 'Unverified'
    return f'''<div class="fc-card">
      <div class="fc-name">{text(ui_name(card.get('Player','')))} {text(marker)}</div>
      <div class="fc-game">{text(card.get('Game',''))}</div>
      <div class="fc-meta">PP · Fantasy · {text(tier)} · Model: {ui_forecast_model(card, result)} <span>{text(phase)}</span></div>
      <div class="fc-line"><b class="{side_class}">{text(side)}</b><span>Line <b>{float(card['Line']):g}</b></span></div>
      <div class="fc-values"><span>Projection <b>{item['projection']:.2f}</b></span><span>Actual <b>{actual}</b></span><span class="{outcome_class}">{text(label)}</span></div>
      {note}</div>'''


def fantasy_breakdown_table(rows):
    from html import escape
    body=''.join('<tr><td>'+escape(str(row['Stat']))+'</td><td>'+format(row['Estimate'],'.2f')+
        '</td><td>'+format(row['Weight'],'g')+'</td><td>'+format(row['FP'],'.2f')+'</td></tr>' for row in rows)
    return '<table class="fc-breakdown"><thead><tr><th>Stat</th><th>Estimate</th><th>Weight</th><th>FP</th></tr></thead><tbody>'+body+'</tbody></table>'


def render_fantasy_plays(wf, st):
    selected=st.session_state.get('selected_fantasy_forecast')
    if selected:
        frozen=wf.store.get('forecast',selected['id'])
        if frozen:
            ui_detail(selected['card'],{identity(selected['card']):frozen},
                selection_key='selected_fantasy_forecast',back_label='‹ Fantasy')
            return
        st.session_state.pop('selected_fantasy_forecast',None)
    st.subheader('Fantasy plays')
    default = 'Upcoming'
    mode = st.segmented_control('Fantasy view', ['Full slate', 'Upcoming', 'Saved forecasts', 'Results'], default=default,
                                key='fantasy_view_buttons_v2', width='stretch') or default
    if mode in ('Upcoming','Full slate'):
        allowed,note=combo_board_ready(wf.store)
        if not allowed:
            st.info(note if note == NO_NBA_GAMES else 'Today’s picks are waiting for the complete board. '+note)
            return
    st.caption('PrizePicks NBA · Original saved pregame projections')
    st.markdown('''<style>
    .fc-card{background:radial-gradient(ellipse at 100% 0%,#8b5cf615,transparent 65%),linear-gradient(145deg,#1b1b28,#11121b);border:1px solid #1d3242;border-radius:15px;padding:13px 14px 11px;margin:5px 0 2px;color:#f4f1ff;box-shadow:0 8px 22px #00000024;transition:border-color .16s ease,box-shadow .16s ease;}
    [class*="st-key-fantasy_tile_"]{background:linear-gradient(145deg,#1b1b28,#11121b);border:1px solid #1d3242;border-radius:15px;padding:10px 12px 0;margin:5px 0 2px;}
    [class*="st-key-fantasy_tile_"] .fc-card{background:transparent;border:0;box-shadow:none;padding:0 0 10px;margin:0;}
    [class*="st-key-fantasy_tile_"] .fc-name{display:none;}
    [class*="st-key-fantasy_tile_"] [data-testid="stButton"] button{background:transparent;border:0;text-align:left;justify-content:flex-start;padding:0;min-height:30px;color:#f4f1ff;font-weight:750;}
    [class*="st-key-fantasy_tile_"] [data-testid="stButton"] button:hover{color:#23e689;}
    .fc-card:hover{border-color:#8d75c2;box-shadow:0 8px 26px #00000038;}
    .fc-capture{font-size:10px;color:#aaa4bb;margin-top:8px;}
    .fc-name{font-size:15px;font-weight:750;line-height:1.25;overflow-wrap:anywhere;color:#f4f1ff;}
    .fc-game{font-size:11px;color:#b5a0e5;margin:5px 0;line-height:1.3;}
    .fc-meta{font-size:10px;color:#a6a0b8;display:flex;justify-content:space-between;gap:5px;}
    .fc-meta span{color:#c9bfdc;}
    .fc-line{display:flex;justify-content:space-between;align-items:center;border-top:1px solid #ffffff12;padding-top:10px;margin-top:9px;font-size:13px;color:#ece6f8;}
    .fc-values{display:flex;justify-content:space-between;gap:7px;margin-top:9px;padding:8px 9px;background:#0c0d1480;border:1px solid #ffffff08;border-radius:9px;font-size:10px;color:#aaa4bb;}
    .fc-values b{font-size:15px;color:#f4f1ff;display:block;margin-top:3px;}
    .fc-more{color:#64e4b0!important;font-weight:700;}.fc-less{color:#ff8caa!important;font-weight:700;}
    .fc-note{color:#ddbd8c;font-size:10px;margin-top:7px;line-height:1.4;}
    .stApp [data-testid="stColumn"]:has(.fc-card) [data-testid="stExpander"] details{background:#0d1822!important;border:1px solid #1d3242!important;border-radius:11px!important;overflow:hidden;}
    .stApp [data-testid="stColumn"]:has(.fc-card) [data-testid="stExpander"] summary{background:#1c1a2a!important;color:#cbd9e2!important;}
    .stApp [data-testid="stColumn"]:has(.fc-card) [data-testid="stExpander"] summary:hover{background:#252136!important;}
    .fc-breakdown{width:100%;border-collapse:collapse;background:#13131d;border:1px solid #302c40;border-radius:8px;font-size:12px;color:#dfd9ed;}
    .fc-breakdown th{padding:8px 7px;background:#102431;color:#bcaad9;font-size:10px;font-weight:600;text-align:right;border-bottom:1px solid #3a314f;}
    .fc-breakdown td{padding:8px 7px;text-align:right;border-bottom:1px solid #ffffff0a;font-variant-numeric:tabular-nums;}
    .fc-breakdown th:first-child,.fc-breakdown td:first-child{text-align:left;}
    .fc-breakdown tr:last-child td{border-bottom:0;}
    .fc-breakdown td:last-child{color:#d9cbf3;font-weight:650;}
    @media(prefers-reduced-motion:reduce){.fc-card{transition:none;}}
    [data-baseweb="popover"] [role="listbox"]{background:#181621!important;border:1px solid #594773;border-radius:10px;color:#f1f6fc!important;}
    [data-baseweb="popover"] [role="option"]{background:#181621!important;color:#f1f6fc!important;font-size:14px;}
    [data-baseweb="popover"] [role="option"]:hover,[data-baseweb="popover"] [role="option"][aria-selected="true"]{background:#342744!important;color:#fff!important;}
    </style>''', unsafe_allow_html=True)
    reader=getattr(wf.store,'forecast_items',None)
    history_view = mode in ('Saved forecasts', 'Results')
    dates = wf.store.forecast_dates() if history_view else []
    selected_slate = st.selectbox('Saved fantasy slate (Pacific)', dates, key='fantasy_saved_slate') if dates else slate_day()
    records = reader(day=selected_slate) if callable(reader) else wf.store.items('forecast')
    grades = wf.store.items_by_keys('grade', [key for key, _ in records])
    board = wf.store.get('board', 'board') or {}
    rows = board.get('v4_rows') or st.session_state.get('v4_rows', [])
    summary, saved = fantasy_saved_summary(rows, records, grades)
    all_today = [item for item in current_fantasy_records(rows, records, grades) if item['date'] == slate_day()]
    upcoming_all = [item for item in all_today if item['upcoming']]
    st.caption(f"Upcoming Fantasy: {len({item['card'].get('Player') for item in upcoming_all})} players · {len(upcoming_all)} saved lines")
    current_cards={market_signature(c):c for c in rows}
    line_checks=dict(wf.store.items('odds_refresh'))
    upcoming=[]
    for item in upcoming_all:
        current_card=current_cards.get(market_signature(item['card']))
        if (current_card and line_freshness(current_card,refresh_checks=line_checks)[0]
                and pick_is_selectable(current_card,item['frozen'].get('result') or {})):
            upcoming.append(dict(item,card=current_card))
    auto = wf.store.get('automation', slate_day()) or {}
    if auto.get('fantasy_partial') or auto.get('feed_partial'):
        st.caption('⚠ Feed incomplete · Saved projections shown; full Fantasy coverage is not confirmed.')
    date = None
    if mode in ('Upcoming','Full slate'):
        upcoming_all=all_today if mode=='Full slate' else upcoming_all
        if mode=='Full slate':
            source=wf.store.get('source','the_odds_api_fallback_latest') or {}
            games={str(g['game']) for g in source.get('game_coverage',[]) if g.get('game') and pd.notna(utc_timestamp(g.get('start'))) and slate_day(g['start'])==slate_day()}
            games.update(str(c.get('Game')) for c in rows if fantasy_weights(c) and pd.notna(utc_timestamp(c.get('Start (UTC)'))) and slate_day(c['Start (UTC)'])==slate_day())
            coverage=[]
            for game in sorted(games):
                items=[item for item in all_today if str(item['card'].get('Game'))==game]
                verified=sum(str(item['card'].get('Game'))==game for item in upcoming)
                imported=sum(str(c.get('Game'))==game and bool(fantasy_weights(c)) for c in rows)
                coverage.append({'Game':game,'Saved projections':len(items),'Verified upcoming lines':verified,
                    'Status':('Lines imported · projections pending' if imported else 'No usable Fantasy quotes imported') if not items else 'Started · saved projections' if not any(i['upcoming'] for i in items) else 'Verified and saved lines' if verified else 'Saved projections · quotes need refresh'})
            with st.expander('Full slate coverage',expanded=False):
                if coverage:st.dataframe(pd.DataFrame(coverage),hide_index=True,width='stretch')
                else:st.caption('No saved slate coverage is available.')

        fantasy_board_view=st.segmented_control('Fantasy board',['Selectable only','All saved lines'],default='All saved lines',key='fantasy_board_scope_v3') or 'All saved lines'
        eligible_signatures={market_signature(item['card']) for item in upcoming}
        visible = upcoming if fantasy_board_view=='Selectable only' else [
            dict(item,card=current_cards.get(market_signature(item['card']),item['card']),
                review_note=fantasy_quote_review_note(item,current_cards.get(market_signature(item['card']),item['card']),line_checks)) for item in upcoming_all]
        if upcoming_all and not upcoming and fantasy_board_view=='All saved lines':
            st.warning('Showing saved pregame projections for review in All saved lines; these are not current slip recommendations. The cards retain their original MORE/LESS projections, not verified live PrizePicks offers.')
            reasons = {}
            for item in upcoming_all:
                candidate = current_cards.get(market_signature(item['card']), item['card'])
                fresh, detail = line_freshness(candidate, refresh_checks=line_checks)
                if not fresh:
                    reason = detail
                elif not pick_is_selectable(candidate, item['frozen'].get('result') or {}):
                    reason = pick_side_note(candidate, item['frozen'].get('result') or {})
                else:
                    reason = 'Line identity or other selection verification needs review'
                reasons[reason] = reasons.get(reason, 0) + 1
            with st.expander('Why are these picks not selectable?'):
                for reason, count in sorted(reasons.items(), key=lambda pair: -pair[1]):
                    st.write(f'{count} lines: {reason}')
        if len(upcoming_all) > len(upcoming):
            st.caption(f'{len(upcoming_all)-len(upcoming)} saved Fantasy estimates are passes, stale, or have unverified offered sides; they are excluded from entry-ready suggestions. Saved projections remain available for review.')
        queued = max(0, summary['Upcoming imported Fantasy lines'] - sum(item['upcoming'] for item in all_today))
        if queued: st.caption(f'{queued} imported Fantasy lines are awaiting verified projections.')
        if not visible and upcoming_all:
            st.info('No current selectable Fantasy lines passed verification. Saved forecasts remain available for review; calculation completion does not confirm live offers.')
        if not visible and not upcoming_all:
            payload=pp_cached_combined() or {}
            source_day=str(payload.get('fetched_at') or '')[:10]
            st.info('No current Fantasy Score lines have been imported for today. '+
                ('The saved provider feed is dated '+source_day+'. ' if source_day else 'No saved provider feed is available. ')+
                'Saved forecasts shows older projections; they are not today’s plays.')
            source_health=wf.store.get('source','pp_health') or {}
            if source_health.get('checked_at'):
                st.caption('Last provider health check: '+str(source_health.get('checked_at'))+' · HTTP '+str(source_health.get('http_status')))

    else:
        dates = sorted({item['date'] for item in saved}, reverse=True)
        if not dates:
            st.info('No saved pregame Fantasy projections were found. Expired feed quotes are not backfilled into new predictions.')
            return
        options = ['All dates'] + dates
        if st.session_state.get('fantasy_day_dropdown') not in options:
            st.session_state.pop('fantasy_day_dropdown',None)
        date = st.selectbox('Game day · Pacific',options,index=1,
            format_func=lambda value:value if value=='All dates' else fantasy_date_label(value),key='fantasy_day_dropdown')
        visible = [item for item in saved if date=='All dates' or item['date'] == date]
    tier_counts={tier:sum(str(item['card'].get('Line Type','')).lower() in values for item in visible)
        for tier,values in {'Standard':('standard','regular'),'Goblin':('goblin',),'Demon':('demon',)}.items()}
    st.caption('Saved Fantasy lines in this view · '+ ' · '.join(f'{tier}: {count}' for tier,count in tier_counts.items()))
    tier_choice=st.segmented_control('Fantasy line type',['All','Standard','Goblin','Demon'],default='Standard',key='fantasy_tier_filter') or 'Standard'
    if tier_choice!='All':
        tiers=('standard','regular') if tier_choice=='Standard' else (tier_choice.lower(),)
        visible=[item for item in visible if str(item['card'].get('Line Type','')).lower() in tiers]
        if not visible:st.info('No '+tier_choice.lower()+' Fantasy lines match this view. Other tiers are not substituted.')
    search = st.text_input('Find Fantasy player', placeholder='Search player…', key='fantasy_find_player',label_visibility='collapsed')
    visible = [item for item in visible if search.strip().lower() in ui_name(item['card'].get('Player','')).lower()]
    st.caption(f'{len(visible)} lines · {sum(item["outcome"] in ("WIN","LOSS","TIE","DNP") for item in visible)} settled · Started games show saved pregame forecasts')
    if mode=='Results':
        counts={outcome:sum(item['outcome']==outcome for item in visible) for outcome in ('WIN','LOSS','TIE','DNP','PENDING')}
        decided=counts['WIN']+counts['LOSS']
        st.markdown('**Fantasy grading record**')
        st.caption(f"{counts['WIN']} green · {counts['LOSS']} red · {counts['TIE']} ties · {counts['DNP']} DNP · {counts['PENDING']} pending")
        st.metric('Fantasy directional hit rate',f"{counts['WIN']/decided:.1%}" if decided else '—')
        st.caption('Fantasy only · PTS + 1.2 REB + 1.5 AST + 3 STL + 3 BLK − TO. Graded against each original pregame line and direction. Ties and DNPs excluded from hit rate; platform settlement can differ.')
        st.dataframe(pd.DataFrame([{'Day':item['date'],'Player':ui_name(item['card']['Player']),
            'Tier':item['card'].get('Line Type'),'Line':item['card']['Line'],
            'Pick':item['frozen']['result'].get('direction'),'Projection':item['projection'],
            'Actual FP':item['actual'],'Result':item['outcome']} for item in visible]),hide_index=True,width='stretch')
    page_size = 12
    pages = max(1, math.ceil(len(visible)/page_size))
    filters = (mode, date, search, tier_choice, st.session_state.get("fantasy_board_scope_v3"))
    if st.session_state.get('_fantasy_filters') != filters or st.session_state.get('fantasy_cards_page',1) > pages:
        st.session_state.pop('fantasy_cards_page',None)
        st.session_state['_fantasy_filters'] = filters
    page = int(st.number_input('Page', min_value=1, max_value=pages, value=1, step=1, key='fantasy_cards_page')) if pages > 1 else 1
    health = (wf.store.get('health', slate_day()) or {}).get('players') or {}
    columns = st.columns(3)
    for i, item in enumerate(visible[(page-1)*page_size:page*page_size]):
        card, result = item['card'], item['frozen'].get('result') or {}
        with columns[i % 3]:
            with st.container(key='fantasy_tile_'+item['id']):
                if st.button(ui_name(card.get('Player','Unknown player'))+' '+ui_tier_marker(card),
                             key='fantasy_research_'+item['id'],use_container_width=True,
                             help='Open player research and history splits'):
                    st.session_state['selected_fantasy_forecast']={'id':item['id'],'card':dict(card)}
                    st.rerun()
                st.markdown(compact_fantasy_card_html(item, health.get(player_health_key(card))),unsafe_allow_html=True)
            with st.expander('Breakdown'):
                weights = fantasy_weights(card)
                breakdown = []
                for component in result.get('components') or []:
                    estimate = ui_number(component.get('Projection'))
                    stat = component.get('Stat')
                    if estimate is not None and stat in weights:
                        breakdown.append({'Stat':stat, 'Estimate':estimate, 'Weight':weights[stat], 'FP':estimate * weights[stat]})
                if breakdown:
                    st.markdown(fantasy_breakdown_table(breakdown),unsafe_allow_html=True)
                    st.caption('Saved component estimates before any learning adjustment. PTS + 1.2 REB + 1.5 AST + 3 STL + 3 BLK − TO.')
                else: st.caption('This older forecast has no saved six-stat breakdown.')




def pp_fantasy_check(rows, payload):
    if not payload or not isinstance(payload.get('items'), list):
        return {'Feed': 'No saved feed', 'Fantasy records returned': 0}, []
    items = payload['items']
    fantasy = [item for item in items if isinstance(item, dict)
               and 'fantasy' in str((item.get('market') or {}).get('stat','')).lower()]
    details = []
    for item in fantasy:
        market = item.get('market') or {}
        start = (item.get('event') or {}).get('starts_at')
        if pp_stat_key(market.get('stat')) != ('FANTASY',):
            reason = 'Unrecognized fantasy stat label'
        elif item.get('is_demo') is not False:
            reason = 'Demo/live status not verified'
        elif str(item.get('league','')).upper() != 'NBA':
            reason = 'Not NBA'
        elif item.get('status') != 'active':
            reason = 'Inactive quote'
        elif str(market.get('period','')).lower() != 'full game':
            reason = 'Not full game'
        elif not today_pregame(start):
            reason = 'Not an upcoming game today (Pacific)'
        else:
            try:
                pp_merge_tiers(rows, [item], payload.get('fetched_at'))
                reason = 'Ready to import'
            except (ValueError, KeyError, TypeError):
                reason = 'No unique player/game/time match or no verified offered side/tier'
        local_start = pd.to_datetime(start, utc=True, errors='coerce')
        local_text = (local_start.tz_convert(SLATE_TIMEZONE).strftime('%b %d, %Y · %I:%M %p PT')
                      if pd.notna(local_start) else 'Unavailable')
        details.append({'Player':(item.get('player') or {}).get('name'),
                        'Source stat':market.get('stat'), 'Line':item.get('line'),
                        'Start (Pacific)': local_text, 'Start (UTC)': start, 'Import check':reason})
    return {'Feed fetched (UTC)':payload.get('fetched_at'),
            'Total feed records':len(items), 'Fantasy records returned':len(fantasy),
            'Upcoming feed records ready to import':sum(d['Import check']=='Ready to import' for d in details),
            'Feed download incomplete':bool(payload.get('partial')),
            **fantasy_saved_summary(rows, [], {})[0]}, details


def prizepicks_projection_page(store, params, purpose='Refresh my saved NBA board'):
    """Quote and check available credits before reserving a bounded page request."""
    from urllib.parse import urlencode
    params=dict(params,league='NBA',stat='Fantasy Score')
    key=setting('PRIZEPICKS_API_KEY','')
    if not key:raise ValueError('PRIZEPICKS_API_KEY is missing.')
    day=slate_day()
    used=int(store.get('request_budget',day+':prizepicks',0) or 0)
    if used>=feed_request_cap():
        raise ValueError('Daily PrizePicks request cap reached; saved pages retained.')
    backoff=store.get('source','pp_page_backoff') or {}
    retry_at=utc_timestamp(backoff.get('retry_at'))
    if pd.notna(retry_at) and pd.Timestamp.now(tz='UTC')<retry_at:
        raise ValueError('PrizePicks source is cooling down after a failed page; saved pages retained.')
    health=store.get('source','pp_health') or {}
    checked=utc_timestamp(health.get('checked_at'))
    if pd.isna(checked) or not 0<=(pd.Timestamp.now(tz='UTC')-checked).total_seconds()<180:
        health=check_prizepicks_source(store)
    try:remaining=int(health['remaining'])
    except (KeyError,TypeError,ValueError):
        raise ValueError('Provider credit balance unavailable; no paid page requested.') from None
    if health.get('http_status')!=200 or health.get('usage_unit')!='credits' or health.get('mode')!='live':
        raise ValueError('Live provider account or credit unit not verified; no paid page requested.')
    if remaining<=0:raise ValueError('Provider credits exhausted; saved lines retained.')
    headers={'Authorization':'Bearer '+key,'X-User-Request':purpose}
    quote=requests.get('https://prizepicksapi.com/api/v1/credit-costs',headers=headers,
        params={'path':'/api/v1/projections?'+urlencode(params)},timeout=25)
    if quote.status_code!=200:raise ValueError('Page credit quote unavailable; no paid page requested.')
    cost=quote.json().get('quoted_credits')
    ceiling=max(1,min(10,math.ceil(int(params.get('limit',100))/100)))
    if type(cost) is not int or not 0<=cost<=ceiling:
        raise ValueError('Page exceeds the compact-page credit ceiling; no page requested.')
    if remaining<cost:raise ValueError('Insufficient provider credits for quoted page; saved lines retained.')
    reserve_prizepicks_request(store)
    try:
        response=requests.get('https://prizepicksapi.com/api/v1/projections',headers=headers,params=params,timeout=25)
    except requests.RequestException:
        store.put('source','pp_page_backoff',{'retry_at':(pd.Timestamp.now(tz='UTC')+pd.Timedelta(minutes=15)).isoformat(),'state':'connection_failed'})
        raise ValueError('Provider connection failed; saved pages retained.') from None
    if response.status_code!=200:
        store.put('source','pp_page_backoff',{'retry_at':(pd.Timestamp.now(tz='UTC')+pd.Timedelta(minutes=15)).isoformat(),'state':'http_'+str(response.status_code)})
        raise ValueError('Provider HTTP '+str(response.status_code)+'; saved pages retained.')
    health.update(checked_at=now(),remaining=response.headers.get('X-Credits-Remaining',str(max(0,remaining-cost))),
        last_page_quoted_credits=cost,last_page_cost=response.headers.get('X-Credits-Cost'))
    store.put('source','pp_health',health)
    return response.json()


def pp_download_pages(store, cache_key, fetch_page, filters, max_pages=2, reference=None, continuation_seconds=1800):
    """Persist each successful page; explicit calls only, with a hard request cap."""
    current = pd.Timestamp.now(tz='UTC') if reference is None else pd.to_datetime(reference, utc=True)
    saved = store.get('source', cache_key) or {}
    stamp = pd.to_datetime(saved.get('updated_at'), utc=True, errors='coerce')
    reusable = (saved.get('version') == 3 and saved.get('filters') == filters
                and saved.get('slate_day') == slate_day(current)
                and pd.notna(stamp) and 0 <= (current-stamp).total_seconds() < continuation_seconds)
    if reusable and (saved.get('pagination_complete') or not saved.get('partial')):
        return saved, 0
    continuing = reusable and saved.get('partial') and saved.get('next_cursor')
    state = dict(saved) if continuing else {
        'version':3, 'filters':dict(filters), 'slate_day':slate_day(current),
        'items':[], 'fetched_at':current.isoformat(), 'updated_at':current.isoformat(),
        'next_cursor':None, 'partial':True, 'seen_cursors':[], 'pages_downloaded':0,
    }
    items = {str(item['id']):item for item in state['items'] if isinstance(item,dict) and item.get('id')}
    cursor = state.get('next_cursor') if continuing else None
    seen = set(state.get('seen_cursors', []))
    requests_made = 0
    for _ in range(min(10, max(0, int(max_pages)))):
        params = dict(filters)
        if cursor:
            params['cursor'] = cursor
        body = fetch_page(params)
        requests_made += 1
        meta = body.get('meta') or {}
        if meta.get('mode') != 'live' or not isinstance(body.get('data'), list):
            raise ValueError('Expected live projection data. Previous saved pages preserved.')
        next_cursor = meta.get('next_cursor')
        if next_cursor is not None and not isinstance(next_cursor,str):
            raise ValueError('Invalid continuation cursor. Previous saved pages preserved.')
        if next_cursor and (next_cursor == cursor or next_cursor in seen):
            raise ValueError('Repeated pagination cursor. Previous saved pages preserved.')
        for item in body['data']:
            if not isinstance(item,dict) or not item.get('id'):
                raise ValueError('Projection record missing ID. Previous saved pages preserved.')
            item=normalize_pp_projection(item,live_response=True)
            item['_sports_lab_fetched_at']=current.isoformat()
            items[str(item['id'])] = item
        if cursor:
            seen.add(cursor)
        state.update({'items':list(items.values()), 'next_cursor':next_cursor,
                      'pagination_complete':not bool(next_cursor),
                      'source_status':meta.get('source_status','unknown'),
                      'source_incomplete':state.get('source_incomplete',False) or meta.get('source_status')!='fresh',
                      'partial':bool(next_cursor) or state.get('source_incomplete',False) or meta.get('source_status')!='fresh', 'seen_cursors':sorted(seen),
                      'updated_at':current.isoformat(),
                      'pages_downloaded':state.get('pages_downloaded',0)+1})
        store.put('source',cache_key,state)
        progress=store.get('board_download',slate_day(current)) or {}
        progress.update(pages=state['pages_downloaded'],feed_rows=len(state['items']),
            pagination_complete=state['pagination_complete'],updated_at=now())
        store.put('board_download',slate_day(current),progress)
        cursor = next_cursor
        if not cursor:
            break
    return state, requests_made


def normalize_pp_projection(item, live_response=False):
    """Normalize compact transport; preserve explicit and unknown side states."""
    if not isinstance(item,dict):return item
    row=dict(item)
    if not (isinstance(row.get('player'),dict) and isinstance(row.get('market'),dict)):
        name=row.get('player_name') or (row.get('player') if isinstance(row.get('player'),str) else None)
        stat=row.get('stat') or row.get('market_stat')
        if not name or not stat:return row
        row.update(player={'name':name,'id':row.get('player_id'),'team':row.get('team')},
            market={'stat':stat,'period':row.get('period')},
            event={'id':row.get('event_id'),'opponent':row.get('opponent'),
                'starts_at':row.get('event_starts_at') or row.get('starts_at')})
    from pp_side_fields import projection_sides
    row['selections']=projection_sides(row)[0]
    if live_response and row.get('is_demo') is not True:
        # Compact rows omit this redundant flag. The authenticated response's
        # meta.mode was checked before storing; explicit demo=True never passes.
        row['is_demo']=False
    period=str((row.get('market') or {}).get('period','')).lower().replace('_',' ')
    if period=='full game':row['market']=dict(row['market'],period='Full game')
    return row


def recover_fantasy_source(wf):
    """One bounded repair, only inside the initial daily capture."""
    from daily_capture import require_capture
    require_capture(wf.store,slate_day())
    from urllib.parse import urlencode
    health=check_prizepicks_source(wf.store)
    key=setting('PRIZEPICKS_API_KEY','')
    report={'checked_at':now(),'requests':0,'imported':0,'state':'blocked','notes':[]}
    if health.get('http_status')!=200 or health.get('mode')!='live':
        report['notes'].append('Provider health or live authentication unavailable.');return report
    try:remaining=int(health.get('remaining'))
    except (ValueError,TypeError):
        report['notes'].append('Credit balance unavailable; recovery did not spend credits.');return report
    if health.get('usage_unit')!='credits':
        report['notes'].append('Unexpected billing unit; recovery did not spend credits.');return report
    filters={'league':'NBA','status':'active','stat':'Fantasy Score','view':'compact','limit':100}
    quoted=requests.get('https://prizepicksapi.com/api/v1/credit-costs',
        headers={'Authorization':'Bearer '+key},params={'path':'/api/v1/projections?'+urlencode(filters)},timeout=25)
    if quoted.status_code!=200 or quoted.json().get('quoted_credits')!=1:
        report['notes'].append('Expected one-credit quote not confirmed; no projections downloaded.');return report
    cursor=None;seen=set();items=[];fetched=now();last_headers={}
    # This repair budget is separate from the old attempt counter, which had
    # counted unaffordable failed full-page calls. Never reset either counter.
    budget_key=slate_day()+':pp_compact_recovery'
    wf.store.query('INSERT INTO sports_records VALUES (?,?,?,?) ON CONFLICT(namespace,key) DO NOTHING',
        ('request_budget',budget_key,'0',now()))
    for _ in range(min(2,remaining)):
        reserved=wf.store.query('UPDATE sports_records SET payload=CAST(CAST(payload AS INTEGER)+1 AS TEXT),updated=? '
            'WHERE namespace=? AND key=? AND CAST(payload AS INTEGER)<2 RETURNING payload',
            (now(),'request_budget',budget_key),fetch=True)
        if not reserved:break
        params=dict(filters)
        if cursor:params['cursor']=cursor
        response=requests.get('https://prizepicksapi.com/api/v1/projections',
            headers={'Authorization':'Bearer '+key},params=params,timeout=25)
        report['requests']+=1;last_headers={'remaining':response.headers.get('X-Credits-Remaining'),
            'cost':response.headers.get('X-Credits-Cost'),'http_status':response.status_code}
        if response.status_code!=200:
            report['notes'].append('Compact Fantasy source HTTP '+str(response.status_code));break
        payload=response.json();meta=payload.get('meta') or {}
        if meta.get('mode')!='live' or not isinstance(payload.get('data'),list):
            report['notes'].append('Live response format not confirmed.');break
        items.extend(normalize_pp_projection(item,live_response=True) for item in payload['data'])
        cursor=meta.get('next_cursor')
        wf.store.put('source','pp_fantasy_compact_v1',{'items':items,'fetched_at':fetched,
            'updated_at':now(),'slate_day':slate_day(),'partial':bool(cursor),'next_cursor':cursor,'filters':filters})
        if not cursor or cursor in seen:break
        seen.add(cursor)
    report.update(last_headers,records=len(items),partial=bool(cursor),
        fields=sorted(items[0]) if items and isinstance(items[0],dict) else [])
    board=wf.store.get('board','board') or {}
    if items:
        try:
            merged,count=pp_merge_tiers(board.get('v4_rows',[]),items,fetched,fantasy_only=True)
            board['v4_rows']=merged;wf.store.put('board','board',board)
            report.update(imported=count,state='imported')
            # Source data is saved before calculation, so an interruption loses
            # no quotes. Only true upcoming rows can produce frozen forecasts.
            report['preparation']=prepare_saved_board(wf,{'v4_rows':[c for c in merged if fantasy_weights(c)]},budget_seconds=180,max_picks=200)
            report['combos']=update_combos(wf.store,generate=True)
        except (ValueError,TypeError,KeyError) as error:
            report['notes'].append('Saved compact source could not yet be matched/calculated: '+type(error).__name__)
    wf.store.put('source','pp_fantasy_recovery_report',report)
    return report


def rebuild_compact_fantasy(wf):
    source=wf.store.get('source','pp_fantasy_compact_v1') or {}
    proof=wf.store.get('source','pp_fantasy_recovery_report') or {}
    report={'checked_at':now(),'provider_requests':0,'imported':0,'records':len(source.get('items') or [])}
    if proof.get('http_status')!=200 or not source.get('items'):
        report['state']='No successful authenticated compact response is saved.';return report
    items=[normalize_pp_projection(item,live_response=True) for item in source['items']]
    # The original compact response passed meta.mode=live in recovery before it
    # was saved; this rebuild spends no provider credits and changes no lines.
    source['items']=items;source['mode']='live';wf.store.put('source','pp_fantasy_compact_v1',source)
    report['sample']=[{k:item.get(k) for k in ('player','market','event','line','is_demo','sides','tier','selections')} for item in items[:1]]
    board=wf.store.get('board','board') or {}
    try:
        merged,count=pp_merge_tiers(board.get('v4_rows') or [],items,source['fetched_at'],fantasy_only=True)
        board['v4_rows']=merged;wf.store.put('board','board',board)
        report.update(imported=count,state='imported')
        report['preparation']=prepare_saved_board(wf,{'v4_rows':[c for c in merged if fantasy_weights(c)]},budget_seconds=180,max_picks=200)
        report['combos']=update_combos(wf.store,generate=True)
    except (ValueError,TypeError,KeyError) as error:report['state']='Match or calculation incomplete: '+type(error).__name__
    wf.store.put('source','pp_fantasy_rebuild_report',report)
    return report


def check_prizepicks_source(store):
    report={'checked_at':now(),'endpoint':'coverage','http_status':None}
    key=setting('PRIZEPICKS_API_KEY','')
    if not key:
        report['state']='missing_key'
    else:
        try:
            response=requests.get('https://prizepicksapi.com/api/v1/coverage',
                headers={'Authorization':'Bearer '+key},timeout=25)
            report['http_status']=response.status_code
            report['remaining']=response.headers.get('X-Credits-Remaining')
            report['usage_unit']=response.headers.get('X-Usage-Unit')
            if response.status_code==200:
                payload=response.json();meta=payload.get('meta') or {}
                report.update(state='received',mode=meta.get('mode'),source_status=meta.get('source_status'))
                report['nba']=[{field:row.get(field) for field in
                    ('league','projection_count','first_observed_at','last_observed_at','markets','status')}
                    for row in payload.get('data',[]) if isinstance(row,dict) and str(row.get('league','')).upper()=='NBA']
            else:
                codes={401:'invalid_or_revoked_key',403:'account_restricted',429:'rate_or_allowance_limit',503:'provider_unavailable'}
                report['state']=codes.get(response.status_code,'http_error')
        except (requests.RequestException,ValueError,TypeError,KeyError):report['state']='connection_or_response_error'
    store.put('source','pp_health',report)
    return report


def pp_cached_items(payloads):
    """Combine independent snapshots without promoting older quotes or timestamps."""
    selected={};ranks={}
    floor=pd.Timestamp('1970-01-01',tz='UTC')
    for payload in payloads:
        for raw in payload.get('items') or []:
            if not isinstance(raw,dict) or not raw.get('id'):continue
            item=dict(raw)
            fetched=item.get('_sports_lab_fetched_at') or payload.get('fetched_at') or payload.get('updated_at')
            item['_sports_lab_fetched_at']=fetched
            fetched_stamp=utc_timestamp(fetched);observed=utc_timestamp(item.get('observed_at'))
            rank=(observed if pd.notna(observed) else fetched_stamp if pd.notna(fetched_stamp) else floor,
                fetched_stamp if pd.notna(fetched_stamp) else floor)
            key=str(item['id'])
            if key not in ranks or rank>ranks[key]:selected[key]=item;ranks[key]=rank
    return list(selected.values())


def pp_cached_combined():
    full = workflow_store.get('source','pp_tiers_v1') or {}
    fantasy = workflow_store.get('source','pp_fantasy_v3') or {}
    compact=workflow_store.get('source','pp_fantasy_compact_v1') or {}
    daily=workflow_store.get('source','pp_fantasy_daily_v1') or {}
    items=pp_cached_items((full,fantasy,compact,daily))
    if not full and not fantasy and not compact and not daily:
        return None
    return {'items':items, 'fetched_at':daily.get('fetched_at') or daily.get('updated_at') or compact.get('updated_at') or fantasy.get('updated_at') or full.get('fetched_at'),
            'partial':bool(full.get('partial') or fantasy.get('partial'))}



# Scheduled maintenance uses this same app.py.
# It exits before the UI and never executes the paid scan.

import sys


def player_health_key(card):
    # Names only group queries; Workflow.player still verifies the ESPN ID
    # against both current matchup rosters before any status is accepted.
    return str(card.get('Game')) + '|' + str(card.get('Player'))


def feed_request_cap():
    try:
        value = int(setting('PRIZEPICKS_DAILY_REQUEST_CAP', '10'))
        if not 1 <= value <= 100:
            raise ValueError('Invalid cap')
        return value
    except (ValueError, TypeError):
        return 10


def reserve_prizepicks_request(store):
    from daily_capture import require_capture
    require_capture(store,slate_day())
    """One atomic counter shared by manual refreshes and scheduled workers."""
    if not store.remote:
        raise ValueError('Permanent storage is required before requesting provider pages.')
    day, cap = slate_day(), feed_request_cap()
    previous = store.get('automation', day) or {}
    # Initialize from the old ledger during upgrades; never reset today's use.
    initial = int(previous.get('feed_requests', 0))
    budget = store.query('SELECT payload FROM sports_records WHERE namespace=? AND key=?',
                         ('request_budget', day + ':prizepicks'), fetch=True)
    if budget:
        initial = int(budget[0][0])
    if initial >= cap:
        raise ValueError('Daily PrizePicks request cap reached; saved pages retained.')
    rows = store.query('INSERT INTO sports_records VALUES (?,?,?,?) '
        'ON CONFLICT(namespace,key) DO UPDATE SET '
        'payload=CAST(CAST(sports_records.payload AS INTEGER)+1 AS TEXT), updated=excluded.updated '
        'WHERE CAST(sports_records.payload AS INTEGER)<? RETURNING payload',
        ('request_budget', day + ':prizepicks', str(initial + 1), now(), cap), fetch=True)
    if not rows:
        raise ValueError('Daily PrizePicks request cap reached; saved pages retained.')
    return int(rows[0][0])


def refresh_input_checks(wf):
    """Exercise the same parsers used by the engine; never substitute zeros."""
    report = {'checked_at': now(), 'sources': {}}
    for name, args, expected in [('load_team_advanced', (wf.e['current_season'](),), 30),
                                  ('load_position_defense', (), 150)]:
        try:
            value = wf.e[name](*args)
            count = len(value['data'])
            if count != expected:
                raise ValueError('Unexpected source row count')
            report['sources'][name] = {'available': True, 'rows': count,
                'fetched_at': value.get('fetched_at'), 'checked_at': now()}
        except Exception as error:
            report['sources'][name] = {'available': False,
                'reason': type(error).__name__ + ': source validation failed', 'checked_at': now()}
    # News is displayed as attributed research context, not converted into
    # unverified numerical minute/usage adjustments.
    try:
        data = wf.e['saved_fetch'](wf.e['ESPN_BASE'] + 'news', {}, ttl_seconds=900)
        if not isinstance(data.get('articles'), list):
            raise ValueError('Invalid news feed')
        articles = []
        for item in data['articles']:
            published = pd.to_datetime(item.get('published'), utc=True, errors='coerce')
            if pd.isna(published) or not 0 <= (pd.Timestamp.now(tz='UTC') - published).total_seconds() <= 172800:
                continue
            articles.append({'headline': str(item.get('headline') or ''),
                'published': published.isoformat(), 'categories': item.get('categories') or [],
                'url': ((item.get('links') or {}).get('web') or {}).get('href')})
        report['sources']['news'] = {'available': True, 'articles': articles, 'checked_at': now()}
    except Exception as error:
        report['sources']['news'] = {'available': False,
            'reason': type(error).__name__ + ': news feed unavailable', 'checked_at': now()}
    report['limitations'] = ['Confirmed starting lineups are not connected.',
        'News is research context; injury-driven role changes and minutes restrictions are not modeled.']
    wf.store.put('input_health', 'latest', report)
    return report


def refresh_board_health(wf, board):
    """Check saved players without changing original forecasts or odds."""
    previous = wf.store.get('health', slate_day()) or {}
    players = {}
    for card in preparation_rows(board.get('v4_rows') or []):
        key = player_health_key(card)
        if key in players:
            continue
        try:
            team, player, roster_time = wf.player(card)
            availability = wf.availability(str(player['id']), str(team['id']))
            entries = availability.get('entries') or []
            statuses = sorted({str(x.get('status') or 'Unknown').strip() for x in entries})
            blocked = any(x.lower() in ('out', 'suspended') for x in statuses)
            old = (previous.get('players') or {}).get(key) or {}
            if not availability.get('available'):
                statuses = old.get('statuses') or []
            players[key] = {'player_id': str(player['id']), 'team_id': str(team['id']),
                'roster_checked_at': roster_time, 'checked_at': now(),
                'injuries_available': bool(availability.get('available')),
                'statuses': statuses, 'blocked': blocked if availability.get('available') else old.get('blocked', False),
                'note': ('Injury report unavailable; previous status: ' + ', '.join(statuses)) if not availability.get('available') else
                    (', '.join(statuses) if statuses else 'No matching injury entry; playing and starting are not confirmed.')}
        except Exception as error:
            players[key] = {'checked_at': now(), 'injuries_available': False,
                'blocked': True, 'note': calculation_failure_details(error)['reason']}
    players={**(previous.get('players') or {}),**players}
    report = {'checked_at': now(), 'players': players,
              'roster_matched': sum('player_id' in v for v in players.values()),
              'injury_checked': sum(v.get('injuries_available', False) for v in players.values()),
              'blocked': sum(v.get('blocked', False) for v in players.values()),
              'limitations': ['Confirmed starting lineups are not connected.',
                  'Injury-driven role changes and minutes restrictions are not modeled.']}
    wf.store.put('health', slate_day(), report)
    return report


def board_coverage(wf, board, reference=None):
    """Count missed deadlines separately so a shrinking slate cannot look complete."""
    current=combo_clock(reference)
    index = forecast_index(saved_forecast_records(wf.store,current,coverage=True))
    statuses = dict(wf.store.items('calculation_status'))
    cards = {}
    for card in board.get('v4_rows') or []:
        if str(card.get('Platform','')).lower()=='draftkings':continue
        start = pd.to_datetime(card.get('Start (UTC)'), utc=True, errors='coerce')
        if card.get('Decoded') and market_columns(card) and pd.notna(start) and slate_day(start) == slate_day(current):
            cards.setdefault(market_signature(card), card)
    report = {'checked_at': now(), 'board_scan_at':board.get('v4_scan_at'), 'imported': len(cards), 'ready': 0,
              'upcoming_pending': 0, 'upcoming_unavailable': 0, 'missed_start': 0}
    for card in cards.values():
        frozen = saved_prediction(index, card)
        created = pd.to_datetime((frozen or {}).get('created_at'), utc=True, errors='coerce')
        start = pd.to_datetime(card['Start (UTC)'], utc=True)
        if frozen and pd.notna(created) and created < start:
            report['ready'] += 1
        elif (statuses.get(identity(card)) or {}).get('Status') == 'Unavailable':
            # An already-skipped market stays skipped after tipoff; it must
            # not turn into a missed deadline that hides all remaining games.
            report['upcoming_unavailable'] += 1
        elif not today_pregame(card['Start (UTC)'],current):
            report['missed_start'] += 1
        else:
            report['upcoming_pending'] += 1
    if report['upcoming_pending'] and not getattr(wf.store,'ui_read_projection',False):
        full_index=forecast_index(saved_forecast_records(wf.store))
        differences=[]
        for card in cards.values():
            if saved_prediction(index,card):
                continue
            frozen=saved_prediction(full_index,card)
            if frozen:
                differences.append({'player':card.get('Player'),'platform':card.get('Platform'),
                    'line':card.get('Line'),'board_start':card.get('Start (UTC)'),
                    'frozen_start':(frozen.get('card') or {}).get('Start (UTC)'),
                    'created_at':frozen.get('created_at'),'event_id':frozen.get('event_id'),
                    'same_market':market_signature(card)==market_signature(frozen.get('card') or {})})
        print('SPORTS_LAB_COVERAGE_DIAGNOSTIC',encode({'scoped_missing':report['upcoming_pending'],
            'found_in_history':len(differences),'samples':differences[:8]}),flush=True)
    wf.store.put('coverage', slate_day(current), report)
    return report


def scheduled_scoreboard_starts(fetch, base_url, current, store=None):
    """Read free ESPN scoreboard for the Pacific slate date and next day."""
    current=utc_timestamp(current)
    today=slate_day(current)
    begin=pd.Timestamp(today,tz=SLATE_TIMEZONE)
    dates=(begin.strftime('%Y%m%d'),(begin+pd.DateOffset(days=1)).strftime('%Y%m%d'))
    events=[]
    for day in dates:
        schedule=fetch(base_url+'scoreboard',{'dates':day,'limit':1000},ttl_seconds=300)
        day_events=schedule.get('events')
        if not isinstance(day_events,list):
            raise ValueError('ESPN scoreboard events must be a list')
        events.extend(day_events)
    if store is not None:
        event_times = [utc_timestamp(g.get('date')) for g in events if isinstance(g, dict)]
        if len(event_times) != len(events) or any(pd.isna(t) for t in event_times):
            raise ValueError('ESPN scoreboard contains invalid event dates')
        today_games = {t.isoformat() for t in event_times if slate_day(t) == today}
        store.put('nba_schedule_status', today, {'day': today, 'verified': True,
            'games_total': len(today_games), 'checked_at': current.isoformat()})
    starts=sorted(utc_timestamp(g.get('date')) for g in events
        if isinstance(g,dict) and today_pregame(g.get('date'),current))
    print('SCHEDULE_SCOREBOARD','events',len(events),'upcoming_today',len(starts),'dates',','.join(dates),flush=True)
    return starts


def scheduled_board_refresh_due(current, starts, ledger):
    """Spend the single daily capture near the dominant Pacific-time slate."""
    if ledger.get('refreshes') or not starts:
        return False
    current = utc_timestamp(current)
    if pd.isna(current):
        return False
    upcoming = [utc_timestamp(start) for start in starts
                if pd.notna(utc_timestamp(start)) and utc_timestamp(start) > current]
    if not upcoming:
        return False
    early_starts = [start for start in upcoming if start.tz_convert(SLATE_TIMEZONE).hour < 14]
    main_starts = [start for start in upcoming if start.tz_convert(SLATE_TIMEZONE).hour >= 14]
    if main_starts and (len(main_starts) >= len(early_starts) or len(main_starts) >= 3):
        target = min(main_starts)
        lead_minutes = 75
    else:
        # An early-heavy/all-early slate uses the same 75-minute lead,
        # even before 10 AM. Later starts go through the main-slate branch.
        target = min(upcoming)
        lead_minutes = 75
    return current >= target - pd.Timedelta(minutes=lead_minutes)


def import_daily_prizepicks_board(wf, board, ledger, day):
    """Download once per slate, persist pages and reuse the same saved feed."""
    errors=[]
    ledger['feed_cap']=feed_request_cap()
    ledger['feed_requests']=max(ledger.get('feed_requests',0),int(wf.store.get('request_budget',day+':prizepicks',0) or 0))
    key = setting('PRIZEPICKS_API_KEY', '')
    if key:
        def fetch_page(params):
            body=prizepicks_projection_page(wf.store,params)
            ledger['feed_requests']=int(wf.store.get('request_budget',day+':prizepicks',0) or 0)
            wf.store.put('automation',day,ledger)
            return body
        base_filters = {'league': 'NBA', 'status': 'active', 'stat':'Fantasy Score', 'view':'compact', 'limit': 100}
        # Native feed supplies Fantasy Score only, across all offered tiers.
        feeds = [('pp_fantasy_daily_v1', base_filters, 'feed_partial', 10)]
        downloaded = {}
        observed_at = None
        for cache_key, filters, flag, allowance in feeds:
            saved_feed = wf.store.get('source', cache_key) or {}
            same_day = saved_feed.get('slate_day') == day and saved_feed.get('filters') == filters
            needs_download = not same_day or bool(saved_feed.get('next_cursor')) or not saved_feed.get('pagination_complete',not saved_feed.get('partial',True))
            remaining = ledger['feed_cap'] - ledger.get('feed_requests', 0)
            if needs_download and remaining > 0:
                try:
                    saved_feed, calls = pp_download_pages(wf.store, cache_key, fetch_page,
                        filters, max_pages=min(allowance, remaining), continuation_seconds=86400)
                except Exception as error:
                    reason=str(error) if isinstance(error,ValueError) else ('Fantasy Score' if flag=='fantasy_partial' else 'tier')+' feed unavailable; saved pages retained'
                    errors.append(type(error).__name__+': '+reason)
                    saved_feed = wf.store.get('source', cache_key) or saved_feed
            board_download_progress(wf.store,pages=saved_feed.get('pages_downloaded',0),feed_rows=len(saved_feed.get('items') or []),pagination_complete=bool(saved_feed.get('pagination_complete')))
            ledger[flag] = not (saved_feed.get('slate_day') == day and saved_feed.get('filters')==filters and not saved_feed.get('partial', True))
            # Even when the budget is exhausted, reprocess saved pages so a
            # prior interruption cannot leave already-downloaded lines hidden.
            if saved_feed.get('slate_day') == day and saved_feed.get('items'):
                for item in saved_feed['items']:
                    if isinstance(item, dict) and item.get('id'):
                        downloaded[str(item['id'])] = dict(item,_sports_lab_fetched_at=item.get('_sports_lab_fetched_at') or saved_feed.get('fetched_at') or saved_feed.get('updated_at'))
                observed_at = saved_feed.get('fetched_at') or observed_at
        ledger['fantasy_partial']=ledger.get('feed_partial',True)
        compact=wf.store.get('source','pp_fantasy_compact_v1') or {}
        payloads=[{'items':list(downloaded.values())}]
        if compact.get('slate_day')==day:payloads.append(compact)
        downloaded={str(item['id']):item for item in pp_cached_items(payloads)
            if pp_stat_key((item.get('market') or {}).get('stat'))==('FANTASY',)}
        if downloaded:
            try:
                merged, count = pp_merge_tiers(board.get('v4_rows', []), list(downloaded.values()), observed_at, fantasy_only=True)
                board['v4_rows'] = merged
                ledger['native_import']={'downloaded_records':len(downloaded),'imported_rows':count,
                    'pagination_complete':bool(saved_feed.get('pagination_complete')),
                    'source_status':saved_feed.get('source_status','unknown')}
            except (ValueError, TypeError, KeyError):
                errors.append('Saved PrizePicks pages could not be matched to upcoming games; existing board retained.')
        wf.store.put('board', 'board', board)
    wf.store.put('automation',day,ledger)
    return board,errors


def automatic_board_run(wf, refresh=True, budget_seconds=1200):
    if not wf.store.remote:
        raise RuntimeError('Permanent database required for automatic preparation')
    board_run_stage(wf.store,'importing')
    day = slate_day()
    ledger = wf.store.get('automation', day) or {'odds_requests': 0, 'feed_requests': 0}
    ledger['feed_cap'] = feed_request_cap()
    budget = wf.store.get('request_budget', day + ':prizepicks')
    if budget is not None:
        ledger['feed_requests'] = max(ledger.get('feed_requests', 0), int(budget))
    board = wf.store.get('board', 'board') or {}
    errors = []
    # One full import per Pacific day; later passes refresh selected games only.
    if (refresh or ledger.get('bootstrap_pending')) and ledger.get('refreshes', 0) < 1:
        ledger['bootstrap_pending']=True
        wf.store.put('automation',day,ledger)
        try:
            games=upcoming_nba()
        except ValueError as error:
            games=None;errors.append(str(error))
        if games is not None:
            ledger.update(refreshes=1,bootstrap_pending=False)
            wf.store.put('automation',day,ledger)
        if games:
            catalog = market_catalog()
            decoded, summaries, successful = [], [], set()
            board_download_progress(wf.store,provider='OddsPAPI',state='downloading',games_total=len(games))
            for game_number,game in enumerate(games,1):
                board_download_progress(wf.store,current_game=str(game.get('participant1Name',''))+' vs '+str(game.get('participant2Name','')))
                try:
                    rows, summary = decode_game(game, game_odds(str(game['fixtureId'])), catalog)
                    if rows:
                        decoded.extend(rows); summaries.extend(summary)
                        successful.add(str(game['fixtureId']))
                except Exception as error:
                    # api_get produces credential-free messages. Never display arbitrary exceptions.
                    import re
                    message = str(error)
                    safe = message if re.fullmatch(r'OddsPAPI /[a-z]+: HTTP [0-9]{3}\.', message) or message in (
                        'Unable to connect to OddsPAPI.', 'OddsPAPI returned invalid JSON.',
                        'Daily odds_requests budget exhausted; saved board preserved',
                        'Daily OddsPAPI request guard reached; saved lines retained.',
                        'Monthly OddsPAPI allowance exhausted; use saved or manually entered lines.',
                        'Account usage unavailable; paid downloads paused.',
                        'Account quota response unrecognized; paid downloads paused.') else type(error).__name__ + ': fixture import unavailable'
                    errors.append('Fixture ' + str(game['fixtureId']) + ': ' + safe)
                board_download_progress(wf.store,games_done=len(successful),games_checked=game_number,games_with_lines=len(successful),lines=len(decoded))
            board_download_progress(wf.store,state='received' if len(successful)==len(games) else 'partial',current_game=None)
            ledger['games_imported'] = len(successful)
            ledger['games_found'] = len(games)
            board['v4_rows'] = merge_scan_rows(board.get('v4_rows', []), decoded, successful)
            board.update(v4_summary=summaries, v4_errors=errors, v4_scan_at=now())
            wf.store.put('board', 'board', board)
    if ledger.get('games_found') and not (wf.store.get('board_download',day) or {}).get('games_total'):
        board_download_progress(wf.store,provider='OddsPAPI',state='saved snapshot',games_total=ledger['games_found'],
            games_done=ledger.get('games_imported',0),games_with_lines=ledger.get('games_imported',0),lines=len(board.get('v4_rows') or []))
    known=wf.store.items('odds_fixture')
    has_upcoming_board=any(today_pregame(c.get('Start (UTC)')) for c in board.get('v4_rows') or [])
    has_shared_metadata=any(today_pregame(game.get('startTime')) for _,game in known)
    if not has_shared_metadata and (refresh or has_upcoming_board):
        try:
            upcoming_nba()
            known=wf.store.items('odds_fixture')
        except ValueError as error:errors.append(str(error))
    present={str(c.get('Fixture ID')) for c in board.get('v4_rows') or [] if today_pregame(c.get('Start (UTC)'))}
    missing=[game for fixture,game in known if fixture not in present and today_pregame(game.get('startTime'))]
    for game in missing[:3]:
        try:
            rows,_summary=decode_game(game,game_odds(str(game['fixtureId'])),market_catalog())
            if rows:
                board['v4_rows']=merge_scan_rows(board.get('v4_rows',[]),rows,{str(game['fixtureId'])})
                wf.store.put('board','board',board)
        except ValueError as error:errors.append(str(error))
    if setting('PRIZEPICKS_API_KEY',''):
        board,feed_errors=import_daily_prizepicks_board(wf,board,ledger,day)
        errors.extend(feed_errors)
    import_complete=(not ledger.get('feed_partial',True) if setting('PRIZEPICKS_API_KEY','') else
        bool(ledger.get('games_found')) and ledger.get('games_imported')==ledger.get('games_found') and not errors)
    board_run_stage(wf.store,'preparing',import_complete)
    # Both checks operate on saved lines and free ESPN inputs, never new odds.
    last_check = wf.store.get('input_health', 'latest') or {}
    checked_at = pd.to_datetime(last_check.get('checked_at'), utc=True, errors='coerce')
    if pd.isna(checked_at) or (pd.Timestamp.now(tz='UTC') - checked_at).total_seconds() >= 3600:
        refresh_input_checks(wf)
    health=refresh_board_health(wf, board)
    ledger['targeted_checks']=[]  # Paid lines stay frozen for the Pacific day.
    ledger['odds_requests']=wf.store.get('request_budget',day+':oddspapi',ledger.get('odds_requests',0))
    report = prepare_saved_board(wf, board, budget_seconds=budget_seconds, max_picks=None)
    board_run_stage(wf.store,'finished')
    ledger['combos'] = update_combos(wf.store, generate=True)
    ledger['coverage'] = board_coverage(wf, board)
    ledger.update(last_run=now(), errors=errors, preparation=report)
    wf.store.put('automation', day, ledger)
    return ledger


def primary_odds_quota_exhausted(store):
    from odds_fallback import primary_exhausted
    account=odds_account_snapshot(store)
    budget=odds_monthly_budget(store,account)
    # Daily pacing is a spending guard, not permission to consume backup credits.
    return primary_exhausted(account,budget)


def newer_quote_rows(previous, incoming, family):
    """An older saved provider snapshot cannot replace newer exact-family quotes."""
    def observed(card):
        field='Tier Fetched At' if card.get('Tier Source')=='prizepicksapi.com' else 'Odds checked (UTC)'
        stamp=utc_timestamp(card.get(field))
        native=utc_timestamp(card.get('Tier Observed At'))
        return min(stamp,native) if pd.notna(stamp) and pd.notna(native) and card.get('Tier Source')=='prizepicksapi.com' else stamp
    latest={}
    for card in previous:
        stamp=observed(card);key=family(card)
        if pd.notna(stamp) and (key not in latest or stamp>latest[key]):latest[key]=stamp
    return [card for card in incoming if family(card) not in latest or
            (pd.notna(observed(card)) and observed(card)>=latest[family(card)])]


def run_quota_fallback(wf, budget_seconds=1200):
    from odds_fallback import download, BOARD_MARKETS, FANTASY_MARKETS, COVERAGE_VERSION, prune_unavailable_lines
    regular_markets=tuple(
        m for m in BOARD_MARKETS
        if m not in FANTASY_MARKETS and not m.endswith('_alternate')
    )
    board_run_stage(wf.store,'importing')
    day=slate_day();board=wf.store.get('board','board') or {}
    saved_status=wf.store.get('source','the_odds_api_fallback_latest') or {}
    checked=utc_timestamp(saved_status.get('checked_at'))
    if saved_status.get('complete') and saved_status.get('coverage_version')==COVERAGE_VERSION and saved_status.get('requested_markets')==list(regular_markets) and pd.notna(checked) and slate_day(checked)==day and board.get('v4_rows'):
        rows=[];status=dict(saved_status,http_requests=0,games_requested=0,reused_snapshot=True)
    else:
        rows,status=download(wf.store,setting('THE_ODDS_API_KEY',''),markets=regular_markets)
    refreshed=[]
    quote_report={'http_requests':0,'events_updated':[],'errors':[],'state':'daily_cache_only'}
    status=dict(status,targeted_refresh=quote_report)
    if quote_report['events_updated']:
        changed=set(quote_report['events_updated'])
        rows=[c for c in rows if str(c.get('Provider Event ID')) not in changed]+refreshed
        board['v4_rows']=[c for c in board.get('v4_rows',[]) if not (
            c.get('Line Source')=='The Odds API' and str(c.get('Provider Event ID')) in changed)]
    game_coverage=status.get('game_coverage') or []
    board_download_progress(wf.store,provider='The Odds API',state='saved snapshot' if status.get('reused_snapshot') else status.get('state'),
        games_total=status.get('games_available'),games_done=len(game_coverage),
        games_with_lines=sum(any(g.get('market_counts',{}).values()) for g in game_coverage),lines=status.get('lines',len(rows)),
        missing_markets=[g.get('game','Unknown game')+': '+', '.join(m for m,state in (g.get('market_status') or {}).items() if state not in ('available','not_supplied_at_capture','no_outcomes_at_capture'))
            for g in game_coverage if any(state not in ('available','not_supplied_at_capture','no_outcomes_at_capture') for state in (g.get('market_status') or {}).values())],
        skipped_markets=[g.get('game','Unknown game')+': '+', '.join(m for m,state in (g.get('market_status') or {}).items() if state in ('not_supplied_at_capture','no_outcomes_at_capture'))
            for g in game_coverage if any(state in ('not_supplied_at_capture','no_outcomes_at_capture') for state in (g.get('market_status') or {}).values())])
    previous=board.get('v4_rows') or []
    filtered=prune_unavailable_lines(previous,status)
    if len(filtered)!=len(previous):
        board['v4_rows']=filtered
        wf.store.put('board','board',board)
    previous=filtered
    for card in rows:
        teams={wf.e['engine_team_key'](n) for n in card['Game'].split(' vs ')}
        # Preserve the unique saved fixture identity for existing exact-market
        # forecasts. Never copy a player identifier from the different provider.
        fixtures={str(old['Fixture ID']) for old in previous
            if {wf.e['engine_team_key'](n) for n in str(old.get('Game','')).split(' vs ')}==teams
            and pd.notna(utc_timestamp(old.get('Start (UTC)')))
            and abs((utc_timestamp(old['Start (UTC)'])-utc_timestamp(card['Start (UTC)'])).total_seconds())<=900}
        if len(fixtures)==1:card['Fixture ID']=next(iter(fixtures))
    if rows:
        def family(c):
            return (str(c.get('Fixture ID')),str(c.get('Platform')),normalize_player(c.get('Player','')),
                ('FANTASY',) if fantasy_weights(c) else tuple(sorted(market_columns(c) or ())),
                str(c.get('Period')),str(c.get('Line Type','')).lower())
        rows=newer_quote_rows(previous,rows,family)
        families={family(c) for c in rows}
        # A new regular quote supersedes the old threshold for that market.
        # Special tiers and immutable frozen forecasts remain untouched.
        board['v4_rows']=[c for c in previous if family(c) not in families]+rows
        board.setdefault('v4_summary',[]);board.setdefault('v4_errors',[])
        if rows:board['v4_scan_at']=now()
        wf.store.put('board','board',board)
    ledger=wf.store.get('automation',day) or {}
    # Two disjoint feeds share one daily capture; neither retries the other.
    feed_errors=[]
    ledger['fantasy_partial']=True
    if setting('PRIZEPICKS_API_KEY',''):
        board,feed_errors=import_daily_prizepicks_board(wf,board,ledger,day)
    else:
        feed_errors.append('PRIZEPICKS_API_KEY missing; Fantasy Score uses saved lines only.')
    ledger['feed_partial']=not status.get('complete',False)
    ledger['source_routing']={'regular_props':'The Odds API','fantasy_score':'PrizePicksAPI','league':'NBA'}
    board_run_stage(wf.store,'preparing',not ledger['feed_partial'] and not ledger['fantasy_partial'])
    last_check=wf.store.get('input_health','latest') or {}
    checked_at=utc_timestamp(last_check.get('checked_at'))
    if pd.isna(checked_at) or (pd.Timestamp.now(tz='UTC')-checked_at).total_seconds()>=3600:
        last_check=refresh_input_checks(wf)
    ledger['input_health']=last_check
    current_rows=preparation_rows(board.get('v4_rows',[]))
    if current_rows:
        health_before=wf.store.get('health',day) or {}
        health=refresh_board_health(wf,{'v4_rows':current_rows})
        health['players']={**(health_before.get('players') or {}),**health['players']}
        wf.store.put('health',day,health)
        ledger['player_health']={k:v for k,v in health.items() if k!='players'}
        preparation=prepare_saved_board(wf,{'v4_rows':current_rows},budget_seconds=budget_seconds,max_picks=None)
        board=wf.store.get('board','board') or board
        board_run_stage(wf.store,'finished')
        combos=update_combos(wf.store,generate=True)
    else:
        board_run_stage(wf.store,'finished')
        preparation={'ready':0,'total':0,'attempted':0,'pending':0,'state':'paused'}
        combos={'generated':0}
    ledger.update(last_run=now(),active_odds_provider='The Odds API',fallback=status,
        preparation=preparation,combos=combos,coverage=board_coverage(wf,board),
        feed_partial=ledger.get('feed_partial',True),fantasy_partial=ledger.get('fantasy_partial',True),
        errors=feed_errors+([] if rows or status.get('reused_snapshot') else [status.get('note','Fallback paused; saved lines retained.')]))
    wf.store.put('automation',day,ledger)
    return ledger


def automatic_board_run_with_fallback(wf, refresh=True, budget_seconds=1200):
    # Explicit user routing: regular NBA props + separate native Fantasy feed.
    return run_quota_fallback(wf,budget_seconds)


def daily_cached_board_run(wf, budget_seconds=None, capture_due=True):
    from daily_capture import claim_capture, close_capture
    day=slate_day();store=wf.store
    store.put('board_capture_policy','enabled',True)
    ledger=store.get('automation',day) or {}
    board=store.get('board','board') or {}
    stamp=utc_timestamp(board.get('v4_scan_at'))
    # Adopt an existing capture on deployment instead of charging for another.
    if ledger.get('last_run') and board.get('v4_rows') and pd.notna(stamp) and slate_day(stamp)==day:
        store.put('board_capture_policy','enabled',True)
        close_capture(store,day,now())
    if not capture_due or not claim_capture(store,day,now()):
        # Interrupted imports remain closed, even if no finish was recorded.
        if store.get('daily_board_capture',day):close_capture(store,day,now())
        refresh_combo_health(wf,board)
        report=prepare_saved_board(wf,board,budget_seconds=budget_seconds,max_picks=None)
        refresh_combo_health(wf,board)
        combo_report=update_combos(store,generate=True)
        research_report=update_combos(store,generate=True,quote_mode='research')
        combo_report['research_generated']=research_report.get('generated',0)
        ledger.update(last_run=now(),daily_mode='cached_only',preparation=report,
                      combos=combo_report,
                      coverage=board_coverage(wf,board))
        store.put('automation',day,ledger)
        return ledger
    try:
        try:
            account=odds_account_snapshot(store)
            budget=odds_monthly_budget(store,account)
            spent=int(store.get('request_budget',day+':oddspapi',0))
            store.put('request_budget',day+':oddspapi_cap',min(odds_daily_cap(),spent+budget['remaining']))
        except ValueError:pass
        return automatic_board_run_with_fallback(wf,refresh=True,budget_seconds=budget_seconds)
    finally:
        close_capture(store,day,now())


if '--recover-cached-nba-games' in sys.argv:
    from odds_fallback import decode, market_coverage, finalize_coverage
    if not _database_online:raise SystemExit('Permanent storage unavailable.')
    store=workflow_store
    day=slate_day()
    if day!='2026-11-27':raise SystemExit('Recovery is restricted to the original slate.')
    prefix='3ee64729f386:17b41203f19177a5fbaf:'
    ids=('13d9ca3bcb664829c603755d31401002','5b64071f3e3bf67b0fdea8d1ac81d0ec')
    snapshot_key='the_odds_api_daily_v2:'+prefix+day
    saved=store.get('source',snapshot_key) or {}
    board=store.get('board','board') or {}
    previous=board.get('v4_rows') or []
    if not previous or not saved.get('captured'):raise SystemExit('Existing board or snapshot missing.')
    report=saved['report']
    recovered=[]
    for event_id in ids:
        cache=store.get('source','the_odds_api_game_v2:'+prefix+event_id) or {}
        event=cache.get('event') or {}
        if event.get('id')!=event_id:raise SystemExit('Cached event identity mismatch.')
        if not today_pregame(event.get('commence_time')):raise SystemExit('Game no longer pregame.')
        cards=decode(event,cache['fetched_at'],utc_timestamp(cache['fetched_at']).to_pydatetime())
        counts,states=market_coverage(event,cards,report['requested_markets'])
        if not cards or any(v!='available' for v in states.values()):raise SystemExit('Cached markets still invalid: '+str(states))
        for game in report['game_coverage']:
            if game['event_id']==event_id:game.update(market_counts=counts,market_status=states)
        recovered.extend(cards)
    def append_unique(old,new):
        seen={market_signature(c) for c in old}
        result=list(old)
        for card in new:
            sig=market_signature(card)
            if sig not in seen:result.append(card);seen.add(sig)
        return result
    merged=append_unique(previous,recovered)
    snapshot_rows=append_unique(saved.get('rows') or [],recovered)
    finalize_coverage(report)
    report['lines']=len(snapshot_rows)
    store.put('board','board',dict(board,v4_rows=merged))
    store.put('source',snapshot_key,dict(saved,rows=snapshot_rows,report=report,complete=report['complete']))
    store.put('source','the_odds_api_fallback_latest',report)
    board_download_progress(store,provider='The Odds API',state='saved snapshot',games_total=report['games_available'],games_done=len(report['game_coverage']),games_with_lines=sum(any(g['market_counts'].values()) for g in report['game_coverage']),lines=len(snapshot_rows),missing_markets=[])
    print('RECOVERY',len(previous),len(merged),len(recovered),flush=True)
    print(encode(prepare_saved_board(workflow,{'v4_rows':recovered},budget_seconds=None,max_picks=None)))
    raise SystemExit(0)


if '--rebuild-compact-fantasy' in sys.argv:
    if not _database_online:raise SystemExit('Permanent storage unavailable; no rebuild made.')
    print(encode(rebuild_compact_fantasy(workflow)))
    raise SystemExit(0)


if '--recover-fantasy-source' in sys.argv:
    if not _database_online:raise SystemExit('Permanent storage unavailable; no recovery made.')
    print(encode(recover_fantasy_source(workflow)))
    raise SystemExit(0)


if '--check-prizepicks-source' in sys.argv:
    if not _database_online:raise SystemExit('Permanent storage unavailable; no source check made.')
    print(encode(check_prizepicks_source(workflow_store)))
    raise SystemExit(0)


if '--check-odds-budget' in sys.argv:
    if not _database_online:raise SystemExit('Permanent database unavailable; no odds check made.')
    try:print(encode(probe_batch_odds(workflow)))
    except ValueError as error:print(encode({'available':False,'reason':str(error)}))
    raise SystemExit(0)


if '--check-inputs' in sys.argv:
    if not _database_online:
        raise SystemExit('Permanent database unavailable; input checks were not saved.')
    report = refresh_input_checks(workflow)
    print(encode(report))
    raise SystemExit(0 if all(item.get('available') for item in report['sources'].values()) else 1)


if '--auto-board' in sys.argv:
    if not _database_online:
        raise SystemExit('Permanent database unavailable; no feed or odds requests made.')
    try:
        explicit_refresh='--refresh' in sys.argv
        scheduled='--scheduled' in sys.argv
        if scheduled:
            # GitHub wakes every 10 minutes; capture near the dominant slate.
            # Local-time comparison handles daylight saving automatically.
            current=pd.Timestamp.now(tz='UTC')
            today=slate_day(current)
            try:
                starts=scheduled_scoreboard_starts(workflow.e['saved_fetch'],workflow.e['ESPN_BASE'],current,store=workflow_store)
            except Exception as error:
                print('SCHEDULE_CHECK_ERROR',type(error).__name__,flush=True)
                raise
            if not starts:
                print('No upcoming NBA games verified; paid board refresh skipped.')
                raise SystemExit(0)
            ledger=workflow_store.get('automation',today) or {}
            # Delayed ticks remain due; the ledger and daily capture guard prevent duplicates.
            explicit_refresh=scheduled_board_refresh_due(current,starts,ledger)
        if scheduled:
            earliest_start_pt=min(starts).tz_convert(SLATE_TIMEZONE).isoformat()
            capture_state=(workflow_store.get('daily_board_capture',today) or {}).get('state')
            print('SCHEDULE_DECISION',
                  'earliest_start_pt',earliest_start_pt,
                  'capture_due',bool(explicit_refresh),
                  'capture_state',capture_state,flush=True)
        before_scan = (workflow_store.get('board','board') or {}).get('v4_scan_at')
        report = daily_cached_board_run(workflow,capture_due=explicit_refresh or not scheduled)
        after_scan = (workflow_store.get('board','board') or {}).get('v4_scan_at')
        if os.getenv('GITHUB_OUTPUT'):
            with open(os.environ['GITHUB_OUTPUT'], 'a') as output:
                output.write('new_board=' + str(bool(after_scan and after_scan != before_scan)).lower() + '\n')
        print(encode(report))
        coverage = report.get('coverage') or {}
        if report.get('feed_partial') or report.get('fantasy_partial'):
            print('::warning::Provider feed is incomplete. A successful worker run does not confirm full slate coverage.', flush=True)
        if coverage.get('missed_start') or coverage.get('upcoming_unavailable'):
            print('::warning::Some imported lines missed tipoff or remain unavailable. See saved coverage and calculation reasons.', flush=True)
    except Exception as error:
        if isinstance(error, NameError):
            print('BOARD_NAME_ERROR', getattr(error, 'name', None), flush=True)
        raise SystemExit('Automatic board paused: ' + type(error).__name__ + '. Saved records preserved.') from None
    raise SystemExit(0)

if "--prepare-saved" in sys.argv:
    if not _database_online or not workflow_store.remote:
        raise SystemExit("Permanent database unavailable: preparation cannot run safely in a temporary session.")
    request = workflow_store.get("preparation", "request") or {}
    board = workflow_store.get("board", "board") or {}
    if request.get("enabled") and request.get("day") == slate_day():
        print(encode(prepare_saved_board(workflow, board, budget_seconds=420, max_picks=300)))
    else:
        print("No active preparation request for today's Pacific date. No feed or odds requests made.")
    raise SystemExit(0)


if "--backtest" in sys.argv:
    if not _database_online:
        raise SystemExit("Permanent database unavailable; backtest skipped.")
    projection_v2.print_cli_backtest(workflow_store)
    raise SystemExit(0)


if "--maintenance" in sys.argv:
    if not _database_online:
        raise SystemExit("Permanent database unavailable; maintenance skipped without changing saved data.")

    _report = run_audit_worker(workflow)
    print({
        "run_at": _report["run_at"],
        "grading": _report["grading"],
        "model_reviews": len(_report["learning"]),
    })
    raise SystemExit(0)


# Worker commands exit above. Browser lists use compact read projections only;
# original forecast evidence is fetched individually when opening a pick.
if '--publish-dashboard' not in sys.argv:
    workflow_store=CompactViewStore(workflow_store)
    workflow.store=workflow_store

# Optional password for this shared personal workspace.

import hmac

_password = (
    os.getenv("APP_PASSWORD")
    or setting("APP_PASSWORD", "")
)

if _password and "--publish-dashboard" not in sys.argv:
    entered = st.text_input("App password", type="password")
    if not hmac.compare_digest(entered, _password):
        st.stop()


# ---------------- MOBILE PLAYER BOARD ----------------
import html as _html


def ui_html(value):
    """Prevent Markdown code blocks after optional HTML fragments are empty."""
    return '\n'.join(line.strip() for line in str(value).splitlines() if line.strip())


def ui_text(value):
    return _html.escape(str(value if value is not None else ''))



def ui_name(value):
    text = str(value)
    if ',' in text:
        last, first = text.split(',', 1)
        return first.strip() + ' ' + last.strip()
    return text


def ui_stat(card):
    if fantasy_weights(card):
        return 'Fantasy Score'
    labels = {'PTS': 'PTS', 'REB': 'REB', 'AST': 'AST', 'FG3M': '3PM',
              'TOV': 'TO', 'STL': 'STL', 'BLK': 'BLK'}
    columns = market_columns(card)
    return ' + '.join(labels.get(c, c) for c in columns) if columns else str(card.get('Stat', ''))


def ui_photo(frozen):
    result = (frozen or {}).get('result', {})
    athlete = result.get('roster', {}).get('athlete', {})
    if not athlete:
        athlete = (frozen or {}).get('snapshot', {}).get('roster', {})
    photo = athlete.get('headshot', {}) or (frozen or {}).get('portrait') or {}
    href = photo.get('href', '') if isinstance(photo, dict) else str(photo or '')
    # Only use source-provided HTTPS images; no name-based guesses or new requests.
    return href if href.startswith('https://') else ''


def ui_matches_family(a, b):
    fields = ('Fixture ID', 'Platform', 'Player ID', 'Stat Key', 'Period')
    return all(str(a.get(k)) == str(b.get(k)) for k in fields)


def ui_matched_forecast(card, frozen=None, forecasts=None):
    """Resolve semantic matches using saved compact forecasts."""
    if frozen is None:
        lookup=forecasts if forecasts is not None else forecast_index(saved_forecast_records(workflow_store,card.get('Start (UTC)')))
        frozen=saved_prediction(lookup,card)
    return frozen or {}


def ui_frozen_history(frozen):
    import io
    value=(frozen.get('result') or {}).get('games')
    if isinstance(value,dict) and value.get('source_ref'):
        value=(workflow_store.get('source',value['source_ref']) or {}).get('data')
    if isinstance(value,str):
        try:
            history=pd.read_json(io.StringIO(value),orient='records')
            if not history.empty and {'GAME_DATE','GAME_ID','MIN'}.issubset(history.columns):return history
        except (ValueError,TypeError):pass
    return None


def ui_save_pick(card, frozen):
    frozen=ui_matched_forecast(card,frozen)
    key=frozen.get('id') or identity(card)
    aliases=[(old_key,value) for old_key,value in workflow_store.items('watchlist')
             if old_key in (key,identity(card)) or value.get('forecast_id')==key]
    if any(value.get('active',True) for _,value in aliases):
        for old_key,value in aliases:
            workflow_store.put('watchlist',old_key,dict(value,active=False))
        return False
    fresh,note=line_freshness(card,refresh_checks=dict(workflow_store.items('odds_refresh')),allow_daily_capture=True)
    if not fresh:
        st.info(note);return False
    if not frozen or not pick_is_selectable(card,frozen.get('result') or {}):
        st.info(pick_side_note(card,frozen.get('result') or {}));return False
    workflow_store.put('watchlist',key,{
        'active':True,'saved_at':now(),'card':json_safe(dict(card)),
        'forecast_id':key,'result':frozen.get('result'),
        'board_observed_at':st.session_state.get('v4_scan_at')})
    return True


def ui_tier_marker(card):
    """Confirmed PrizePicks specials only; a blank icon never verifies an unknown tier."""
    if str(card.get('Platform', '')).lower() != 'prizepicks':
        return ''
    tier = str(card.get('Line Type', '')).strip().lower()
    return {'goblin': '👹', 'demon': '😈'}.get(tier, '')


def ui_sparkline(values, line, direction):
    """Oldest to newest saved pregame values; ties stay neutral."""
    line=ui_number(line)
    if not isinstance(values,list) or line is None or direction not in ('MORE','LESS'):return ''
    values=[ui_number(v) for v in values[-10:]]
    values=[v for v in values if v is not None]
    if not values:return ''
    low=min(0,line,*values);high=max(line,*values)
    scale=40/max(high-low,1)
    y=lambda value:46-(value-low)*scale
    bars=[]
    for i,value in enumerate(values):
        color='#91acbc' if value==line else '#23e689' if (value>line)==(direction=='MORE') else '#e04f5f'
        bars.append(f'<rect x="{i*16+3}" y="{y(value):.2f}" width="10" height="{max(1,46-y(value)):.2f}" rx="2" fill="{color}"><title>{value:g}</title></rect>')
    return ('<svg class="sl-sparkline" viewBox="0 0 164 50" role="img" aria-label="Saved pregame results, oldest to newest; green hit, red miss, gray tie">'+
            ''.join(bars)+f'<line x1="0" x2="164" y1="{y(line):.2f}" y2="{y(line):.2f}" stroke="#91acbc" stroke-dasharray="3 3"/></svg>')


def consensus_edge_info(card, result, board_rows=None):
    """Display-only saved quote screen. Never changes the frozen model side."""
    def valid(market):
        if not isinstance(market,dict):return False
        values=[ui_number(market.get(side)) for side in ('more','less')]
        return all(v is not None and 0<=v<=1 for v in values) and abs(sum(values)-1)<.001
    market=result.get('market') or {}
    source='saved forecast'
    if not valid(market):
        market=(engine_no_vig(card) if board_rows is None else engine_no_vig(card,board_rows)) or {}
        source='matching saved board'
    if not valid(market):return {'line_edge':line_edge_info(card,result,board_rows),'model_probability':None,'best_side':None,'best_probability':None,'book_count':0,'aligned':False,'sharp_ev':False}
    from market_compare import sharp_weighted_market
    market=sharp_weighted_market(market)
    direction=str(result.get('direction') or '').upper()
    offered=(pick_offered_sides(card) or ()) if str(card.get('Platform','')).lower()=='prizepicks' else ()
    probability=market.get(direction.lower()) if direction in ('MORE','LESS') else None
    best=max(offered,key=lambda side:float(market[side.lower()])) if offered else None
    best_probability=float(market[best.lower()]) if best else None
    count=ui_number(market.get('book_count'))
    count=int(count) if count is not None and count>=1 else len(market.get('books') or []) or (1 if market.get('book') else 0)
    return {'model_probability':float(probability) if probability is not None else None,
            'best_side':best,'best_probability':best_probability,'book_count':count,'source':source,'market':market,
            'aligned':direction in offered and probability is not None and float(probability)>=.535,
            'sharp_ev':best_probability is not None and best_probability>=.54}


def line_edge_info(card, result, board_rows=None):
    from line_edges import detect
    from market_compare import fuzzy_name_match, matchup_key

    rows=list(st.session_state.get('v4_rows',[]) if board_rows is None else board_rows)
    rows+=card.get('Sportsbook Quotes') or []
    rows+=st.session_state.get('_ui_saved_quote_rows',[]) if board_rows is None else []
    game = matchup_key(card.get('Game'), engine_team_key)
    if not game:
        return None
    rows = [row for row in rows if matchup_key(row.get('Game'), engine_team_key) == game]
    candidates = [row for row in rows if fuzzy_name_match(card.get('Player'), row.get('Player'))]
    # The line search can use only candidate prices, while the comparison
    # still needs the other PrizePicks names to recognize ambiguous aliases.
    edge = detect(card, result, candidates, lambda candidate, _: engine_no_vig(candidate, rows),
                  pick_offered_sides(card) or (), market_columns(card), bool(fantasy_weights(card)))
    # Keep the display guard here too: a warm Streamlit process may retain
    # an older imported detector while rerunning this entrypoint after deploy.
    if edge:
        pp=float(card['Line'])
        if abs(pp-round(pp))<1e-6 and abs(float(edge['book_line'])-pp)<1.0:
            return None
    return edge


def _has_pinnacle(books=None, book=None):
    if str(book or '').lower() == 'pinnacle':
        return True
    return any(
        isinstance(b, dict) and str(b.get('book', '')).lower() == 'pinnacle'
        for b in (books or [])
    )


def ui_line_edge_badge(edge):
    if not edge:return ''
    pin=' · Pin' if _has_pinnacle(edge.get('books')) else ''
    juice=f" ({edge['price']:+.0f})" if edge['price'] is not None else ''
    return '<span class="sl-badge" title="Heuristic estimate from saved two-way quotes; juice is a same-sign book average; conservative spread floor and 65% cap; not calibrated probability or payout EV.">🔥 Books at '+f"{edge['book_line']:g}"+juice+f" vs PP {edge['pp_line']:g} (est. {edge['probability']:.0%} {edge['side']} · {edge['book_count']} books{pin})</span>"


def consensus_matches_filter(info, mode):
    return info.get('aligned',False) if mode=='✓ Sharp aligned (53.5%+)' else bool(info.get('sharp_ev') or info.get('line_edge')) if mode=='🔥 Sharp +EV (54%+)' else True


def consensus_sort_records(records, infos, scores, sort_by):
    if sort_by=='Game time':return list(records)
    field='best_probability' if sort_by=='Highest sharp %' else None
    def rank(card):
        key=identity(card)
        info=infos.get(key) or {}
        value=max(info.get(field) or -1,(info.get('line_edge') or {}).get('probability',-1)) if field else scores.get(key)
        return ui_number(value,-1)
    return sorted(records,key=rank,reverse=True)


def ui_sharp_side_badge(info, direction):
    if not info.get('sharp_ev') or info.get('best_side')==direction:return ''
    side=info['best_side'];arrow='↑' if side=='MORE' else '↓'
    market=info.get('market') or {}
    pin=' · Pin' if _has_pinnacle(market.get('books'),market.get('book')) else ''
    return '<span class="sl-badge" title="Saved consensus threshold screen; model direction unchanged. Entry payout EV is not calculated.">🔥 Sharp +EV side: '+arrow+' '+side+f" {info['best_probability']:.1%} ({info['book_count']} books{pin})</span>"


def ui_card_badges(result, direction):
    from market_compare import sharp_weighted_market
    badges=[]
    market=sharp_weighted_market(result.get('market') or {})
    probability=ui_number(market.get(str(direction).lower())) if direction in ('MORE','LESS') else None
    if probability is not None and 0<=probability<=1:
        pin=' · Pin' if _has_pinnacle(market.get('books'),market.get('book')) else ''
        label='Consensus' if (market.get('book_count') or len(market.get('books') or []))>1 else 'Sportsbook'
        badges.append('<span class="sl-badge" title="Saved no-vig quote for this model direction; not a current offer">'+
                      ('✓ ' if probability>=.535 else '⚠️ ' if probability<.49 else '')+label+f' {probability:.0%}{pin}</span>')
    context=result.get('teammate_context') or {}
    teammates=context.get('out_teammates') or []
    if context.get('available') and teammates:
        names=', '.join(str(item.get('name') or item.get('player_name') or 'Teammate') for item in teammates)
        badges.append('<span class="sl-badge" title="'+ui_text(names+' · Saved injury context; no usage adjustment inferred')+'">🏥 Teammate Out · '+str(len(teammates))+'</span>')
    return ''.join(badges)


def ui_fantasy_contributions(card, result):
    """Show the six frozen component estimates, including negative turnovers."""
    weights=fantasy_weights(card)
    components={item.get('Stat'):item for item in result.get('components') or []}
    labels={'PTS':'Points','REB':'Rebounds','AST':'Assists','STL':'Steals','BLK':'Blocks','TOV':'Turnovers'}
    rows=[]
    for stat,label in labels.items():
        value=ui_number((components.get(stat) or {}).get('Projection'))
        weight=weights.get(stat)
        contribution=value*weight if value is not None and weight is not None else None
        rows.append({'Stat':label,'Projection':f'{value:.2f}' if value is not None else '—',
                     'Weight':f'{weight:g}' if weight is not None else '—',
                     'Fantasy points':f'{contribution:+.2f}' if contribution is not None else '—'})
    with st.expander('How the projection adds up'):
        st.markdown('<table class="sl-fantasy-table"><thead><tr><th>Stat</th><th>Proj.</th><th>×</th><th>FP</th></tr></thead><tbody>'+
                    ''.join('<tr>'+''.join('<td>'+ui_text(value)+'</td>' for value in row.values())+'</tr>' for row in rows)+
                    '</tbody></table>',unsafe_allow_html=True)
        projection=ui_number(result.get('projection'))
        st.markdown('**Projected fantasy score · '+(f'{projection:.2f}' if projection is not None else '—')+'**')
        st.caption('These are analytical component estimates. The saved projection uses the model shown on the pick.')


def ui_forecast_model(card, result):
    from live_mc_v1 import VERSION, stat_group

    if result:
        return 'MC V1' if result.get('forecast_model') == VERSION else 'Analytical'
    return 'MC V1' if stat_group(card, market_columns(card), fantasy_weights(card)) else 'Analytical'


def ui_card_header(card, frozen, direction_class, direction_text, prop_text, marker_html=''):
    photo = ui_photo(frozen)
    name = ui_name(card.get('Player', 'Unknown player'))
    portrait = (f'<img class="sl-photo" src="{ui_text(photo)}" alt="Player portrait">'
                if photo else '<div class="sl-photo sl-initial">' + ui_text(''.join(w[0] for w in name.split()[:2])) + '</div>')
    start = utc_timestamp(card.get('Start (UTC)'))
    tipoff = start.tz_convert(SLATE_TIMEZONE).strftime('%I:%M %p PT') if pd.notna(start) else 'Time unavailable'
    return f'''<div class="sl-person">{portrait}<div class="sl-player-info">
      <h3>{ui_text(name)}{marker_html}</h3><div class="sl-team">{ui_text(card.get('Game', ''))} · {ui_text(tipoff)}</div>
      <div class="sl-prop">{ui_text(prop_text)}</div></div>
      <div class="sl-side {direction_class}">{ui_text(direction_text)}</div></div>'''


def ui_card(card, frozen, health, line_checks, injury_warning=""):
    """Mobile-first pick card. Only frozen model values are displayed."""
    result = (frozen or {}).get('result') or {}
    health = (health.get('players') or {}).get(player_health_key(card)) or {}
    direction = str(result.get('direction') or '').upper()
    projection = ui_number(result.get('projection'))
    probability = ui_number(__import__('probability_calibration').display_probability(result))
    line = ui_number(card.get('Line'))
    line_text = f'{line:g}' if line is not None else '—'
    is_more = direction == 'MORE'
    direction_class = 'more' if is_more else 'less' if direction == 'LESS' else 'pending'
    direction_text = ('↑ MORE' if is_more else '↓ LESS' if direction == 'LESS' else (workflow_store.get('calculation_status', identity(card)) or {}).get('Status', 'Queued'))
    if result:
        direction_text = pick_display_label(card, result) if (frozen or {}).get('mc_v1_shadow') else model_direction_label(result)
        if result.get('tie'):direction_class='pending'
        if not pick_is_selectable(card,result):
            direction_text=pick_display_label(card,result)
            direction_class='pending'
            probability=None
    fresh, freshness_note = line_freshness(card, refresh_checks=line_checks, allow_daily_capture=True)
    if result and not fresh and not fantasy_weights(card):
        probability = None
    platform = str(card.get('Platform', '')).upper()
    tier = str(card.get('Line Type', '')).strip() if platform == 'PRIZEPICKS' else ''
    marker = ui_tier_marker(card)
    tier_note = 'Line type unverified' if platform == 'PRIZEPICKS' and tier.lower() not in ('standard', 'regular', 'goblin', 'demon') else ''
    marker_html = f'<span title="{ui_text(tier)}">{marker}</span>' if marker else ''
    proj_text = f'{projection:.2f}' if projection is not None else '—'
    prob_text = f'{probability:.0%}' if probability is not None else '—'
    prob_label='Saved est. hit' if fantasy_weights(card) and not fresh else 'Est. hit'
    footer=[]
    if injury_warning:footer.append(injury_warning)
    if health.get('blocked'):footer.append('Unavailable · '+str(health.get('note') or 'Player status requires review'))
    elif health.get('statuses'):footer.append('Injury: '+', '.join(health['statuses']))
    if result and not pick_is_selectable(card,result):footer.append(pick_side_note(card,result))
    elif not fresh:footer.append(freshness_note+' · Verify line')
    elif not result:footer.append((workflow_store.get('calculation_status',identity(card)) or {}).get('reason') or 'Projection pending')
    else:footer.append(freshness_note+' · Estimates experimental')
    tier_label=tier_note or tier or platform
    sharp_info=consensus_edge_info(card,result)
    st.markdown(ui_html(f'''<div class="sl-card sl-compact">
      {ui_card_header(card, frozen, direction_class, direction_text, f'{ui_stat(card)} · Line {line_text}', marker_html)}
      <div class="sl-pickline"><div class="sl-proj"><small>Projection</small><b>{proj_text}</b></div>
      <div class="sl-proj"><small>{prob_label}</small><b>{prob_text}</b></div>
      <span class="sl-badge">{ui_text(tier_label)}</span>
      <span class="sl-badge">Model: {ui_forecast_model(card, result)}</span></div>
      <div class="sl-badges">{ui_card_badges(dict(result,market=sharp_info.get("market") or {}),direction)}{ui_sharp_side_badge(sharp_info,direction)}{ui_line_edge_badge(sharp_info.get("line_edge"))}</div>
      {ui_sparkline(result.get("recent_values"),line,direction)}
      <div class="sl-footer">{ui_text(' · '.join(footer))}</div></div>'''), unsafe_allow_html=True)
    if fantasy_weights(card):ui_fantasy_contributions(card,result)
    key = identity(card)
    with st.container(key='pick_actions_'+key):
        if st.button('View research ›', key='detail_' + key, use_container_width=True):
            st.session_state['selected_prop_card'] = dict(card)
            if (frozen or {}).get('mc_v1_shadow'):
                st.session_state['selected_prop_card']['mc_v1_shadow'] = True
            st.rerun()


def ui_history(card, frozen=None):
    frozen=ui_matched_forecast(card,frozen)
    result=frozen.get('result') or {}
    saved_history=ui_frozen_history(frozen)
    player_id=result.get('player_id')
    season=frozen.get('season') or current_season()
    key=f'{player_id}:{season}' if player_id is not None else None
    cached=st.session_state.get('deep_history',{}).get(key)
    if cached is not None:return cached
    chart_id=frozen.get('id') or identity(card)
    window=st.session_state.get('chart_window_buttons_'+chart_id,'L15')
    location=st.session_state.get('chart_location_buttons_'+chart_id,'All')
    need_deep=window in ('L20','Season','H2H') or location!='All'
    if saved_history is not None and not need_deep:return saved_history
    matched=(str(player_id),str(card['Player'])) if player_id is not None else resolve_player(str(card['Player']))
    if matched is None:
        if saved_history is not None:
            st.caption('Using the saved pregame log; extended history is unavailable.')
            return saved_history
        st.info('No unique player match is available for the research breakdown.')
        return None
    player_id,name=matched;key=f'{player_id}:{season}'
    history=st.session_state.get('deep_history',{}).get(key)
    if history is None:
        try:
            with st.spinner('Loading player research…'):
                history=fetch_player_history(player_id,name,season)
            st.session_state.setdefault('deep_history',{})[key]=history
        except Exception:
            if saved_history is None:raise
            st.caption('Extended history unavailable; chart uses the saved pregame log.')
            return saved_history
    return history


def ui_fantasy_rates(card, history, result):
    if history is None:
        history=pd.DataFrame(columns=['GAME_DATE','GAME_ID','MIN','SEASON']+list(fantasy_weights(card) or {}))
    st.markdown('#### Fantasy points per minute')
    cutoff = min(pd.to_datetime(card['Start (UTC)'], utc=True), pd.Timestamp.now(tz='UTC'))
    games = history.copy()
    games['GAME_DATE'] = pd.to_datetime(games['GAME_DATE'], utc=True)
    games = games[games['GAME_DATE'] < cutoff].drop_duplicates('GAME_ID')
    games['FP'] = score_frame(games, card)
    games['MIN'] = pd.to_numeric(games['MIN'], errors='coerce')
    games = games[games['FP'].notna() & games['MIN'].gt(0)].sort_values('GAME_DATE', ascending=False)
    rows = []
    for label, sample in [('Last 5', games.head(5)), ('Last 10', games.head(10)), ('Last 15', games.head(15)), ('Last 20', games.head(20)),
                          ('Current season', games[games['SEASON'] == current_season()])]:
        minutes = sample['MIN'].sum()
        rows.append({'Window': label, 'Games': len(sample), 'Historical FP/min': round(float(sample['FP'].sum() / minutes), 3) if minutes > 0 else None,
                     'Historical FP/5 min':round(float(5 * sample['FP'].sum() / minutes),3) if minutes > 0 else None})
    st.dataframe(pd.DataFrame(rows), hide_index=True, use_container_width=True)
    minutes = ui_number(result.get('minutes'))
    projection = ui_number(result.get('projection'))
    if minutes and projection is not None:
        a, b = st.columns(2)
        a.metric('Projected FP/min', f'{projection / minutes:.3f}')
        b.metric('Projected minutes', f'{minutes:.1f}')
    weights = fantasy_weights(card)
    contributions = []
    for component in result.get('components', []):
        value = ui_number(component.get('Projection'))
        stat = component.get('Stat')
        if value is not None and stat in weights:
            contributions.append({'Stat': stat, 'Projected stat': round(value, 2),
                                  'Scoring weight': weights[stat], 'FP contribution': round(value * weights[stat], 2)})
    if contributions:
        with st.expander('Six-stat fantasy calculation'):
            st.dataframe(pd.DataFrame(contributions), hide_index=True, use_container_width=True)
            st.caption('Contributions show the matchup calculation before any learned blend. The displayed final projection may differ when a learned model is active.')
    st.caption('Historical FP/min uses total fantasy points ÷ total played minutes in each window. Projected FP/min is the frozen final projection ÷ projected minutes.')


def pick_history_sample(history, card, window='L15', location='All', reference=None, opponent_id=None):
    """Select pregame appearances once for every chart control."""
    games = history.copy()
    current = pd.Timestamp.now(tz='UTC') if reference is None else pd.to_datetime(reference, utc=True)
    start = pd.to_datetime(card.get('Start (UTC)'), utc=True, errors='coerce')
    if pd.isna(start):
        raise ValueError('A verified fixture start is required for historical comparisons.')
    games['GAME_DATE'] = pd.to_datetime(games['GAME_DATE'], utc=True, errors='coerce')
    games = games[games['GAME_DATE'] < min(start, current)].drop_duplicates('GAME_ID')
    games['VALUE'] = score_frame(games, card)
    games['VALUE'] = pd.to_numeric(games['VALUE'], errors='coerce')
    games = games[games['VALUE'].notna() & np.isfinite(games['VALUE'])]
    if location != 'All':
        games = games[games['HOME_AWAY'] == location]
    if window == 'Season':
        year = current.tz_convert('America/Los_Angeles').year
        if current.tz_convert('America/Los_Angeles').month < 10:
            year -= 1
        games = games[games['SEASON'] == f'{year}-{str(year+1)[-2:]}']
    elif window == 'H2H':
        if opponent_id is None:
            raise ValueError('Opponent identity could not be verified for H2H.')
        games = games[games['OPPONENT_ID'].astype(str) == str(opponent_id)]
    games = games.sort_values('GAME_DATE', ascending=False)
    if window == 'H2H':
        games = games.head(15)
    elif window.startswith('L'):
        games = games.head(int(window[1:]))
    return games


def pick_chart_spec(games, line, direction):
    """One interactive chart: same line, direction, scale and labels for all windows."""
    rows = []
    for _, row in games.sort_values('GAME_DATE').iterrows():
        value = float(row['VALUE'])
        tie = value == line
        hit = value > line if direction == 'MORE' else value < line
        stamp = row['GAME_DATE'].tz_convert('America/Los_Angeles')
        matchup = str(row.get('MATCHUP', 'Opponent unavailable'))
        rows.append({'Game': stamp.strftime('%m/%d') + ' · ' + matchup,
                     'Date': stamp.strftime('%Y-%m-%d'), 'Matchup': matchup,
                     'Value': value, 'Outcome': 'Tie' if tie else 'Hit' if hit else 'Miss'})
    values = [r['Value'] for r in rows] + [float(line), 0.0]
    low, high = min(values), max(values)
    padding = max((high-low)*.12, 1.0)
    domain = [low-padding if low < 0 else 0, high+padding]
    return {'height': 270, 'data': {'values': rows}, 'layer': [
        {'mark': {'type': 'bar', 'cornerRadiusTopLeft': 4, 'cornerRadiusTopRight': 4},
         'encoding': {
             'x': {'field': 'Game', 'type': 'ordinal', 'sort': None,
                   'axis': {'title': None, 'labelAngle': -45, 'labelLimit': 110}},
             'y': {'field': 'Value', 'type': 'quantitative', 'scale': {'domain': domain}, 'axis': {'title': None}},
             'color': {'field': 'Outcome', 'type': 'nominal', 'scale': {'domain': ['Hit','Miss','Tie'], 'range': ['#23e689','#e04f5f','#91acbc']}, 'legend': None},
             'tooltip': [{'field':'Date'}, {'field':'Matchup'}, {'field':'Value','title':'Stat result'}, {'field':'Outcome'}]}},
        {'data': {'values': [{'Line': float(line)}]},
         'mark': {'type':'rule','strokeDash':[7,4],'color':'#ffffff','strokeWidth':2},
         'encoding': {'y': {'field':'Line','type':'quantitative'}, 'tooltip':[{'field':'Line','title':'Prop line'}]}},
        {'data': {'values': [{'Line':float(line), 'Label':f'Line {line:g}'}]},
         'mark': {'type':'text','align':'left','baseline':'bottom','dy':-5,'color':'#ffffff','fontSize':12},
         'encoding': {'x': {'value':5}, 'y':{'field':'Line','type':'quantitative'},'text':{'field':'Label'}}}
    ], 'config': {'background':'transparent','view':{'stroke':None}, 'axis':{'labelColor':'#b5c5d8','gridColor':'#28384a','domainColor':'#43566d'}}}


def ui_recent_chart(card, history, frozen=None):
    frozen=ui_matched_forecast(card,frozen)
    if history is None:history=ui_frozen_history(frozen)
    chart_id=frozen.get("id") or identity(card)
    if history is None or history.empty:
        st.info('No verified pregame game log is available for this player.')
        return
    if frozen is None:
        frozen = saved_prediction(forecast_index(saved_forecast_records(workflow_store, card.get('Start (UTC)'))),card) or {}
    result = frozen.get('result') or {}
    direction = result.get('direction')
    if direction not in ('MORE','LESS'):
        st.info('Calculate this pick first so the chart can show results for its actual MORE or LESS selection.')
        return
    line = ui_number(card.get('Line'))
    if line is None:
        st.info('The comparison line is unavailable.')
        return
    st.markdown('#### ' + ui_stat(card) + ' · ' + direction + f' {line:g}')
    window = st.segmented_control('Window', ['L5','L10','L15','L20','Season','H2H'],
                                  default='L15', key='chart_window_buttons_' + chart_id,
                                  width='stretch') or 'L15'
    location = st.segmented_control('Location', ['All','Home','Away'], default='All',
                                    key='chart_location_buttons_' + chart_id,
                                    width='stretch') or 'All'
    opponent_id = None
    if window == 'H2H':
        teams = espn_teams()
        lookup = {engine_team_key(t['displayName']): str(t['id']) for t in teams}
        team_key = engine_team_key(result.get('team', ''))
        participants = [engine_team_key(p) for p in str(card.get('Game','')).split(' vs ')]
        opponents = [lookup[p] for p in participants if p != team_key and p in lookup]
        if team_key in participants and len(opponents) == 1:
            opponent_id = opponents[0]
    try:
        sample = pick_history_sample(history, card, window, location, opponent_id=opponent_id)
    except (ValueError, KeyError) as error:
        st.info(str(error))
        return
    if sample.empty:
        st.info('No verified appearances match these filters.')
        return
    st.vega_lite_chart(pick_chart_spec(sample, line, direction), use_container_width=True)
    values = sample['VALUE']
    hits = int((values > line).sum() if direction == 'MORE' else (values < line).sum())
    ties = int((values == line).sum())
    misses = len(values) - hits - ties
    decided = hits + misses
    rate = f'{hits/decided:.0%}' if decided else '—'
    st.markdown(f'''<div style="display:flex;gap:14px;flex-wrap:wrap;padding:12px 14px;border:1px solid #33465a;border-radius:12px;margin-top:8px">
<span><b>{direction} hits</b> {hits}/{len(values)}</span><span><b>Misses</b> {misses}</span><span><b>Ties</b> {ties}</span><span><b>Hit rate</b> {rate}</span></div>''', unsafe_allow_html=True)
    st.caption('Green: selected side hit · Red: missed · Gray: tie. Historical hit rate excludes ties; it is not a predicted probability or platform settlement.')




def ui_pick_context_strip(card, result):
    """Display saved context only; never refresh a quote or revise a forecast."""
    context = result.get('game_context') or {}
    available = context.get('available') is True
    minutes = ui_number(result.get('minutes'))
    spread = ui_number(context.get('home_spread')) if available else None
    risk = str(context.get('risk') or 'Unavailable') if available else 'Unavailable'
    if risk not in ('Lower', 'Moderate', 'Higher'):
        risk = 'Unavailable'
    colors = {'Lower':'#53dfab','Moderate':'#f0ca78','Higher':'#ff8e99','Unavailable':'#a3b6ca'}
    spread_text = (str(context.get('home', 'Home')) + f' {spread:+g}') if spread is not None else 'Unavailable'
    st.markdown('''<style>
    .sl-context-grid{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:10px;margin:16px 0 6px}
    .sl-context-tile{background:#102234;border:1px solid #30485e;border-radius:12px;padding:12px 14px;min-width:0}
    .sl-context-tile small{display:block;color:#a5b8cb;font-size:.74rem;margin-bottom:6px}
    .sl-context-tile strong{display:block;color:#f1f6fc;font-size:1.05rem;overflow-wrap:anywhere}
    @media(max-width:600px){.sl-context-grid{gap:6px}.sl-context-tile{padding:10px 8px}.sl-context-tile strong{font-size:.86rem}}
    </style>''', unsafe_allow_html=True)
    st.markdown('<div class="sl-context-grid">'
        + '<div class="sl-context-tile"><small>Projected minutes</small><strong>'+ (f'{minutes:.1f}' if minutes is not None else 'Unavailable') + '</strong></div>'
        + '<div class="sl-context-tile"><small>Saved game spread</small><strong>'+ui_text(spread_text)+'</strong></div>'
        + '<div class="sl-context-tile"><small>Blowout context</small><strong style="color:'+colors[risk]+'">'+ui_text(risk)+'</strong></div></div>', unsafe_allow_html=True)
    st.caption('Saved with the forecast · Spread-based blowout context, not a calibrated probability or an automatic minutes deduction.')


def ui_drivers(card, result):
    components=result.get('components') or []
    def factor(key):
        values=[ui_number(c.get(key)) for c in components]
        values=[v for v in values if v is not None]
        return sum(values)/len(values) if values else None
    minutes=ui_number(result.get('minutes'));pace=factor('Pace factor');position=factor('Position factor')
    position_label='Unavailable' if position is None else 'Favorable' if position>1.01 else 'Tough' if position<.99 else 'Neutral'
    context=result.get('game_context') or {};risk=context.get('risk') if context.get('available') else None
    risk_label={'Lower':'🟢 Lower','Moderate':'🟡 Moderate','Higher':'🔴 Higher'}.get(risk,'Unavailable')
    availability=result.get('availability') or {}
    starting=availability.get('starting_status') or 'Not confirmed'
    tiles=[('Minutes outlook',f'{minutes:.1f} min' if minutes is not None else 'Unavailable'),
           ('Pace adjustment',f'{pace:.2f}×' if pace is not None else 'Unavailable'),('Position matchup',position_label),
           ('Blowout indicator',risk_label),('Starting status',starting)]
    features=result.get('predictive_context') or {}
    if features:
        days=features.get('days_since_last_appearance');shift=features.get('minutes_shift')
        tiles += [('Last appearance',f'{days} day(s) ago' if days is not None else 'Unavailable'),
                  ('L5 vs prior L5 minutes',f'{shift:+.1f} min' if shift is not None else 'Unavailable')]
    st.markdown('#### What drives this pick')
    st.markdown('<div class="sl-drivers">'+''.join('<div class="sl-context-tile"><small>'+ui_text(k)+'</small><strong>'+ui_text(v)+'</strong></div>' for k,v in tiles)+'</div>',unsafe_allow_html=True)


def ui_hit_strip(card, history, frozen):
    line=ui_number(card.get('Line'));direction=(frozen.get('result') or {}).get('direction')
    if line is None or direction not in ('MORE','LESS'):return
    labels=[]
    for window in ('L5','L10','L15'):
        sample=pick_history_sample(history,card,window=window,reference=frozen.get('created_at'))
        values=sample['VALUE'];decided=values[values!=line]
        hits=((decided>line) if direction=='MORE' else (decided<line)).sum()
        labels.append(window+' · '+(f'{hits/len(decided):.0%}' if len(decided) else '—'))
    st.markdown('<div class="sl-hit-strip">'+'<span></span>'.join(ui_text(x) for x in labels)+'</div>',unsafe_allow_html=True)


def ui_frozen_sources(result):
    with st.expander('Calculation & saved data sources'):
        if not result:
            st.info('No saved calculation for this pick.')
            return
        from audit_display import format_value, format_table, readable
        st.metric('Projected minutes', format_value(result.get('minutes'), 'decimal'))
        components = result.get('components') or []
        if components:
            st.markdown('**Projection components**')
            st.dataframe(format_table(components, components=True), hide_index=True, width='stretch')
        model = result.get('learning_model') or {}
        version = result.get('model_version') or result.get('engine_version') or result.get('version') or (model.get('version') if isinstance(model,dict) else None)
        st.caption('Model version: '+readable(version))
        if model:
            st.caption('Saved learning model: '+readable(model))
        for key, label in (('probability_method','Probability method'),('probability_note','Probability notes')):
            if result.get(key):st.caption(label+': '+readable(result[key]))
        availability = result.get('availability') or {}
        st.markdown('**Injury notes**')
        if isinstance(availability,dict) and availability:
            st.dataframe(pd.DataFrame([{'Field':str(key).replace('_',' ').capitalize(),'Detail':readable(value)}
                for key,value in availability.items()]), hide_index=True, width='stretch')
        else:
            st.caption(readable(availability) if availability else 'No saved injury notes.')
        warnings = result.get('warnings') or []
        if warnings:
            st.markdown('**Warnings**')
            for warning in warnings if isinstance(warnings,(list,tuple)) else [warnings]:
                st.warning(readable(warning))


def ui_detail(card, forecasts, selection_key='selected_prop_card', back_label='‹  Plays'):
    if st.button('< Back', key='back_to_plays'):
        st.session_state.pop(selection_key, None)
        if card.get('mc_v1_shadow'):
            st.session_state['plays_clean_stat'] = 'Fantasy'
        st.rerun()
    frozen = ui_matched_forecast(card,forecasts=forecasts)
    result = (frozen or {}).get('result') or {}
    name = ui_name(card.get('Player', ''))
    photo = ui_photo(frozen)
    portrait = (f'<img class="sl-photo sl-detail-photo" src="{ui_text(photo)}" alt="Player portrait">'
                if photo else '<div class="sl-photo sl-detail-photo sl-initial">' + ui_text(''.join(w[0] for w in name.split()[:2])) + '</div>')
    line = ui_number(card.get('Line'))
    line_text = f'{line:g}' if line is not None else '—'
    st.markdown(ui_html(f'''<div class="sl-detail-heading"><div class="sl-person">{portrait}<div>
    <div class="sl-eyebrow">PLAYER BREAKDOWN</div><h2>{ui_text(name)} {ui_tier_marker(card)}</h2>
    <div class="sl-team">{ui_text(card.get('Game', ''))}</div>
    <div class="sl-prop">{ui_text(ui_stat(card))} · {ui_text(str(card.get('Platform', '')).upper())}{(' · Line type unverified') if str(card.get('Platform', '')).lower() == 'prizepicks' and str(card.get('Line Type', '')).strip().lower() not in ('standard', 'regular', 'goblin', 'demon') else ' · '+ui_text(card.get('Line Type',''))}</div>
    </div></div><div class="sl-badges">{ui_card_badges(result,result.get('direction'))}</div></div>'''), unsafe_allow_html=True)
    if result:
        direction = str(result.get('direction', '')).upper()
        side = ('↑ MORE' if direction == 'MORE' else '↓ LESS' if direction == 'LESS' else 'Not calculated')
        side_class = 'more' if direction == 'MORE' else 'less' if direction == 'LESS' else 'pending'
        if not pick_is_selectable(card, result) and not frozen.get('mc_v1_shadow'):
            side = model_direction_label(result)
        projection = ui_number(result.get('projection'))
        probability = ui_number(__import__('probability_calibration').display_probability(result))
        if not pick_is_selectable(card, result): probability = None
        st.markdown(ui_html(f'''<div class="sl-hero"><div class="sl-side {side_class}">{ui_text(side)} {line_text}</div>
        <div class="sl-proj"><small>Model: {ui_forecast_model(card, result)}</small><b>{f'{projection:.2f}' if projection is not None else '—'}</b></div>
        <div class="sl-proj"><small>Estimated hit</small><b>{f'{probability:.0%}' if probability is not None else '—'}</b></div></div>'''), unsafe_allow_html=True)
        st.caption(line_freshness(card,refresh_checks=dict(workflow_store.items('odds_refresh')),allow_daily_capture=True)[1]+' · Frozen pregame forecast · Experimental probability estimate')
        if not pick_is_selectable(card, result):
            st.warning(pick_side_note(card, result))
    else:
        st.info('No frozen forecast yet. Use Calculate board in Settings; no sample projection is substituted.')
    if frozen.get('mc_v1_shadow'):
        return
    tab = st.segmented_control('Pick research', ['Overview', 'Matchup', 'Market', 'History'],
                               default='Overview', key='pick_sections_' + identity(card),
                               label_visibility='collapsed', width='stretch') or 'Overview'
    history = None
    try:
        if tab == 'Overview':
            history = ui_history(card, frozen)
            if history is not None:
                ui_recent_chart(card,history,frozen)
                ui_hit_strip(card,history,frozen)
            ui_drivers(card,result)
            if fantasy_weights(card):ui_fantasy_rates(card,history,result)
            ui_frozen_sources(result)
        elif tab == 'Matchup':
            render_player_availability(card)
            render_team_advanced(card)
            render_position_defense(card)
            with st.expander('Additional team scoring context'):
                if st.button('Load team scoring context', key='detail_team_scoring_' + identity(card)):
                    render_team_scoring(card)
        elif tab == 'Market':
            if card.get('Platform') == 'kalshi':
                render_kalshi(card)
            market = engine_no_vig(card)
            if market:
                st.write(f"Matching sportsbook no-vig MORE: **{market['more']:.1%}** · LESS: **{market['less']:.1%}**")
            else:
                st.caption('No unique matching sportsbook over/under pair available.')
            context = result.get('game_context') or {'available': False, 'reason': 'No game market context saved with this forecast.'}
            if st.button('Refresh game market context', key='detail_context_refresh_' + identity(card)):
                st.session_state['detail_context_' + identity(card)] = engine_game_context(card)
            refreshed = st.session_state.get('detail_context_' + identity(card))
            if refreshed is not None:
                st.caption('Refreshed display context; the original forecast is retained.')
            shown = refreshed if refreshed is not None else context
            if shown.get('available'):
                total = ui_number(shown.get('total'))
                columns = st.columns(2)
                columns[0].metric('Game total', f'{total:g}' if total is not None else '—')
                columns[1].metric('Market favorite', str(shown.get('favorite') or 'Unavailable'))
                game_win = shown.get('moneyline_no_vig')
                if game_win:
                    st.caption(f"Game-win market: {shown.get('home', 'Home')} {game_win['home']:.1%} · "
                               f"{shown.get('away', 'Away')} {game_win['away']:.1%}. These are game-win estimates, not player-prop probabilities.")
                st.caption('Game context source: ' + str(shown.get('source') or 'Unavailable') +
                           ' · fetched (UTC): ' + str(shown.get('fetched_at') or 'Unavailable'))
            else:
                st.caption(str(shown.get('reason') or 'Game market context unavailable.'))
        else:
            render_card_history(card)
            history = ui_history(card, frozen)
            ui_frozen_sources(result)
            if history is not None:ui_recent_chart(card,history,frozen)
    except Exception:
        st.warning('This research section could not load. Your frozen forecast remains unchanged.')


@st.fragment(run_every="300s")
def render_news_ticker():
    from urllib.parse import urlparse
    with st.expander("Live Injury News", expanded=False):
        try:
            # Bypass session read cache for this single isolated record.
            news_store = workflow_store._store if isinstance(workflow_store, CompactViewStore) else workflow_store
            if not isinstance(news_store, TursoStore):
                st.caption("News storage unavailable.")
                return
            rows = news_store.query(
                "SELECT payload FROM sports_records WHERE namespace=? AND key=?",
                ("injury_news", "latest"), fetch=True)
            snapshot = json.loads(rows[0][0]) if rows else {}
            posts = snapshot.get("posts") or []
            if not posts:
                st.caption("No news synced yet.")
                return
            st.caption("Last sync: " + str(snapshot.get("synced_at", "Unknown")) +
                       " · Public feed posts, not verified injury reports. Scheduled sync every 30 minutes (may be delayed).")
            items = []
            for post in posts[:10]:
                link = str(post.get("link", ""))
                parsed = urlparse(link)
                source = ('<a href="' + ui_text(link) + '" target="_blank" rel="noopener noreferrer">Source</a>'
                          if parsed.scheme == "https" and parsed.hostname == "bsky.app" else "")
                items.append('<div style="padding:10px 0;border-bottom:1px solid #1e3547;">'
                    '<div style="color:#9db1c0;font-size:.75rem;">' + ui_text(post.get("timestamp")) +
                    ' · ' + source + '</div><div style="color:#f3f8ff;overflow-wrap:anywhere;">' +
                    ui_text(post.get("text")) + '</div></div>')
            st.markdown(ui_html('<div style="max-height:320px;overflow-y:auto;background:#10202e;'
                'border:1px solid #1e3547;border-radius:14px;padding:0 12px;">' +
                ''.join(items) + '</div>'), unsafe_allow_html=True)
        except Exception:
            st.caption("News temporarily unavailable. Saved picks are unaffected.")


def fantasy_plays_index(store, rows, forecasts, reference):
    from live_mc_v1 import VERSION

    selected = {}
    pending = {}
    for card in rows:
        if (not card.get('Decoded') or str(card.get('Platform')).lower() != 'prizepicks'
                or not fantasy_weights(card) or not today_pregame(card.get('Start (UTC)'), reference)):
            continue
        key = identity(card)
        frozen = saved_prediction(forecasts, card)
        if (frozen and (frozen.get('result') or {}).get('forecast_model') == VERSION
                and str(frozen['card'].get('Line Type')).lower() == str(card.get('Line Type')).lower()):
            selected[key] = dict(frozen, card=card)
        else:
            pending[f'{VERSION}:{key}'] = (key, card)
    if not pending:
        return selected

    reader = getattr(store, 'mc_v1_fantasy_items', None)
    shadow = reader(pending) if callable(reader) else {
        key: store.get('monte_carlo_results', key) for key in pending
    }
    for shadow_key, (key, card) in pending.items():
        saved = shadow.get(shadow_key) or {}
        start = utc_timestamp(card['Start (UTC)'])
        generated = utc_timestamp(saved.get('generated_at'))
        if (saved.get('version') != VERSION or saved.get('forecast_id') != key
                or saved.get('player') != card.get('Player') or saved.get('game') != card.get('Game')
                or saved.get('stat') != str(card.get('Stat')).lower()
                or ui_number(saved.get('line')) != ui_number(card.get('Line'))
                or utc_timestamp(saved.get('start')) != start
                or pd.isna(generated) or generated > reference or generated >= start):
            continue

        # The shadow writer records the primary forecast's side in "direction".
        # Read MC V1's side from its two saved conditional simulation probabilities.
        more = ui_number(saved.get('conditional_more'))
        less = ui_number(saved.get('conditional_less'))
        if more is None or less is None or not (0 <= more <= 1 and 0 <= less <= 1) or more == less:
            continue
        side, probability = ('MORE', more) if more > less else ('LESS', less)
        selected[key] = dict(id=key, card=card, created_at=saved['generated_at'], mc_v1_shadow=True,
                             result=dict(direction=side, forecast_model=VERSION,
                                         estimated_hit_probability=probability))
    return selected


def is_fantasy_plays_view():
    selected = st.session_state.get('selected_prop_card') or {}
    return st.session_state.get('plays_clean_stat') == 'Fantasy' or selected.get('mc_v1_shadow', False)


def track_moved_line_pick(store, signature, card, pick, frozen, reference):
    # Price and direction changes must not count the same market as a new pick.
    key = hashlib.sha256(encode(signature).encode()).hexdigest()
    store.put('moved_line_tracker', key, {
        'forecast_id': frozen.get('id') or identity(card),
        'event_id': frozen.get('event_id'),
        'player': card['Player'],
        'stat': 'PRA' if set(market_columns(card)) == {'PTS', 'REB', 'AST'} else 'PTS',
        'prizepicks_line': pick['PrizePicks line'],
        'pinnacle_line': pick['Pinnacle line'],
        'probability': pick['Hit if no push'],
        'timestamp': reference.isoformat(),
        'direction': pick['Side'],
        'card': {field: card.get(field) for field in ('Fixture ID', 'Platform', 'Player', 'Stat Key',
                 'Period', 'Line', 'Line Type', 'Game', 'Start (UTC)', 'Stat')},
    }, immutable=True)


def ui_moved_line_card(card, pick, frozen, injury_warning=""):
    side = pick['Side']
    direction = '↑ MORE' if side == 'MORE' else '↓ LESS'
    st.markdown(ui_html(f'''<div class="sl-card sl-compact">
      {ui_card_header(card, frozen, side.lower(), direction, ui_stat(card))}
      <div class="sl-pickline">
      <div class="sl-proj"><small>PrizePicks</small><b>{pick['PrizePicks line']:g}</b></div>
      <div class="sl-proj"><small>Pinnacle</small><b>{pick['Pinnacle line']:g}</b></div>
      <div class="sl-proj"><small>Poisson hit</small><b>{pick['Hit if no push']:.2%}</b></div></div>
      <div class="sl-footer">Push probability {pick['Push']:.2%}{ui_text(' · ' + injury_warning) if injury_warning else ''}</div></div>'''), unsafe_allow_html=True)


def moved_line_quote_reference(cards, rows, saved_rows, reference):
    from itertools import chain
    from line_edges import stamp

    # The cache key stays stable until a quote becomes eligible. Keep future
    # timestamps out and use the real clock separately to exclude live games.
    latest = pd.Timestamp(reference).floor('D')
    embedded = chain.from_iterable(card.get('Sportsbook Quotes') or [] for card in cards)
    for quote in chain(rows, saved_rows, embedded):
        if str(quote.get('Platform', '')).lower() != 'pinnacle':
            continue
        observed = stamp(quote.get('Odds checked (UTC)'))
        captured = stamp(quote.get('Provider fetched at'))
        if observed and captured:
            available = max(observed, captured)
            if latest < available <= reference:
                latest = available
    return latest


def calculate_moved_line_picks(cards, rows, saved_rows, quote_reference):
    from line_edges import experimental_moved_line
    from market_compare import matchup_key
    from team_normalization import normalize_team

    games = {}
    for quote in rows + saved_rows:
        games.setdefault(matchup_key(quote.get('Game'), normalize_team), []).append(quote)
    picks = {}
    for card in cards:
        game = matchup_key(card.get('Game'), normalize_team)
        estimate = experimental_moved_line(
            card, games.get(game, []), quote_reference, engine_no_vig,
            market_columns(card), pick_offered_sides(card),
        )
        if estimate:
            picks[market_signature(card)] = (card, {
                'Side': estimate['side'],
                'PrizePicks line': float(card['Line']), 'Pinnacle line': estimate['book_line'],
                'Hit if no push': estimate['probability'], 'Push': estimate['push'],
            })
    return sorted(picks.items(), key=lambda item: item[1][1]['Hit if no push'], reverse=True)


def plays_page(records, view_key, per_page=50):
    pages = (len(records) + per_page - 1) // per_page
    page = 1
    if pages > 1:
        page = int(st.number_input('Page', min_value=1, max_value=pages, value=1,
                                   step=1, key=f'plays_page_{view_key}'))
    start = (page - 1) * per_page
    return records[start:start + per_page]


def precompute_moved_lines(wf, reference):
    from injury_news import card_news_key, read_live_posts
    from line_edges import saved_quotes

    store = wf.store
    day = slate_day(reference)
    board = store.get('board', 'board') or {}
    rows = board.get('v4_rows') or []
    players = (store.get('health', day) or {}).get('players', {})
    injuries = board_live_injuries(rows, read_live_posts(store), reference)
    cards = [card for card in rows
             if card.get('Decoded') and today_pregame(card.get('Start (UTC)'), reference)
             and injuries.get(card_news_key(card)) != 'OUT'
             and not (players.get(player_health_key(card)) or {}).get('blocked')]
    saved_rows = saved_quotes(store, day)[0] if cards else []
    quote_reference = moved_line_quote_reference(cards, rows, saved_rows, reference)
    ranked = calculate_moved_line_picks(cards, rows, saved_rows, quote_reference) if cards else []
    forecasts = forecast_index(saved_forecast_records(store, reference)) if ranked else {}
    for signature, (card, pick) in ranked:
        track_moved_line_pick(store, signature, card, pick, saved_prediction(forecasts, card) or {}, reference)
        key = hashlib.sha256(encode(signature).encode()).hexdigest()
        store.save_moved_line_preview(key, {'day': day, 'published_at': reference.isoformat(),
                                           'card': card, 'pick': pick})
    return len(ranked)


def render_experimental_moved_lines(health, blocked_news, reference, store, forecasts, warnings=None, *, board=None):
    from injury_news import card_news_key

    st.caption("Experimental Pinnacle estimate for Standard PTS and PRA. Hit probability is conditional on no push.")
    from dashboard_pages import page_number, PAGE_SIZE

    players = health.get('players', {})
    day = slate_day(reference)
    saved = store.get('combo', 'dashboard:goblin-suggestions') or {}
    published_at = saved.get('moved_published_at') if saved.get('slate') == day else None
    if not published_at:
        st.info('Waiting for the board worker to publish Moved-Line picks.')
        return

    def cohorts():
        offset = 0
        while True:
            rows = store.moved_line_previews(day, published_at, offset)
            yield rows
            if len(rows) < PAGE_SIZE:
                return
            offset += PAGE_SIZE

    current_lines = {identity(card) for card in board} if board is not None else None

    def selectable(row):
        card = row['card']
        return ((current_lines is None or identity(card) in current_lines)
                and today_pregame(card.get('Start (UTC)'), reference)
                and card_news_key(card) not in blocked_news
                and not (players.get(player_health_key(card)) or {}).get('blocked'))

    from dashboard_pages import paginated
    key = 'moved_line_page'
    current = st.session_state.get(key, 1)
    visible, count = paginated(cohorts(), (current - 1) * PAGE_SIZE, selectable)
    if not count:
        st.info('No upcoming Standard PTS or PRA lines meet the experimental threshold.')
        return
    selected = page_number(st, count, key)
    if selected != current:
        visible, _ = paginated(cohorts(), (selected - 1) * PAGE_SIZE, selectable)
    visible = [(row['card'], row['pick']) for row in visible]
    for offset in range(0, len(visible), 2):
        for column, (card, pick) in zip(st.columns(2, gap='small'), visible[offset:offset + 2]):
            with column:
                frozen = saved_prediction(forecasts, card) or {}
                ui_moved_line_card(card, pick, frozen, (warnings or {}).get(card_news_key(card), ''))


def ui_saved_quote_rows():
    day = slate_day()
    revision = (day, st.session_state.get('v4_scan_at'),
                st.session_state.get('_ui_displayed_board_revision'))
    if st.session_state.get('_ui_quote_revision') != revision:
        from line_edges import saved_quotes
        try:
            st.session_state['_ui_saved_quote_rows'] = saved_quotes(workflow_store, day)[0]
        except Exception:
            st.session_state.pop('_ui_saved_quote_rows', None)
            st.session_state.pop('_ui_quote_revision', None)
            return []
        st.session_state['_ui_quote_revision'] = revision
    return st.session_state.get('_ui_saved_quote_rows', [])


def board_live_injuries(rows, posts, reference):
    from injury_news import card_news_key, live_status_for

    statuses = {}
    if posts:
        players = {card_news_key(card) for card in rows if today_pregame(card.get('Start (UTC)'), reference)}
        for player in players:
            status = live_status_for(posts, *player, reference)
            if status in ('OUT', 'QUESTIONABLE', 'DOUBTFUL'):
                statuses[player] = status
    return statuses


def ui_board(page):
    # Browsing renders saved forecasts only; worker controls live in Settings.
    rows = st.session_state.get('v4_rows', [])
    reference = combo_clock()
    forecasts = forecast_index(saved_forecast_records(workflow_store, reference))
    gc.collect()
    if page == 'Plays' and is_fantasy_plays_view():
        forecasts = fantasy_plays_index(workflow_store, rows, forecasts, reference)
    health = workflow_store.get('health', slate_day()) or {}
    coverage = workflow_store.get('coverage', slate_day()) or {}
    from injury_news import card_news_key, news_warning, read_live_posts
    injuries = board_live_injuries(rows, read_live_posts(workflow_store), reference)
    blocked_news = {key for key, status in injuries.items() if status == 'OUT'}
    warnings = {key: news_warning(status) for key, status in injuries.items() if status != 'OUT'}
    for card in rows:
        frozen = saved_prediction(forecasts, card)
        if frozen:
            forecasts[identity(card)] = frozen
    if blocked_news:
        st.warning('Ruled out by Bluesky injury news: ' + ', '.join(sorted({name for name, _ in blocked_news})))
    selected = st.session_state.get('selected_prop_card')
    if selected is not None and (str(selected.get('Platform','')).lower()=='draftkings'
                                 or card_news_key(selected) in blocked_news
                                 or not today_pregame(selected.get('Start (UTC)'))):
        st.session_state.pop('selected_prop_card', None)
        selected = None
    if selected is not None:
        if warning := warnings.get(card_news_key(selected)):
            st.warning(warning)
        ui_detail(selected, forecasts)
        return
    st.subheader('Your NBA plays')
    view='All props'
    market_filter='All'
    sharp_sort='Model score'
    if page=='Plays':
        board_choice=st.segmented_control('Board',['Model picks','All props'],default='Model picks',key='plays_clean_board',width='stretch') or 'Model picks'
        view='Top plays' if board_choice=='Model picks' else 'All props'
        market_choice=st.segmented_control('Market',['All','Sharp aligned','Sharp 54%+','Moved-Line +EV'],default='All',key='plays_clean_market',width='stretch') or 'All'
        if market_choice == 'Moved-Line +EV':
            render_experimental_moved_lines(health, blocked_news, reference, workflow_store, forecasts, warnings, board=rows)
            return
        market_filter={'All':'All','Sharp aligned':'✓ Sharp aligned (53.5%+)','Sharp 54%+':'🔥 Sharp +EV (54%+)'}[market_choice]
    stat_choice=st.segmented_control('Stat',['All','PTS','REB','AST','PRA','3PM','Fantasy'],default='All',key='plays_clean_stat',width='stretch') or 'All'
    stat={'PTS':'Points','REB':'Rebounds','AST':'Assists','Fantasy':'Fantasy Score'}.get(stat_choice,stat_choice)
    kind='Fantasy' if stat=='Fantasy Score' else 'All'
    confidence_filter=direction_filter='All'
    platform='PrizePicks'
    game_window='All upcoming'
    compact_lines=False
    search=''
    if page=='Plays':
        tier=st.segmented_control('Line type',['Standard','Goblin'],default='Standard',key='plays_clean_tier',width='stretch') or 'Standard'
        direction_filter=st.segmented_control('Direction',['All','MORE','LESS'],default='All',key='plays_direction_filter_v3',width='stretch') or 'All'
        with st.expander('Optional filters'):
            search=st.text_input('Find player',placeholder='Search by name…',key='plays_clean_search')
            compact_lines=st.checkbox('Group alternate lines',value=False,key='plays_clean_group')
            st.caption('Sharp filters use saved no-vig sportsbook probabilities, not entry payout EV.')
    else:
        tier=st.selectbox('Line type',['All','Standard','Goblin','Demon','Unverified'],key='saved_clean_tier')
    auto=workflow_store.get('automation',slate_day()) or {}
    if auto.get('feed_partial') or auto.get('fantasy_partial'):st.caption('Partial feed · Missing provider pages are excluded.')
    records = [card for card in rows if str(card.get('Platform','')).lower() not in ('draftkings','kalshi')]
    # Keep every not-yet-started game visible, including late tipoffs.
    if game_window == 'Later games':
        cutoff = pd.Timestamp.now(tz='UTC') + pd.Timedelta(minutes=60)
        records = [c for c in records if pd.notna(utc_timestamp(c.get('Start (UTC)')))
                   and utc_timestamp(c.get('Start (UTC)')) > cutoff]
    unique = {}
    for card in records:
        if card_news_key(card) in blocked_news:
            continue
        if not card.get('Decoded') or not market_columns(card):
            continue
        if page != 'Saved':
            if not today_pregame(card.get('Start (UTC)')):
                continue
        if platform != 'All' and str(card.get('Platform')).lower() != platform.lower():
            continue
        stat_columns=set(market_columns(card))
        required={'Points':{'PTS'},'Rebounds':{'REB'},'Assists':{'AST'},'PRA':{'PTS','REB','AST'},'3PM':{'FG3M'}}
        if stat=='Fantasy Score' and not fantasy_weights(card):continue
        if stat in required and (fantasy_weights(card) or stat_columns!=required[stat]):continue
        if search.strip() and search.strip().lower() not in ui_name(card['Player']).lower():
            continue
        signature = market_signature(card)
        if page == 'Plays' and kind == 'Fantasy':
            signature = (signature, str(card.get('Line Type')).strip().lower())
        unique.setdefault(signature, card)
    records = list(unique.values())
    if kind == 'Fantasy':
        if platform not in ('All', 'PrizePicks'):
            st.info('Fantasy Score is currently supported for PrizePicks NBA. Choose PrizePicks or All platforms.')
        elif not records:
            st.info('No PrizePicks Fantasy Score lines are imported for today. In Settings, rebuild the saved PrizePicks feed without API calls. The feed must contain an actual fantasy line.')
        elif view == 'Top plays' and not any(identity(c) in forecasts for c in records):
            st.info('Fantasy lines are imported. Waiting for saved MC V1 picks for these lines.')
    records = [c for c in records if tier=='All' or (str(c.get('Platform','')).lower()=='prizepicks' and
               (str(c.get('Line Type','')).lower() in ('standard','regular') if tier=='Standard' else
                str(c.get('Line Type','')).lower() not in ('standard','regular','goblin','demon') if tier=='Unverified' else
                str(c.get('Line Type','')).lower()==tier.lower()))]
    # Filter frozen model directions before market ranking, grouping and pagination.
    def matches_direction(card):
        result = (saved_prediction(forecasts, card) or {}).get('result') or {}
        direction = str(result.get('direction') or '').upper()
        return direction in ('MORE', 'LESS') and (str(card.get('Line Type','')).lower() != 'goblin' or direction == 'MORE') and (direction_filter == 'All' or direction == direction_filter)
    records = [card for card in records if matches_direction(card)]
    if confidence_filter == 'Proven Edges':
        from probability_calibration import display_probability
        def matches_proven_edges(card):
            result = (saved_prediction(forecasts, card) or {}).get('result') or {}
            direction = str(result.get('direction') or '').upper()
            if direction not in ('MORE', 'LESS'):
                return False
            is_fantasy = bool(fantasy_weights(card))
            probability = display_probability(result)
            return ((not is_fantasy and set(market_columns(card)) == {'FG3M'})
                    or (is_fantasy and direction == 'MORE')
                    or (probability is not None and 0 <= probability < 0.50))
        records = [card for card in records if matches_proven_edges(card)]
    sharp_infos={}
    if page=='Plays' and (market_filter!='All' or sharp_sort=='Highest sharp %'):
        from market_compare import matchup_key

        # Keep provider aliases and other PrizePicks players in the matchup for identity checks.
        board_by_game = {}
        for row in rows + ui_saved_quote_rows():
            game = matchup_key(row.get('Game'), engine_team_key)
            board_by_game.setdefault(game, []).append(row)
        sharp_infos={identity(c):consensus_edge_info(c,(saved_prediction(forecasts,c) or {}).get('result') or {},
            board_by_game.get(matchup_key(c.get('Game'), engine_team_key),[])) for c in records}
        records=[c for c in records if consensus_matches_filter(sharp_infos[identity(c)],market_filter)]
    if view == 'Top plays':
        line_checks = dict(workflow_store.items('odds_refresh'))
        calculated = [c for c in records if identity(c) in forecasts
                   and not (health.get('players', {}).get(player_health_key(c)) or {}).get('blocked', False)]
        verified = [c for c in calculated
                   if line_freshness(c,refresh_checks=line_checks,allow_daily_capture=True)[0]
                   and pick_is_selectable(c, forecasts[identity(c)]['result'])
                   and not forecasts[identity(c)]['result'].get('tie', False)]
        records = calculated
        if calculated and not verified:
            st.warning('No entry-ready picks passed the current checks. Showing saved pregame projections for review below. Their exact lines or offered directions need verification; these are not current slip recommendations.')
        elif len(calculated)>len(verified):
            st.caption(f'{len(calculated)-len(verified)} saved forecasts need line verification; they remain visible below with review labels.')

    else:
        records.sort(key=lambda c: (str(c['Player']), ui_stat(c), float(c['Line'])))
    # Display-only grouping: alternate thresholds are still retained as
    # separate immutable forecast identities for audit and grading.
    if page != 'Saved' and records:
        if compact_lines:
            groups = {}
            for candidate in records:
                group_key = (
                    str(candidate.get('Fixture ID', '')),
                    str(candidate.get('Platform', '')).lower(),
                    str(candidate.get('Player', '')).casefold().strip(),
                    str(candidate.get('Stat Key', '')),
                    str(candidate.get('Period', '')),
                    str(candidate.get('Line Type', '')),
                )
                groups.setdefault(group_key, []).append(candidate)
            grouped = []
            hidden = 0
            for alternatives in groups.values():
                if len(alternatives) == 1:
                    grouped.append(alternatives[0])
                    continue
                # Frozen, eligible forecasts rank ahead of uncalculated lines.
                # Do not infer confidence from unvalidated probability fields.
                def display_priority(candidate):
                    frozen = forecasts.get(identity(candidate))
                    if not frozen:
                        return (0, -1.0, -1.0)
                    result = frozen.get('result', {})
                    if not pick_is_selectable(candidate, result):
                        return (1, -1.0, -1.0)
                    captured=utc_timestamp(candidate.get('Tier Fetched At') if candidate.get('Tier Source')=='prizepicksapi.com' else candidate.get('Odds checked (UTC)'))
                    return (2, captured.value if pd.notna(captured) else 0, 0)
                grouped.append(max(alternatives, key=display_priority))
                hidden += len(alternatives) - 1
            records = grouped
            if view != 'Top plays':
                records.sort(key=lambda c: (str(c['Player']), ui_stat(c), float(c['Line'])))
            if hidden:
                st.caption(
                    f'{hidden} alternate threshold(s) hidden from display only. '
                    'Turn off grouping to see all lines; saved picks and grading are unchanged.'
                )
    if page != 'Saved':
        records = earliest_game_first(records)
    if page=='Plays':
        scores={key:((value or {}).get('result') or {}).get('standardized_gap') for key,value in forecasts.items()}
        records=consensus_sort_records(records,sharp_infos,scores,sharp_sort)
    if not records:
        st.info("No matching upcoming picks for today (Pacific time). Try All props or clear filters. The app will not substitute tomorrow's games. Imports and calculation are under Settings.")
        return
    page_key = (page, slate_day(reference), view, market_filter, stat, tier, direction_filter)
    visible = plays_page(records, page_key, per_page=50 if page == 'Plays' else 24)
    if view != 'Top plays':
        line_checks = dict(workflow_store.items('odds_refresh'))
    # Standard cards may also show a saved moved-line badge.
    if page == 'Plays':
        ui_saved_quote_rows()
    for offset in range(0, len(visible), 2):
        card_columns = st.columns(2, gap='small')
        for column, card in zip(card_columns, visible[offset:offset + 2]):
            with column:
                frozen = saved_prediction(forecasts,card)
                ui_card(card, frozen, health, line_checks, warnings.get(card_news_key(card), ''))


# ---------------- APP HEADER ----------------
# Apply the new landing preference once; later manual filter changes are retained.
if not st.session_state.get('_standard_landing_v1'):
    st.session_state['mobile_tier'] = 'Standard'
    st.session_state['fantasy_tier_filter'] = 'Standard'
    st.session_state['_standard_landing_v1'] = True
st.markdown("""<style>
.sl-sparkline{display:block;width:164px;height:50px;margin:6px auto;}
.sl-drivers{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin:8px 0;}
.sl-drivers .sl-context-tile:first-child{grid-column:1/-1;}
.sl-hit-strip{display:flex;justify-content:space-around;padding:9px;background:#0d1822;border:1px solid #1d3242;border-radius:10px;font-size:.78rem;}
.sl-results-kpis{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;margin:8px 0 14px;}
.sl-results-kpi{background:linear-gradient(145deg,#10202e,#0b1620);border:1px solid #1e3547;border-radius:14px;box-shadow:0 6px 18px rgba(0,0,0,.22);padding:11px 13px;}
.stApp [data-testid="stExpander"]{background:linear-gradient(145deg,#10202e,#0b1620);border:1px solid #1e3547;border-radius:14px;box-shadow:0 6px 18px rgba(0,0,0,.22);}
.sl-results-kpi span{display:block;font-size:.74rem;color:#9db1c0;}
.sl-results-kpi strong{display:block;font-size:1.5rem;line-height:1.3;color:#f3f8ff;}
:root { color-scheme:dark; }
.stApp {background:radial-gradient(ellipse at 50% 0%,#07121b 0%,#07121b 44%,#07121b 100%);color:#f3f8ff;}
.stApp h1,.stApp h2,.stApp h3,.stApp h4,.stApp p,.stApp label {color:#f3f8ff;}
.stApp [data-testid="stCaptionContainer"] p {color:#a9b9cb;}
.block-container {max-width:1040px;padding-top:1.2rem;padding-bottom:6rem;}
.sl-card {background:linear-gradient(135deg,#0d1822,#0d1822);border:2px solid #1d3242;border-radius:19px;padding:17px 17px 12px;margin:18px 0 6px;box-shadow:3px 4px 0 #23e689,0 12px 28px #0005;}
.sl-person {display:flex;align-items:center;gap:16px;min-width:0;}
.sl-person h3 {margin:0;color:white;font-size:1.3rem;line-height:1.25;}
.sl-photo {width:78px;height:86px;object-fit:cover;border-radius:14px;background:#102431;flex-shrink:0;}
.sl-initial {display:flex;align-items:center;justify-content:center;font-size:24px;color:#23e689;}
.sl-team {color:#91acbc;font-weight:700;font-size:.93rem;margin-top:3px;}
.sl-muted {color:#9db1c0;font-size:.77rem;margin-top:5px;}
.sl-prop {color:#1d3242;font-size:.92rem;margin-top:4px;}
.sl-dot {color:#23e6a2;}
.sl-pickline,.sl-hero {display:flex;align-items:center;justify-content:space-between;gap:9px;background:linear-gradient(120deg,#0d1822,#0d1822);border:1px solid #1d3242;border-radius:14px;padding:12px;margin-top:14px;}
.sl-side {font-size:1.08rem;font-weight:850;white-space:nowrap;text-align:center;border-radius:13px;padding:10px 14px;min-width:115px;}
.sl-side.more {background:#23e689;border:2px solid #23e689;color:#07150e;box-shadow:0 0 17px #00d46c44;}
.sl-side.less {background:#e04f5f;border:2px solid #e04f5f;color:#20050d;}
.sl-side.pending {background:#2c3b4c;color:#d9e2eb;font-size:.85rem;}
.sl-proj {display:flex;flex-direction:column;align-items:center;min-width:0;text-align:center;}
.sl-proj small {font-size:.69rem;color:#c1cedb;white-space:nowrap;}
.sl-proj b {font-size:1.45rem;color:#23e689;line-height:1.3;}
.sl-detail-heading {margin:8px 0 12px;}.sl-detail-heading h2 {margin:3px 0;font-size:1.7rem;}
.sl-detail-photo {width:100px;height:110px;}.sl-eyebrow {font-size:.7rem;font-weight:800;letter-spacing:.12em;color:#9eb0c3;}
.sl-hero {border:2px solid #1d3242;padding:18px 14px;margin:16px 0 8px;}
.sl-hero .sl-proj b {font-size:2rem;}
.stApp [data-testid="stButton"] button {border-radius:13px;border:1px solid #1d3242;background:#0d1822;color:#f0f6fc;}
.stApp button[data-variant="segmented_control"]{background:#0d1822!important;border-color:#1d3242!important;color:#cbd9e2!important;}
.stApp button[data-variant="segmented_control"][aria-checked="true"]{background:#23e689!important;border-color:#23e689!important;color:#07121b!important;}
.stApp button[data-variant="segmented_control"]:hover{background:#132b39!important;}
.stApp [data-testid="stButton"] button:hover {border-color:#23e689;color:#23e689;}
.stApp [data-testid="stRadio"] [role="radiogroup"] {gap:.35rem;}
.stApp [data-testid="stRadio"] label {border-radius:12px;}
.stApp [data-testid="stMetric"] {background:#0d1822;border:1px solid #1d3242;border-radius:12px;padding:10px;}
@media(max-width:600px){.block-container{padding:1rem .65rem 6rem;}.sl-card{padding:12px;}.sl-photo{width:65px;height:75px;}.sl-detail-photo{width:82px;height:94px;}.sl-person h3{font-size:1.09rem;}.sl-detail-heading h2{font-size:1.25rem;}.sl-pickline,.sl-hero{padding:9px 6px;gap:5px;}.sl-side{font-size:.83rem;min-width:90px;padding:9px 5px;}.sl-proj small{font-size:.57rem;}.sl-proj b{font-size:1.17rem;}.sl-hero .sl-proj b{font-size:1.45rem;}}

/* Board cards: compact two-column desktop layout, stacked by Streamlit on phones. */
.sl-card.sl-compact {border-radius:12px;padding:10px 11px 8px;margin:7px 0 2px;box-shadow:none;}
.sl-compact .sl-person {gap:9px;}
.sl-compact .sl-photo {width:46px;height:52px;border-radius:9px;}
.sl-compact .sl-initial {font-size:18px;}
.sl-compact .sl-player-info {min-width:0;flex:1;}
.sl-compact .sl-person h3 {font-size:1rem;line-height:1.2;overflow-wrap:anywhere;}
.sl-compact .sl-team {font-size:.7rem;line-height:1.2;margin-top:2px;font-weight:500;}
.sl-compact .sl-prop {font-size:.82rem;margin-top:3px;font-weight:700;}
.sl-compact .sl-muted {font-size:.65rem;margin-top:2px;line-height:1.2;}
.sl-compact .sl-pickline {padding:6px 7px;margin-top:7px;border-radius:9px;gap:6px;}
.sl-compact .sl-side {min-width:78px;padding:6px 7px;font-size:.82rem;border-radius:8px;box-shadow:none;border-width:1px;}
.sl-compact .sl-side.pending {font-size:.67rem;white-space:normal;}
.sl-compact .sl-proj small {font-size:.59rem;}
.sl-compact .sl-proj b {font-size:1.08rem;line-height:1.15;}
@media(max-width:600px){
 .sl-card.sl-compact {padding:8px 10px 7px;margin:5px 0 1px;}
 .sl-compact .sl-photo {width:42px;height:47px;}
 .sl-compact .sl-person h3 {font-size:.96rem;}
 .sl-compact .sl-pickline {padding:5px 7px;margin-top:6px;}
}

.stApp [data-testid="stSidebar"] {background:#0d1822;}
.stApp [data-testid="stAlert"] {background:#0d1822;border:1px solid #1d3242;}
.stApp [data-baseweb="input"],.stApp [data-baseweb="select"] > div {background:#0d1822;color:#f3f8ff;border-color:#1d3242;}
.sl-context-tile {background:#0d1822!important;border-color:#1d3242!important;}
.combo-choice.more,.fc-more {color:#23e689!important;}
.combo-choice.less,.fc-less {color:#e04f5f!important;}

.sl-status {display:block;color:#9db1c0;font-size:.75rem;white-space:nowrap;overflow:hidden;text-overflow:ellipsis;margin:0 0 8px;padding:5px 9px;background:#0d1822;border:1px solid #1d3242;border-radius:20px;}
.sl-card {background:linear-gradient(145deg,#10202e,#0b1620);border:1px solid #1e3547;border-radius:14px;box-shadow:0 6px 18px rgba(0,0,0,.22);}
.sl-compact .sl-person {align-items:center;}
.sl-compact .sl-photo {width:52px;height:60px;}
.sl-compact .sl-side {min-width:0;max-width:105px;flex-shrink:0;}
.sl-compact .sl-prop {color:#dce8ef;}
.sl-compact .sl-pickline {background:transparent;border:0;border-top:1px solid #1d3242;border-radius:0;justify-content:space-around;padding-top:9px;}
.sl-badge {display:inline-block;font-size:.66rem;line-height:1.35;border:1px solid #1d3242;border-radius:6px;padding:3px 6px;color:#bcd0dc;background:#102431;}
.sl-badges {display:flex;gap:5px;flex-wrap:wrap;}.sl-badges:empty{display:none;}
.sl-footer {font-size:.63rem;color:#9db1c0;line-height:1.4;margin-top:6px;}
.sl-fantasy-table {width:100%;border-collapse:collapse;font-size:.75rem;}
.sl-fantasy-table th,.sl-fantasy-table td {padding:5px 3px;border-bottom:1px solid #1d3242;text-align:right;}
.sl-fantasy-table th:first-child,.sl-fantasy-table td:first-child {text-align:left;}
.st-key-sports_lab_page_buttons [data-testid="stButtonGroup"] {flex-wrap:nowrap!important;gap:2px!important;}
.st-key-combo_mode [data-testid="stButtonGroup"] {flex-wrap:nowrap!important;}
.st-key-mobile_stat_pills [data-testid="stButtonGroup"] {flex-wrap:nowrap!important;overflow-x:auto;gap:3px!important;}
@media(max-width:600px){
 .st-key-sports_lab_page_buttons button {font-size:.72rem!important;padding:6px 5px!important;min-height:32px!important;min-width:0!important;}
 .st-key-sports_lab_page_buttons button p {font-size:.72rem!important;white-space:nowrap;}
 .st-key-combo_mode button {min-width:0!important;padding-inline:4px!important;}
 .st-key-combo_mode button p {font-size:.8rem!important;white-space:nowrap;}
 .st-key-mobile_stat_pills button {padding:5px 8px!important;flex-shrink:0;}
 .st-key-mobile_stat_pills button p {font-size:.73rem!important;white-space:nowrap;}
 .sl-compact .sl-person h3{font-size:.94rem;}.sl-compact .sl-side{font-size:.72rem;padding:6px;max-width:95px;}
}

@media(max-width:600px){
 [class*="st-key-pick_actions_"] [data-testid="stHorizontalBlock"]{flex-wrap:nowrap!important;gap:6px!important;align-items:center;}
 [class*="st-key-pick_actions_"] [data-testid="stColumn"]{min-width:0!important;}
 [class*="st-key-pick_actions_"] [data-testid="stColumn"]:first-child{flex:7 1 0%!important;width:70%!important;}
 [class*="st-key-pick_actions_"] [data-testid="stColumn"]:last-child{flex:3 1 0%!important;width:30%!important;}
 [class*="st-key-pick_actions_"] button{min-height:34px!important;padding:4px 6px!important;}
 [class*="st-key-pick_actions_"] button p{font-size:.75rem!important;white-space:nowrap;}
}
</style>""", unsafe_allow_html=True)
def render_pp_tier_refresh():
    rows = [row for row in st.session_state.get('v4_rows',[]) if today_pregame(row.get('Start (UTC)'))]
    with st.expander('PrizePicks Regular / Goblin / Demon feed'):
        st.caption('Separate provider, never OddsPAPI. Each refresh below makes at most 2 provider requests. Successful pages and continuation cursors are saved. Cached quotes may be delayed.')
        if st.button('Check Fantasy feed — no API calls'):
            all_rows = st.session_state.get('v4_rows', [])
            summary, details = pp_fantasy_check(all_rows, pp_cached_combined())
            saved_summary, _ = fantasy_saved_summary(all_rows, workflow_store.items('forecast'), dict(workflow_store.items('grade')))
            summary.update(saved_summary)
            from audit_display import render_saved_report
            render_saved_report(st,summary)
            st.caption('Upcoming counts exclude started games. Saved forecasts include earlier games and remain available in the Fantasy tab. This check does not request new lines or statistics.')
            if details:
                st.dataframe(pd.DataFrame(details),hide_index=True,use_container_width=True)
            else:
                st.info('No fantasy-labelled records in the saved feed. Use the targeted Fantasy Score refresh for today; website availability and feed availability can differ.')
        fantasy_refresh = st.button('Refresh Fantasy Score only (max 2 requests)',type='primary')
        full_refresh = False  # Regular props come from The Odds API only.
        rebuild = st.button('Rebuild from saved PrizePicks feed — no API calls')
        if not (fantasy_refresh or full_refresh or rebuild):
            return
        try:
            if not rows:
                raise ValueError('No saved upcoming games for today to match against. Your old forecasts are preserved.')
            calls = 0
            if rebuild:
                payload = pp_cached_combined()
                if not payload:
                    raise ValueError('No saved feed available. No API request made.')
            else:
                key = setting('PRIZEPICKS_API_KEY','')
                if not key:
                    raise ValueError('PRIZEPICKS_API_KEY is missing.')
                filters = {'league':'NBA','status':'active','view':'compact','limit':1000}
                if fantasy_refresh:
                    filters['limit']=100
                    filters['stat'] = 'Fantasy Score'
                def fetch_page(params):
                    return prizepicks_projection_page(workflow_store,params,
                        'Refresh my NBA Fantasy Score lines' if fantasy_refresh else 'Refresh my NBA tier-labelled board')
                payload,calls = pp_download_pages(workflow_store,
                    'pp_fantasy_v3' if fantasy_refresh else 'pp_tiers_v1',fetch_page,filters,
                    max_pages=2 if fantasy_refresh else 10,continuation_seconds=86400)
            fantasy_refresh = True
            items = payload['items']
            if fantasy_refresh:
                items = [item for item in items if pp_stat_key((item.get('market') or {}).get('stat')) == ('FANTASY',)]
            if not items:
                raise ValueError(f'The provider returned no {"Fantasy Score " if fantasy_refresh else ""}records for this request. Downloaded data saved; existing board preserved. Requests made: {calls}.')
            merged,count = pp_merge_tiers(rows,items,payload['fetched_at'],fantasy_only=fantasy_refresh)
            merged = [r for r in st.session_state.get('v4_rows', []) if not today_pregame(r.get('Start (UTC)'))] + merged
            st.session_state['v4_rows'] = merged
            st.session_state.pop('calculated_board',None)
            st.session_state.pop('selected_prop_card',None)
            workspace_store('board',{field:st.session_state.get(field) for field in BOARD_FIELDS})
            fantasy_count = len({identity(row) for row in merged if fantasy_weights(row)})
            st.session_state['pp_tier_notice'] = (
                f'Imported {count} outcomes; {fantasy_count} unique Fantasy Score lines. Requests made: {calls}. '
                'Calculate the board for new projections, then choose PrizePicks → Fantasy → All props. Existing frozen forecasts preserved. '
                + ('Download incomplete; cursor saved. Click the same refresh to continue, at most 2 more requests. ' if payload.get('partial') else 'This filtered download is complete. ')
                + 'Feed downloaded from (UTC): '+str(payload.get('fetched_at')))
            st.rerun()
        except Exception as error:
            st.error(str(error))
            st.caption('No automatic retry or additional refresh is performed. Check Fantasy feed can inspect saved pages without API calls.')


def import_native_kalshi_rows(rows, fetch, teams, stamp):
    series_map = {
        "KXNBAPTS": {"PTS"}, "KXNBAREB": {"REB"},
        "KXNBAAST": {"AST"}, "KXNBA3PT": {"FG3M"},
        "KXNBASTL": {"STL"}, "KXNBABLK": {"BLK"},
        "KXNBAPA": {"PTS", "AST"}, "KXNBAPR": {"PTS", "REB"},
        "KXNBARA": {"REB", "AST"}, "KXNBAPRA": {"PTS", "REB", "AST"},
    }
    aliases = {"GS": "GSW", "NY": "NYK", "NO": "NOP", "SA": "SAS", "WSH": "WAS", "PHO": "PHX", "UTAH": "UTA"}
    fixtures = {}
    for row in rows:
        if row.get("Decoded") and str(row.get("Period", "")).lower() == "result":
            if pd.to_datetime(row["Start (UTC)"], utc=True) > stamp:
                fixtures.setdefault(str(row["Fixture ID"]), []).append(row)
    imported, seen, warnings, available = [], set(), [], 0
    for fixture_rows in fixtures.values():
        game = fixture_rows[0]
        names = {engine_team_key(x) for x in str(game["Game"]).split(" vs ")}
        matched = [t for t in teams if engine_team_key(t["displayName"]) in names]
        if len(names) != 2 or len(matched) != 2:
            warnings.append(str(game["Game"]) + ": team mapping unavailable.")
            continue
        codes = [aliases.get(t["abbreviation"], t["abbreviation"]) for t in matched]
        day = pd.to_datetime(game["Start (UTC)"], utc=True).tz_convert("America/New_York").strftime("%y%b%d").upper()
        for series, columns in series_map.items():
            templates = {}
            for row in fixture_rows:
                if not fantasy_weights(row) and set(market_columns(row) or []) == columns:
                    templates.setdefault(normalize_player(row["Player"]), []).append(row)
            if not templates:
                continue
            for first, second in (codes, codes[::-1]):
                ticker = f"{series}-{day}{first}{second}"
                try:
                    data = fetch("events/" + ticker)
                except Exception:
                    warnings.append(ticker + ": public request failed.")
                    continue
                event = data.get("event") or {}
                if event.get("event_ticker") != ticker or event.get("series_ticker") != series:
                    continue
                available += 1
                for market in data.get("markets", event.get("markets", [])):
                    if market.get("event_ticker") != ticker or market.get("status") not in ("active", "open"):
                        continue
                    if market.get("strike_type") != "greater" or market.get("market_type") != "binary":
                        continue
                    if float(market.get("notional_value_dollars", "1")) != 1:
                        continue
                    close = pd.to_datetime(market.get("close_time"), utc=True, errors="coerce")
                    if pd.isna(close) or close <= stamp:
                        continue
                    title = str(market.get("title") or market.get("yes_sub_title", ""))
                    candidates = templates.get(normalize_player(title.split(":", 1)[0]), [])
                    if not candidates or len({str(r["Player ID"]) for r in candidates}) != 1:
                        continue
                    line = numeric_line(market.get("floor_strike"))
                    if line is None or abs(line + 0.5 - round(line + 0.5)) > 1e-6:
                        continue
                    contract = market.get("ticker")
                    if not contract:
                        continue
                    for side, direction in (("yes", "MORE"), ("no", "LESS")):
                        try:
                            ask = float(market.get(side + "_ask_dollars") or "nan")
                        except (ValueError, TypeError):
                            continue
                        if not math.isfinite(ask) or not 0 < ask < 1:
                            continue
                        key = (contract, side)
                        if key in seen:
                            continue
                        seen.add(key)
                        row = dict(candidates[0])
                        for field in ("Available Sides", "Tier Source", "Tier Observed At", "Tier Fetched At", "Tier Projection ID"):
                            row.pop(field, None)
                        row.update({
                            "Platform": "kalshi", "Line": line, "Raw Handicap": line,
                            "Line Type": "Unverified", "Direction": direction,
                            "Market ID": "native:" + contract, "Outcome ID": side,
                            "Odds": None, "Decoded": True, "mainLine Flag": None,
                            "Line Status": "Native Kalshi greater-than threshold",
                            "Kalshi Ticker": contract, "Kalshi Source": "public API",
                            "Kalshi Ask Dollars": ask, "Kalshi Fetched At": stamp.isoformat(),
                        })
                        imported.append(row)
    return imported, warnings, available


def render_native_kalshi_refresh():
    return  # Kalshi imports disabled.
    rows = [row for row in st.session_state.get("v4_rows", [])
            if today_pregame(row.get("Start (UTC)"))]
    if not rows:
        return
    with st.expander("Kalshi native player contracts"):
        st.caption("Loads available contracts for matched players and stats in your saved future games. Uses public Kalshi data, not OddsPAPI. Quotes need order-book and fee checks; an ask alone does not guarantee a fill.")
        if not st.button("Load Kalshi contracts for saved games"):
            return
        try:
            with st.spinner("Checking native Kalshi contracts..."):
                imported, warnings, events = import_native_kalshi_rows(
                    rows, kalshi_public, espn_teams(), pd.Timestamp.now(tz="UTC")
                )
            if not imported:
                st.warning(f"No uniquely matched open player contracts found ({events} matching events). Existing board preserved.")
                for warning in warnings[:5]:
                    st.caption(warning)
                return
            # Replace native imports only. Keep other providers and frozen forecasts.
            merged = [r for r in rows if r.get("Kalshi Source") != "public API"] + imported
            st.session_state["v4_rows"] = merged
            st.session_state.pop("calculated_board", None)
            st.session_state.pop("selected_prop_card", None)
            workspace_store("board", {field: st.session_state.get(field) for field in BOARD_FIELDS})
            st.session_state["native_kalshi_notice"] = f"Imported {len(imported)} Kalshi priced outcomes. Select Platform: kalshi and Line type: All. Calculate the board to save new forecasts."
            if warnings:
                st.session_state["native_kalshi_notice"] += f" {len(warnings)} event requests/mappings were unavailable; coverage is partial."
            st.rerun()
        except Exception as error:
            st.error(str(error))


@st.cache_data(ttl=300, max_entries=5, show_spinner=False)
def ui_nba_schedule_empty(day):
    """Check the Pacific slate without importing odds or writing forecasts."""
    try:
        begin = pd.Timestamp(day, tz=SLATE_TIMEZONE)
        end = begin + pd.DateOffset(days=1)
        dates = begin.strftime('%Y%m%d') + '-' + end.strftime('%Y%m%d')
        response = requests.get(ESPN_BASE + 'scoreboard',
                                params={'dates': dates, 'limit': 1000}, timeout=5)
        response.raise_for_status()
        events = response.json().get('events')
        if not isinstance(events, list):
            return None
        starts = [utc_timestamp(event['date']) for event in events]
        if any(pd.isna(start) for start in starts):
            return None
        return not any(begin <= start < end for start in starts)
    except Exception:
        return None


# Navigation uses a normal app rerun so Streamlit removes the previous page's
# trailing blocks. Only the lightweight status poll is a timed fragment.
def publish_live_dashboard(wf):
    from goblin_tracker import playable_rows, suggested_pairs
    from injury_news import live_status_for, read_live_posts

    reference = combo_clock()
    day = slate_day(reference)
    posts = read_live_posts(wf.store)
    rows = playable_rows(wf.research_rows(day=day))
    eligible = [row for row in rows
                if live_status_for(posts, row['Player'], row['Start (UTC)'], reference) != 'OUT']
    pairs = suggested_pairs(eligible, reference, day)
    moved = precompute_moved_lines(wf, reference)
    wf.store.put('combo', 'dashboard:goblin-suggestions',
                 {'slate': day, 'pairs': pairs, 'moved_published_at': reference.isoformat()})
    return {'goblin_pairs': len(pairs), 'moved_line_picks': moved}


if '--publish-dashboard' in sys.argv:
    if not _database_online or not workflow_store.remote:
        raise SystemExit('Permanent database unavailable; dashboard precompute skipped.')
    print(encode(publish_live_dashboard(workflow)))
    raise SystemExit(0)


def render_app_pages():
    st.markdown("## ▥ SPORTS :green[LAB]")
    if st.button("Refresh", key="dashboard_hard_refresh", help="Reload saved dashboard data without paid odds requests."):
        cache = getattr(workflow.store, "_read_cache", None)
        if isinstance(cache, dict):
            cache.clear()
        st.session_state.pop('_ui_board_poll_stamp', None)
        st.session_state.pop('_compare_saved_results_v3', None)
        st.session_state.pop('_dashboard_rollups', None)
        for cache_key in ('_ui_saved_quote_rows', '_ui_quote_revision', 'calculated_board',
                          '_prepared_full_backup', '_prepared_history_cache_backup', 'deep_history'):
            st.session_state.pop(cache_key, None)
    if st.session_state.get('sports_lab_page_buttons') in ('Saved','Fantasy') or st.session_state.get('sports_lab_page') in ('Saved','Fantasy'):
        st.session_state['sports_lab_page_buttons']='Plays'
        st.session_state['sports_lab_page']='Plays'
    app_page = (st.segmented_control("Navigation", ["Plays", "Combos", "Results", "Compare", "Settings"], default=st.session_state.get("sports_lab_page", "Plays"), key="sports_lab_page_buttons", label_visibility="collapsed", width="stretch") or "Plays")
    if app_page in ("Plays","Combos"):
        if app_page == "Plays" and ui_nba_schedule_empty(slate_day()) is True:
            st.info(NO_NBA_GAMES)
            return
        render_live_board_status(workflow.store,st,detailed=False)
    st.session_state["sports_lab_page"] = app_page
    if st.session_state.get("last_ui_page") != app_page:
        st.session_state.pop("selected_prop_card", None)
        for cache_key in ('calculated_board', '_prepared_full_backup',
                          '_prepared_history_cache_backup'):
            st.session_state.pop(cache_key, None)
        st.session_state["last_ui_page"] = app_page
    history_cache = st.session_state.get('deep_history')
    if isinstance(history_cache, dict) and len(history_cache) > 3:
        for history_key in list(history_cache)[:-3]:
            history_cache.pop(history_key, None)
    # A single placeholder clears the previous page before slow reads begin.
    # This runs at app scope; timed fragments never own or empty the page body.
    page_body=st.empty()
    with page_body.container():
        loading = st.empty()
        loading.caption("Opening " + app_page + "…")
        if app_page in ("Plays", "Settings"):
            render_saved_workspace(controls=False)
        if app_page=="Settings":
            board_settings=st.expander("Board & Quotas",expanded=False)
            diagnostic_settings=st.expander("Backups & Diagnostics",expanded=False)
            with board_settings:
                render_live_board_status(workflow.store,st,detailed=True)
                preparation_panel(workflow,st,[row for row in st.session_state.get('v4_rows',[]) if today_pregame(row.get('Start (UTC)'))])
            with st.expander("API Credit Dashboard",expanded=False):
                from api_credit_dashboard import render_api_credit_dashboard
                render_api_credit_dashboard(st,workflow_store,setting("THE_ODDS_API_KEY",""),
                    bool(setting("PRIZEPICKS_API_KEY","")),slate_day(),feed_request_cap(),SLATE_TIMEZONE)
            with st.expander("Historical connection diagnostics",expanded=False):
                st.caption("Optional sample test can consume up to four credits. Not a balance refresh.")
                from the_odds_api import render_probe as render_the_odds_api_probe
                render_the_odds_api_probe(st, workflow_store, setting("THE_ODDS_API_KEY", ""))
            with st.expander("Combo research history", expanded=False):
                if st.checkbox("Load combo research history", key="settings_load_combo_history"):
                    render_combo_hit_rates(workflow.store, st, research=True)
                    if st.checkbox('Load frozen cohort diagnostics (full history)',key='combo_frozen_diagnostics'):
                        render_combo_research_history(workflow, st)
            with st.expander("Grading audits", expanded=False):
                if st.checkbox("Load grading audits", key="settings_load_grading_audits"):
                    render_results_dashboard(workflow, st, audit_mode=True)
            with diagnostic_settings:
                render_saved_workspace(controls=True)
                render_workflow(workflow,st,[row for row in st.session_state.get('v4_rows',[]) if today_pregame(row.get('Start (UTC)'))],mode="settings")
        elif app_page=="Results":
            render_workflow(workflow,st,[],mode="results")
        elif app_page=="Compare":
            from model_comparison import render as render_model_comparison
            loading.empty()
            comparison_view = st.segmented_control('Comparison view', ['Standard', 'Goblin MORE'],
                                                   default='Standard', key='compare_goblin_view')
            if comparison_view == 'Goblin MORE':
                render_goblin_tracker(workflow, st)
            else:
                render_model_comparison(workflow, st)

        # Injury news remains available to model and eligibility checks; no live UI ticker.

        # ---------------- RESULTS AND PLAYER LINES ----------------
        board_allowed,board_note=combo_board_ready(workflow.store) if app_page in ('Plays','Combos') else (True,'')
        if board_allowed and app_page in ('Plays','Combos'):
            st.session_state['_ui_verified_board_day']=slate_day()
            shown_run=workflow.store.get('board_run',slate_day()) or {}
            shown_preparation=workflow.store.get('preparation','last') or {}
            st.session_state['_ui_displayed_board_revision']=(shown_run.get('board_scan_at'),
                shown_preparation.get('ready'),shown_preparation.get('total'))
        fantasy_plays = app_page == 'Plays' and is_fantasy_plays_view()
        if not board_allowed and app_page != 'Combos' and not fantasy_plays:
            st.info(board_note if board_note == NO_NBA_GAMES else 'Today’s picks are waiting for the complete board. '+board_note)
            st.caption('Saved plays and results remain available. Progress updates automatically; browsing does not download provider lines.')
        elif app_page == 'Combos':
            if 'unfinished' in board_note: st.caption(board_note)
            render_combos(workflow, st)
        elif app_page == "Plays":
            if "unfinished" in board_note: st.caption(board_note)
            ui_board("Plays")

        loading.empty()



@st.fragment(run_every=30)
def poll_saved_board_updates():
    """Poll live tabs only; throttle completed-board database checks."""
    if st.session_state.get('sports_lab_page','Plays') not in ('Plays','Combos'):
        return
    day=slate_day()
    previous_poll=st.session_state.get('_ui_board_poll_stamp')
    previous_token=st.session_state.get('_ui_polled_board_token')
    stamp=time.monotonic()
    if (previous_poll and previous_poll[0]==day and previous_token
            and previous_token[1]=='finished' and stamp-previous_poll[1]<300):
        return
    st.session_state['_ui_board_poll_stamp']=(day,stamp)
    store=workflow.store
    cache=getattr(store,'_read_cache',None)
    day=slate_day()
    if isinstance(cache,dict):
        for ns,key in (('board_run',day),('preparation','last')):
            cache.pop(('get',ns,key),None)
    run=store.get('board_run',day) or {}
    preparation=store.get('preparation','last') or {}
    token=(run.get('started_at'),run.get('stage'),run.get('finished_at'))
    previous=st.session_state.get('_ui_polled_board_token')
    st.session_state['_ui_polled_board_token']=token
    progress=(preparation.get('ready'),preparation.get('unavailable'),preparation.get('state'))
    previous_progress=st.session_state.get('_ui_polled_progress')
    st.session_state['_ui_polled_progress']=progress
    changed=previous is not None and token!=previous
    active_progress=run.get('stage') in ('importing','preparing') and previous_progress is not None and progress!=previous_progress
    # An existing verified page stays still during background preparation.
    # First-time imports may update progress; publish a finished board once.
    page=st.session_state.get('sports_lab_page','Plays')
    live_page=page in ('Plays','Combos')
    initial_progress=active_progress and live_page and st.session_state.get('_ui_verified_board_day')!=day
    publication=changed and run.get('stage')=='finished'
    if publication or initial_progress:
        if isinstance(cache,dict):
            namespaces={'board','coverage','health','combo_suggestions','combo_model','automation',
                        'board_run','board_download','preparation','combo'}
            for key in list(cache):
                if key[1] in namespaces or (key[1]=='forecast' and key[0] in
                        ('compact_forecast','coverage_forecast','research_forecast')):
                    cache.pop(key,None)
        st.session_state['_board_live_stage']=(run.get('stage'),run.get('finished_at'))
        revision=(run.get('board_scan_at'),preparation.get('ready'),preparation.get('total'))
        if initial_progress or (live_page and revision!=st.session_state.get('_ui_displayed_board_revision')):
            st.rerun()


@st.fragment(run_every=60)
def poll_live_injuries():
    from injury_news import LIVE_SNAPSHOT_KEY, read_live_posts

    page = st.session_state.get('sports_lab_page', 'Plays')
    if page != 'Plays' and not (page == 'Combos' and st.session_state.get('combo_mode') in (None, 'Suggestions')):
        return
    stamp = time.monotonic()
    last_poll = st.session_state.get('_ui_injury_poll_at')
    if last_poll is not None and stamp - last_poll < 55:
        return
    st.session_state['_ui_injury_poll_at'] = stamp
    store = workflow.store
    cache = getattr(store, '_read_cache', None)
    if isinstance(cache, dict):
        # Refresh the single small snapshot independently of board publication.
        cache.pop(('get', 'injury_news', LIVE_SNAPSHOT_KEY), None)
    statuses = board_live_injuries(st.session_state.get('v4_rows', []), read_live_posts(store), combo_clock())
    previous = st.session_state.get('_ui_live_injuries')
    st.session_state['_ui_live_injuries'] = statuses
    if previous is not None and previous != statuses:
        st.rerun()


render_app_pages()
poll_saved_board_updates()
poll_live_injuries()

# ================= END OF APP.PY =================


@st.fragment(run_every="4s" if st.session_state.get("_prepare_active") else None)
def _resume_preparation_fragment():
    if not st.session_state.get("_prepare_active") or st.session_state.get('sports_lab_page') != 'Settings':
        return
    board = workflow_store.get("board", "board") or {}
    if board.get("v4_rows") != st.session_state.get("v4_rows"):
        board = {field: st.session_state.get(field) for field in BOARD_FIELDS}
        workflow_store.put("board", "board", board)
    try:
        report = prepare_saved_board(workflow, board, budget_seconds=15, max_picks=5)
    except Exception as error:
        st.session_state['_prepare_active'] = False
        st.error(storage_failure_hint(error))
        st.info('Preparation paused. Existing forecasts remain saved; export a workspace backup before restarting.')
        return
    st.caption(f"Preparation: {report['ready']}/{report['total']} ready · "
               f"{report['pending']} queued · {report['unavailable']} unavailable")
    if report['state'] == 'complete':
        st.session_state['_prepare_active'] = False
        st.rerun()
    # The fragment polls itself every 4s while active. Avoid a full-script
    # rerun after each preparation batch; completion still refreshes once.

_resume_preparation_fragment()


@st.fragment(run_every="60s" if st.session_state.get("_audit_active") else None)
def _resume_grading_fragment():
    if not st.session_state.get('_audit_active') or st.session_state.get('sports_lab_page') != 'Results':
        return
    try:
        with st.spinner('Grading all completed games…'):
            report = run_grading_pass(workflow, time_budget=15,
                checked_ids=st.session_state.get('_audit_checked_ids', []),
                force_retry=st.session_state.get('_audit_force_retry', False))
            checked = st.session_state.get('_audit_checked_ids', [])
            st.session_state['_audit_checked_ids'] = list(dict.fromkeys(
                checked + report.get('grading', {}).get('checked_ids', [])))
    except Exception as error:
        st.session_state['_audit_active'] = False
        st.error('Grading paused: ' + type(error).__name__ + '. Saved grades are preserved; check app logs.')
        return
    if report['state'] == 'complete':
        st.session_state['_audit_active'] = False
        st.session_state.pop('_audit_checked_ids', None)
        st.session_state.pop('_audit_force_retry', None)
    if report['state'] == 'complete':
        st.rerun()

_resume_grading_fragment()





