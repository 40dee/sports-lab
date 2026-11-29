"""Free, chronological 2022-24 NBA season-start backtest; no PrizePicks or odds calls.

Uses public sportsdataverse GitHub Release player box-score CSVs (2022-23 through 2024-25). The proxy
line is each player's previous 15 appearances, never the target game.
V2 replay functions are imported from projection_v2; unavailable historical
Vegas/pace/position context is intentionally neutral rather than fabricated.
"""
from __future__ import annotations

import argparse
import sys
import hashlib
import math
from collections import defaultdict
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from projection_v2 import (
    ENGINE_VERSION, estimate_robust_minutes, shrunk_per_minute_rate,
    calibrated_hit_probability,
)

VARIANTS = (("baseline", 1.0, False), ("pts_only", .95, False),
            ("cap_only", 1.0, True), ("combined", .95, True))

SEASONS = ("2022-23", "2023-24", "2024-25")
STATS = ("PTS", "REB", "AST")
COLUMNS = ("PLAYER_ID", "GAME_ID", "GAME_DATE", "MIN", *STATS)
MC_RUNS = 10000
MC_VARIANT = "market_proxy_mc"
HYBRID_VARIANT = "hybrid"
EXPECTED_COUNTS = {"PTS": 70846, "REB": 70393, "AST": 70102}
EXPECTED_HASHES = ("3f7c28a526b1e77dd0dc5b328bbefdb2babcc2cc6745120b906f1a39ae828151", "cd8abb9512e9c5d208aaae501973659868a1c5510b3d6808f8607845ce8d3276", "b21624db301fb724a6aa4a13c96b26b0968ec2cf3c235b24e9c3cca65347ff88")
CACHE = Path(".cache/nba_backtest")


# Public, static GitHub Release CSVs: 2023 = 2022-23, etc.
# https://github.com/sportsdataverse/sportsdataverse-data/releases/tag/nba_stats_player_boxscores
CSV_URL = ("https://github.com/sportsdataverse/sportsdataverse-data/releases/download/"
           "nba_stats_player_boxscores/player_boxscores_{year}.csv")


def normalize_box_scores(raw: pd.DataFrame, season: str) -> pd.DataFrame:
    """Map common published box-score schemas; reject incomplete datasets."""
    frame = raw.copy()
    frame.columns = [str(c).strip().lower().replace(" ", "_").replace(".", "_")
                     for c in frame.columns]
    # Explicit source-to-model mapping; prefer canonical names when both exist.
    rename = {
        "game_date": "GAME_DATE", "game_id": "GAME_ID",
        "person_id": "PLAYER_ID", "minutes": "MIN", "points": "PTS",
        "rebounds_total": "REB", "assists": "AST", "season": "SEASON",
    }
    aliases = {
        "PLAYER_ID": ("player_id", "athlete_id", "playerid", "athleteid"),
        "GAME_ID": ("gameid", "event_id", "eventid"),
        "GAME_DATE": ("gamedate", "date", "game_datetime", "game_date_est",
                      "game_date_time", "game_date_time_utc", "game_date_time_est"),
        "MIN": ("min", "minutes_played", "mins", "min_played"),
        "PTS": ("pts", "points_scored"),
        "REB": ("reb", "rebounds", "total_rebounds"),
        "AST": ("ast",),
    }
    for target, options in aliases.items():
        if target not in rename.values() or not any(
            source in frame.columns and dest == target for source, dest in rename.items()
        ):
            match = next((col for col in options if col in frame.columns), None)
            if match is not None:
                rename[match] = target
    frame = frame.rename(columns=rename)
    frame = frame.loc[:, ~frame.columns.duplicated()]
    synthetic = "GAME_DATE" not in frame.columns
    if synthetic and "GAME_ID" in frame.columns:
        ids = pd.to_numeric(frame["GAME_ID"], errors="coerce")
        if ids.isna().any():
            raise ValueError(f"{season}: nonnumeric or missing GAME_ID; cannot infer order")
        # Rank distinct IDs, keeping all players in a game on the same synthetic day.
        ranks = ids.rank(method="dense").astype("int64") - 1
        # Spread ranks across a season-sized interval with distinct timestamps.
        # The replay uses exact timestamp cutoffs for synthetic rows below.
        frame["GAME_DATE"] = pd.Timestamp(f"{season[:4]}-10-01", tz="UTC") + pd.to_timedelta(ranks, unit="h")
        print(f"WARNING {season}: synthetic GAME_ID order; chronology unverified", flush=True)
    missing = set(COLUMNS) - set(frame.columns)
    if missing:
        raise ValueError(f"CSV for {season} missing required {sorted(missing)}; "
                         f"available columns: {sorted(frame.columns)}")
    out = frame[list(COLUMNS)].copy()
    # Only explicitly named player-stat closing lines; never use team spreads/totals.
    for stat in STATS:
        name = next((c for c in (f"{stat.lower()}_closing_line", f"closing_{stat.lower()}_line", f"{stat.lower()}_vegas_line") if c in frame.columns), None)
        out[f"{stat}_CLOSING"] = pd.to_numeric(frame[name], errors="coerce") if name else np.nan
    out["SEASON"] = season
    out["SYNTHETIC_DATE"] = synthetic
    out["GAME_DATE"] = pd.to_datetime(out["GAME_DATE"], utc=True, errors="coerce")
    # NBA box scores may encode minutes as MM:SS.
    def minutes_number(value):
        if isinstance(value, str) and ":" in value:
            try:
                mm, ss = value.split(":", 1)
                return float(mm) + float(ss) / 60
            except (ValueError, TypeError):
                return float("nan")
        return pd.to_numeric(value, errors="coerce")
    out["MIN"] = out["MIN"].map(minutes_number)
    for stat in STATS:
        out[stat] = pd.to_numeric(out[stat], errors="coerce")
    out["PLAYER_ID"] = out["PLAYER_ID"].astype(str)
    out["GAME_ID"] = out["GAME_ID"].astype(str)
    out = out.dropna(subset=["GAME_DATE", "MIN", *STATS])
    out = out[out["MIN"].between(.01, 70)]
    out = out.drop_duplicates(["PLAYER_ID", "GAME_ID"])
    if len(out) < 10000:
        raise RuntimeError(
            f"{season} contains only {len(out)} valid player-game rows; "
            "refusing to backtest season-level or incomplete data"
        )
    return out


