"""Prepare the Status table once per version of the precomputed trends CSV."""

from functools import lru_cache
import logging
import os
import time

import pandas as pd

import precompute_trends


_DEFAULT_PRODUCTS = (
    "spanner", "bigtable", "alloydb", "memorystore", "dms", "datastream",
)
_GENERATOR = "model_config.generator"
_COLUMNS = {
    "product": "Product",
    "dataset": "Dataset",
    _GENERATOR: _GENERATOR,
    "ai_score": "AI Score",
    "trajectory": "Trajectory Matcher",
    "goal_completion": "Goal Completion",
    "turn_count": "Turn Count",
    "executable": "Executable",
    "tokens": "Token Consumption",
    "latency": "End-to-End Latency",
    "run_time": "Run Time",
}


def _summarize(runs):
    # Older caches lack some of these columns. Keep the original defaults.
    defaults = {
        "dataset": "N/A",
        _GENERATOR: "unknown",
        "ai_score": None,
        "goal_completion": None,
    }
    for name, default in defaults.items():
        if name not in runs:
            runs[name] = default

    known = runs["product"].notna() & (runs["product"] != "unknown")
    columns = list(_COLUMNS)
    if "ai_attempts" in runs:
        columns.append("ai_attempts")
    runs = runs.loc[known, columns]
    runs["dataset"] = runs["dataset"].fillna("N/A")

    products = set(runs["product"])
    missing = [p for p in _DEFAULT_PRODUCTS if p not in products]
    if missing:
        placeholders = pd.DataFrame({
            "product": missing, "dataset": "N/A", _GENERATOR: "unknown",
        })
        runs = pd.concat([runs, placeholders], ignore_index=True)

    # first() keeps the latest non-null value of each metric, even when
    # the latest run did not report all of them.
    runs["run_time"] = pd.to_datetime(runs["run_time"], format="mixed", errors="coerce")
    runs = runs.sort_values("run_time", ascending=False)
    grouped = runs.groupby(["product", "dataset", _GENERATOR], dropna=False)
    latest = grouped.first()
    if "ai_attempts" in runs:
        # Runs with an attempt count can publish metrics before the AI score.
        # A blank on the newest such run is pending, not the previous score.
        newest = grouped[["ai_attempts", "ai_score"]].first(skipna=False)
        pending = newest["ai_attempts"].notna() & newest["ai_score"].isna()
        latest.loc[pending, "ai_score"] = None
        del latest["ai_attempts"]
    return latest.reset_index().rename(columns=_COLUMNS)


@lru_cache(maxsize=1)
def _read_summary(path, _version):
    # A Refresh during a slow read must invalidate that read too.
    started_at = time.time()
    runs = pd.read_csv(
        path,
        usecols=lambda c: c in ("job_id", "ai_attempts") or c in _COLUMNS,
        dtype={"job_id": str},
    )
    return started_at, _summarize(precompute_trends.filter_valid_cache_rows(runs))


def invalidate() -> float:
    """Drop this worker's summary and return the Refresh time for other workers."""
    _read_summary.cache_clear()
    return time.time()


def load_status(results_dir, *, refreshed_at=0.0) -> pd.DataFrame:
    """Return grouped rows across agents. A missing CSV raises FileNotFoundError."""
    requested_at = time.time()
    path = os.path.join(results_dir, "trends_cache.csv")
    try:
        stat = os.stat(path)
        version = stat.st_mtime_ns, stat.st_size
        started_at, groups = _read_summary(path, version)
        # A different worker may have handled Refresh. Keep the timestamp out
        # of the cache key so all browsers share the new summary once loaded.
        # Ignore invalid browser state, especially future timestamps that
        # would force another CSV read on every render.
        if isinstance(refreshed_at, (int, float)) and started_at < refreshed_at <= requested_at:
            _read_summary.cache_clear()
            _, groups = _read_summary(path, version)
        return groups.copy()
    except FileNotFoundError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        # A writer may still be updating the CSV. Never cache the fallback.
        logging.error("Error reading trends cache: %s", error)
        return _summarize(pd.DataFrame(columns=_COLUMNS))


def for_agent(groups, agent):
    """Filter Status rows without changing the indexes used for row shading."""
    generators = groups[_GENERATOR]
    if agent == "Gemini":
        keep = generators.isin(["gemini_cli", "unknown", "N/A"])
        keep |= groups["Product"].isin(_DEFAULT_PRODUCTS)
    elif agent == "Claude":
        keep = generators.isin(["claude_code", "unknown", "N/A"])
    elif agent == "Codex":
        keep = generators == "codex_cli"
    elif agent == "Antigravity":
        keep = generators == "agy_cli"
    else:
        return groups
    return groups[keep]
