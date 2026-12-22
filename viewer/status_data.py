"""Prepare the Status table once per version of the precomputed trends CSV."""

from functools import lru_cache
import logging
import os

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
    runs = runs.loc[known, list(_COLUMNS)]
    runs["dataset"] = runs["dataset"].fillna("N/A")

    products = set(runs["product"])
    missing = [p for p in _DEFAULT_PRODUCTS if p not in products]
    if missing:
        placeholders = pd.DataFrame({
            "product": missing, "dataset": "N/A", _GENERATOR: "unknown",
        })
        runs = pd.concat([runs, placeholders], ignore_index=True)

    # first() keeps the most recent non-null value of each metric, even
    # when the latest run did not report all of them.
    runs["run_time"] = pd.to_datetime(runs["run_time"], format="mixed", errors="coerce")
    runs = runs.sort_values("run_time", ascending=False)
    latest = runs.groupby(["product", "dataset", _GENERATOR], dropna=False).first()
    return latest.reset_index().rename(columns=_COLUMNS)


@lru_cache(maxsize=1)
def _read_summary(path, _version):
    # Keep only the grouped rows in this worker, not the full history.
    runs = pd.read_csv(
        path, usecols=lambda c: c == "job_id" or c in _COLUMNS, dtype={"job_id": str}
    )
    return _summarize(precompute_trends.filter_valid_cache_rows(runs))


def invalidate():
    """Force the next Status render in this worker to reread the trends CSV."""
    _read_summary.cache_clear()


def load_status(results_dir, agent):
    """Return the agent's Status rows. A missing CSV raises FileNotFoundError."""
    path = os.path.join(results_dir, "trends_cache.csv")
    try:
        stat = os.stat(path)
        summary = _read_summary(path, (stat.st_mtime_ns, stat.st_size))
    except FileNotFoundError:
        raise
    except (OSError, ValueError, TypeError, KeyError) as error:
        # A writer may still be updating the CSV. Never cache the fallback.
        logging.error("Error reading trends cache: %s", error)
        summary = _summarize(pd.DataFrame(columns=_COLUMNS))

    generators = summary[_GENERATOR]
    if agent == "Gemini":
        keep = generators.isin(["gemini_cli", "unknown", "N/A"])
        keep |= summary["Product"].isin(_DEFAULT_PRODUCTS)
    elif agent == "Claude":
        keep = generators.isin(["claude_code", "unknown", "N/A"])
    elif agent == "Codex":
        keep = generators == "codex_cli"
    elif agent == "Antigravity":
        keep = generators == "agy_cli"
    else:
        return summary.copy()
    return summary[keep].copy()