def load_season(season: str, refresh: bool = False) -> pd.DataFrame:
    path = CACHE / f"player_boxscores_{season}.csv"
    if path.exists() and not refresh:
        raw = pd.read_csv(path, low_memory=False)
    else:
        year = int(season[:4]) + 1
        url = CSV_URL.format(year=year)
        print(f"Downloading public GitHub player box-score CSV: {season}", flush=True)
        try:
            raw = pd.read_csv(url, low_memory=False)
        except Exception as exc:
            raise RuntimeError(f"Failed to download {url}: {exc}") from exc
        if raw.empty:
            raise RuntimeError(f"Empty GitHub CSV for {season}")
        CACHE.mkdir(parents=True, exist_ok=True)
        raw.to_csv(path, index=False)
    return normalize_box_scores(raw, season)


def bayesian_probability(recent, anchor, line, rng):
    """Market-center proxy, not a posterior. Sample 10k independent outcomes."""
    from scipy.stats import poisson, nbinom
    values = np.asarray(recent, dtype=float)
    variance = float(np.var(values, ddof=1))
    if not np.isfinite(variance) or anchor <= 0:
        raise ValueError("Invalid anchor or variance")
    if anchor < 10:
        # NB matches historical overdispersion; Poisson cannot match arbitrary variance.
        if variance > anchor:
            size = anchor**2 / (variance-anchor)
            dist = nbinom(size, size/(size+anchor))
        else:
            dist = poisson(anchor)
        more = float(dist.sf(math.floor(line)))
        less = float(dist.cdf(math.ceil(line)-1))
        method = "negative-binomial" if variance > anchor else "poisson"
    else:
        sd = max(.5, math.sqrt(variance))
        # Rounded nonnegative normal counts; continuity correction handles pushes.
        more = .5 * math.erfc((math.floor(line)+.5-anchor)/(sd*math.sqrt(2)))
        less = .5 * math.erfc((anchor-math.ceil(line)+.5)/(sd*math.sqrt(2)))
        method = "rounded-normal"
    push = max(0.,1-more-less)
    # Multinomial counts are exactly equivalent to 10,000 independent draws
    # classified as over, under or push; no need to materialize 2 billion scores.
    counts = rng.multinomial(MC_RUNS, np.array([more,less,push])/ (more+less+push))
    settled = int(counts[0]+counts[1])
    if not settled or more+less <= 0:
        raise ValueError("No non-push probability")
    exact = more/(more+less)
    sampled = float(counts[0]/settled)
    # Do not let Monte Carlo noise choose a direction when the exact model is tied.
    direction = "MORE" if exact >= .5 else "LESS"
    return direction, sampled if direction=="MORE" else 1-sampled, exact, counts, method


