import ast
import json
from pathlib import Path
import sqlite3
from types import SimpleNamespace

import pandas as pd

from line_edges import saved_quotes


def test_pacific_day_quote_read_filters_before_network_transfer():
    app = ast.parse(Path("app.py").read_text())
    store_class = next(node for node in app.body if isinstance(node, ast.ClassDef) and node.name == "Store")
    method = next(node for node in store_class.body if isinstance(node, ast.FunctionDef)
                  and node.name == "saved_quote_records_for_day")
    env = {"pd": pd, "SLATE_TIMEZONE": "America/Los_Angeles", "json": json}
    exec(compile(ast.Module(body=[method], type_ignores=[]), "app.py", "exec"), env)
    database = sqlite3.connect(":memory:")
    database.execute("CREATE TABLE sports_records (namespace TEXT, key TEXT, payload TEXT)")
    timestamps = [
        "2026-12-16T07:59:59+00:00",
        *["2026-12-16T00:00:00-08:00"] * 13,
        "2026-12-17T07:59:59Z",
        "2026-12-17T08:00:00+00:00",
    ]
    for index, timestamp in enumerate(timestamps):
        payload = {"fetched_at": timestamp, "event": {"id": str(index), "home_team": "A",
                   "away_team": "B", "commence_time": "2026-12-17T01:00:00Z"}}
        database.execute("INSERT INTO sports_records VALUES (?, ?, ?)",
                         ("source", f"the_odds_api_game_v2:{index:03d}", json.dumps(payload)))
    page_sizes = []

    def query(sql, args, fetch):
        rows = database.execute(sql, args).fetchall()
        page_sizes.append(len(rows))
        return rows

    store = SimpleNamespace(query=query, remote=True, endpoint="libsql")
    store.saved_quote_records_for_day = env[method.name].__get__(store)
    quotes, captures = saved_quotes(store, "2026-12-16")
    assert quotes == []
    assert captures == ["2026-12-16T00:00:00-08:00", "2026-12-17T07:59:59+00:00"]
    assert page_sizes == [12, 2]
