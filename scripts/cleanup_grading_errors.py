"""Explicit database-only cleanup; no provider calls or forecast rewrites."""
import ast
from pathlib import Path
import sys
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from collections import Counter
source = Path("app.py").read_text()
nodes = []
for node in ast.parse(source).body:
    if isinstance(node, ast.If) and "'--rebuild-compact-fantasy'" in (ast.get_source_segment(source, node.test) or ""):
        break
    nodes.append(node)
env = {"__name__": "grading_cleanup", "__file__": "app.py"}
exec(compile(ast.Module(body=nodes, type_ignores=[]), "app.py", "exec"), env)
store = env["workflow_store"]
pd = env["pd"]
now = pd.Timestamp.now(tz="UTC")
counts = Counter()
ids = {
    "6275a6fc6db6ba1cf236fcc2a8173a792dbb302af0bd798b44b64081839c0e8f",
    "9a5aac071eb4640d313a5677d064eac7ac442452dbb898f000f51733a1823bf1",
    "fad89301fd768e45c3c768a9e421c308c24c8c6eb634ffa69de64cc6484ec88e",
}
forecasts = dict(env["saved_forecast_records"](store))
for key in sorted(ids):
    frozen = forecasts.get(key)
    if not frozen:
        counts["invalid_missing_forecast"] += 1
        continue
    if store.get("grade", key):
        counts["invalid_already_graded"] += 1
        continue
    direction = (frozen.get("result") or {}).get("direction")
    if direction in ("MORE", "LESS"):
        counts["invalid_now_valid"] += 1
        continue
    prior = store.get("audit_error", key) or {}
    if prior.get("reason") != "Forecast has no valid MORE/LESS direction":
        counts["invalid_reason_changed"] += 1
        continue
    store.put("grade", key, {"status": "EXCLUDED", "outcome": "PASS", "actual": None,
        "graded_at": now.isoformat(), "event_id": str(frozen.get("event_id", "")),
        "note": "Invalid frozen direction; excluded without reconstructing a postgame prediction."}, immutable=True)
    store.put("audit_error", key, dict(prior, resolved=True, resolved_at=now.isoformat(),
        resolution="invalid_direction_pass"))
    counts["invalid_excluded_pass"] += 1
for key, record in store.items("audit_error"):
    if record.get("resolved") or store.get("grade", key):
        counts["resolved"] += 1
        continue
    if record.get("deferred_permanently"):
        counts["already_permanent"] += 1
        continue
    stamp = pd.to_datetime(record.get("first_seen") or record.get("last_attempt"), utc=True, errors="coerce")
    if pd.isna(stamp):
        counts["unknown_age"] += 1
        continue
    if now - stamp > pd.Timedelta(hours=48):
        store.put("audit_error", key, dict(record, deferred_permanently=True, retry_after=None,
            cleanup_at=now.isoformat(), cleanup_reason="unresolved_error_older_than_48_hours"))
        counts["newly_permanent"] += 1
    else:
        counts["recent_retryable"] += 1
checkpoint, _, target = env["shadow_checkpoint"](store, audit=False)
print("DATABASE_CLEANUP", env["encode"](dict(counts)), flush=True)
print("GHOST_COHORT", env["encode"]({"version": env["SHADOW_VERSION"], "start": str(env["SHADOW_START"]),
    "started": bool(now >= env["SHADOW_START"]), "target": target, "checkpoint": checkpoint,
    "saved": sum(v.get("version") == env["SHADOW_VERSION"] for _, v in store.items("shadow_hybrid"))}), flush=True)