def run(frame: pd.DataFrame) -> pd.DataFrame:
    # Only completed games earlier than the target calendar day can inform a pick.
    frame = frame.sort_values(["GAME_DATE", "GAME_ID"]).reset_index(drop=True)
    records = []
    rng = np.random.default_rng(42)
    for player, games in frame.groupby("PLAYER_ID", sort=False):
        games = games.sort_values(["GAME_DATE", "GAME_ID"]).reset_index(drop=True)
        for idx in range(15, len(games)):
            target = games.iloc[idx]
            cutoff = target["GAME_DATE"] if target["SYNTHETIC_DATE"] else target["GAME_DATE"].normalize()
            history = games.iloc[:idx]
            history = history[history["GAME_DATE"] < cutoff].sort_values("GAME_DATE", ascending=False)
            if len(history) < 15:
                continue
            recent = history.head(15)
            current = history[history["SEASON"].eq(target["SEASON"])]
            if len(current) < 3:
                continue
            # The replay V2 robust minutes model uses recency and outlier clipping.
            minutes, _ = estimate_robust_minutes(current, None, None)
            for stat in STATS:
                proxy_line = float(recent[stat].mean())
                closing = target.get(f"{stat}_CLOSING", np.nan)
                has_closing = bool(pd.notna(closing) and math.isfinite(float(closing)) and float(closing)>0)
                line = float(closing) if has_closing else proxy_line
                if line <= 0:
                    continue
                try:
                    rate, _ = shrunk_per_minute_rate(
                        history, current, stat, target["SEASON"], cutoff
                    )
                    base_projection = minutes * rate  # Neutral historical context.
                    actual = float(target[stat])
                    if abs(actual-line)>=1e-9:
                        direction, probability, exact, counts, method = bayesian_probability(recent[stat], line, line, rng)
                        records.append(dict(variant=MC_VARIANT,game_id=target["GAME_ID"],season=target["SEASON"],
                            player=player,date=target["GAME_DATE"].isoformat(),synthetic_date=bool(target["SYNTHETIC_DATE"]),
                            stat=stat,line=line,projection=line,actual=actual,direction=direction,probability=probability,
                            win=int(actual>line if direction=="MORE" else actual<line),probability_method=method,
                            anchor_source="closing" if has_closing else "rolling15",exact_more=exact,
                            mc_more=int(counts[0]),mc_less=int(counts[1]),mc_push=int(counts[2])))
                    for variant, multiplier, cap in VARIANTS:
                        projection = base_projection * (multiplier if stat == 'PTS' else 1.0)
                        if not math.isfinite(projection) or abs(projection-line) < 1e-9:
                            continue
                        direction = "MORE" if projection > line else "LESS"
                        actual = float(target[stat])
                        if abs(actual-line) < 1e-9:
                            continue  # Push: not a binary event.
                        probability, method = calibrated_hit_probability(
                            recent[stat].tolist(), projection, line, direction, [stat]
                        )
                        if probability is None or not math.isfinite(probability):
                            continue
                        if cap and probability > .65:
                            probability = .60  # Exact production penalty, not a hard ceiling.
                        win = int(actual > line if direction == "MORE" else actual < line)
                        records.append({
                            "variant": variant, "game_id": target["GAME_ID"],
                            "season": target["SEASON"], "player": player,
                            "date": target["GAME_DATE"].isoformat(),
                            "synthetic_date": bool(target["SYNTHETIC_DATE"]),
                            "stat": stat, "line": line, "projection": projection,
                            "actual": actual, "direction": direction,
                            "probability": probability, "win": win,
                            "probability_method": method,
                            "anchor_source": "closing" if has_closing else "rolling15",
                        })
                except (ValueError, KeyError, TypeError, OverflowError, ZeroDivisionError):
                    continue
    return pd.DataFrame(records)


