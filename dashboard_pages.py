"""Read-only dashboard pagination and rollups for bounded cohorts."""
from collections import defaultdict
import math


PAGE_SIZE = 50


def page_number(st, count, key, label='Page'):
    pages = max(1, math.ceil(count / PAGE_SIZE))
    if pages == 1:
        return 1
    if st.session_state.get(key, 1) > pages:
        st.session_state.pop(key, None)
    return int(st.number_input(label, min_value=1, max_value=pages, value=1, step=1, key=key))


def paginated(cohorts, start, matches, *, count_all=True):
    """Keep only the requested page while counting all matching records."""
    count = 0
    rows = []
    for cohort in cohorts:
        for row in cohort:
            if matches(row):
                if start <= count < start + PAGE_SIZE:
                    rows.append(row)
                count += 1
                if not count_all and len(rows) == PAGE_SIZE:
                    return rows, count
    return rows, count


def merge_counts(parts, label, additive):
    groups = defaultdict(lambda: dict.fromkeys(additive, 0))
    for part in parts:
        for row in part:
            group = groups[row[label]]
            for field in additive:
                group[field] += row[field]
    return [{label: key, **counts} for key, counts in groups.items()]


def weighted_average(parts, value, weight):
    samples = [(part[value], part[weight]) for part in parts if part[weight] and part[value] is not None]
    total = sum(n for _, n in samples)
    return sum(v * n for v, n in samples) / total if total else None


def cached_rollup(st, view, scope, load):
    """Retain small summaries only, with at most three per view and session."""
    import time

    cache = st.session_state.setdefault('_dashboard_rollups', {}).setdefault(view, {})
    saved = cache.pop(scope, None)
    if saved and time.monotonic() - saved[0] < 120:
        cache[scope] = saved
        return saved[1]
    result = load()
    cache[scope] = (time.monotonic(), result)
    while len(cache) > 3:
        del cache[next(iter(cache))]
    return result