def report(results: pd.DataFrame) -> None:
    if results.empty:
        raise RuntimeError("No gradeable picks: check dataset and sample requirements")
    print(f"\nV2 ENGINE: {ENGINE_VERSION}")
    print("Proxy: preceding 15 games; no historical PrizePicks lines")
    if results.synthetic_date.any():
        print("WARNING: synthetic GAME_ID ordering; true chronology and baseline equivalence unverified.")
    print("Historical game context: neutral (no reconstructed Vegas/pace/matchup)")
    print("Note: V2 replay minutes differ from the new live app.py minutes shrinkage.")
    print(f"Samples: {len(results):,}")
    print(f"Accuracy: {results.win.mean():.4%}")
    print(f"Brier score: {np.mean((results.probability-results.win)**2):.6f}")
    print("\nBY STAT")
    for stat, group in results.groupby("stat"):
        print(f"{stat:4s} n={len(group):7,d} accuracy={group.win.mean():.4%} brier={np.mean((group.probability-group.win)**2):.6f}")
    print("\nBY SEASON")
    for season, group in results.groupby("season"):
        print(f"{season} n={len(group):7,d} accuracy={group.win.mean():.4%} brier={np.mean((group.probability-group.win)**2):.6f}")
    print("\nCALIBRATION TABLE (forecast confidence vs actual hit rate)")
    bins = [(0, .50), (.50, .55), (.55, .60), (.60, .65), (.65, .70),
            (.70, .75), (.75, .80), (.80, .90), (.90, 1.000001)]
    print(f"{'Bin':>13} {'N':>9} {'Mean P':>10} {'Hit rate':>10} {'Brier':>10}")
    for lo, hi in bins:
        group = results[(results.probability >= lo) & (results.probability < hi)]
        if len(group):
            brier = np.mean((group.probability-group.win)**2)
            print(f"{lo:.0%}-{min(hi,1):.0%} {len(group):9,d} {group.probability.mean():10.3%} {group.win.mean():10.3%} {brier:10.5f}")
    print("\nCAUTION: Proxy-line accuracy is not evidence of profitable real-market picks.")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--refresh", action="store_true", help="Refetch free logs instead of using CSV cache")
    args = parser.parse_args()
    frames = [load_season(s, refresh=args.refresh) for s in SEASONS]
    all_games = pd.concat(frames, ignore_index=True)
    print(f"Loaded {len(all_games):,} player-game rows", flush=True)
    for season, frame in zip(SEASONS, frames):
        print(f'{season} rows={len(frame)} sha256={hashlib.sha256(frame.to_csv(index=False).encode()).hexdigest()}')
    if tuple(hashlib.sha256(f.to_csv(index=False).encode()).hexdigest() for f in frames) != EXPECTED_HASHES:
        raise RuntimeError("Historical input hashes differ from reference run; exact replay not verified")
    results = run(all_games)
    keys = ['season', 'player', 'game_id', 'stat']
    common = results.groupby(keys)['variant'].nunique().reset_index(name='variants')
    paired = results.merge(common[common.variants == len(VARIANTS)+1][keys], on=keys)
    for variant, _, _ in VARIANTS:
        print(f'\\n=== {variant} (all eligible) ===')
        report(results[results.variant == variant])
        print(f'\\n=== {variant} (matched cohort) ===')
        report(paired[paired.variant == variant])
    print("\\n=== Market proxy Monte Carlo (matched cohort) ===")
    mc=paired[paired.variant==MC_VARIANT]
    report(mc)
    for source, group in mc.groupby("anchor_source"):
        print(f"Anchor {source}: n={len(group)} accuracy={group.win.mean():.4%} brier={np.mean((group.probability-group.win)**2):.6f}")
    print("User supplied reference: accuracy=56.35%, Brier=0.244 (cohort equivalence not assumed)")
    print("Same-line anchor experiment cannot establish moved-line variance edge or real-market profitability.")
    analytical = paired[paired.variant == "combined"]
    hybrid = pd.concat([analytical[analytical.stat.isin(["PTS", "REB"])],
                        mc[mc.stat.eq("AST")]], ignore_index=True).copy()
    if hybrid.duplicated(keys).any() or hybrid.groupby("stat").size().to_dict() != EXPECTED_COUNTS:
        raise RuntimeError("Hybrid cohort differs from reference counts or contains duplicates")
    if set(map(tuple, hybrid[keys].to_numpy())) != set(map(tuple, analytical[keys].to_numpy())):
        raise RuntimeError("Hybrid and analytical sample identities differ")
    hybrid["source_variant"] = hybrid["variant"]
    hybrid["variant"] = HYBRID_VARIANT
    print("\n=== Hybrid (matched cohort) ===")
    report(hybrid)
    accuracy = float(hybrid.win.mean())
    print(f"Hybrid wins={int(hybrid.win.sum())}/{len(hybrid)}")
    print(f"Hybrid accuracy delta vs combined: {(accuracy-analytical.win.mean())*100:+.6f} pp")
    print(f"Hybrid target 56.80% (unrounded): {'MET' if accuracy >= .568 else 'NOT MET'}")
    print("Retrospective model selection; independent holdout validation required.")
    pd.concat([results, hybrid], ignore_index=True).to_csv('backtest_results.csv', index=False)


if __name__ == "__main__":
    main()
