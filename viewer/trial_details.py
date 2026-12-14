"""The result of each trial of a scenario, for the Stability tab.

A multi-trial agent run labels each row of scores.csv with `prompt_id`, which
is the scenario id, and with `trial_index`. This module reads the
goal_completion row and the errors of each trial. It has no Mesop code.
"""

import functools
import logging
import os
from typing import Any, Optional

import pandas as pd

SCORES_FILE = "scores.csv"
# The scorer that decides if a trial passes.
PASS_METRIC = "goal_completion"
# scores.csv has no trial results without these columns.
_REQUIRED_COLUMNS = {"id", "prompt_id", "trial_index", "comparator"}
# The columns that this module reads. scores.csv has more columns.
_COLUMNS = _REQUIRED_COLUMNS | {
    "score", "comparison_logs", "comparison_error", "generated_error"}
# The goal_completion scorer starts the line of each goal with one of these
# tags. The value tells if the goal is met.
_GOAL_TAGS = {"[MET] ": True, "[UNMET] ": False}
_SUMMARY_TAG = "Summary: "
# The scorer puts this text between a goal and the reasoning of the judge.
_REASONING_SEPARATOR = " — "


def _text(value: Any) -> str:
    """Returns a cell as text, or an empty string for an empty cell."""
    if value is None or (not isinstance(value, str) and pd.isna(value)):
        return ""
    return str(value).strip()


def _number(value: Any) -> Optional[float]:
    """Returns a cell as a float, or None if it is empty or not a number."""
    number = pd.to_numeric(_text(value), errors="coerce")
    return None if pd.isna(number) else float(number)


def parse_judge_log(log: Any) -> tuple[list[dict], str]:
    """Returns the goals and the summary from a goal_completion log.

    The scorer writes one line for each success criterion or sub-goal:
    `[MET] <goal> — <reasoning>` or `[UNMET] <goal> — <reasoning>`. The last
    line can be `Summary: <text>`. A line without a tag continues the line
    before it. The first line, with the count of met goals, is not used.

    Each returned goal has the keys `met`, `goal`, and `reasoning`.
    """
    goals: list[dict] = []
    summary = ""
    in_summary = False
    for line in _text(log).splitlines():
        tag = next((t for t in _GOAL_TAGS if line.startswith(t)), None)
        if tag:
            goal, _, reasoning = line[len(tag):].partition(
                _REASONING_SEPARATOR)
            goals.append({"met": _GOAL_TAGS[tag], "goal": goal.strip(),
                          "reasoning": reasoning.strip()})
            in_summary = False
        elif line.startswith(_SUMMARY_TAG):
            summary = line[len(_SUMMARY_TAG):].strip()
            in_summary = True
        elif in_summary:
            summary = f"{summary} {line.strip()}".strip()
        elif goals:
            goals[-1]["reasoning"] = (
                f"{goals[-1]['reasoning']} {line.strip()}".strip())
    return goals, summary


def _trial(eval_rows: pd.DataFrame, trial_index: int) -> dict:
    """Returns the result of one trial from its rows of scores.csv."""
    goal_rows = eval_rows[eval_rows["comparator"] == PASS_METRIC]
    goal_row = goal_rows.iloc[0] if len(goal_rows) else {}
    log = _text(goal_row.get("comparison_logs"))
    goals, summary = parse_judge_log(log)
    # `generated_error` has the error of the agent or of the simulated user.
    # Each row of a trial has the same value.
    run_errors = [
        _text(value) for value in eval_rows.get("generated_error", [])]
    run_error = next((e for e in run_errors if e), "")
    scorer_error = _text(goal_row.get("comparison_error"))
    # The job does not count a trial with an error as scored, also if the
    # judge gave it a score. Give the same result as run_stats.csv.
    has_error = bool(run_error or scorer_error)
    return {
        "eval_id": _text(eval_rows["id"].iloc[0]),
        "trial_index": trial_index,
        "score": None if has_error else _number(goal_row.get("score")),
        "has_goal_row": len(goal_rows) > 0,
        "goals": goals,
        "summary": summary,
        "raw_log": "" if goals or summary else log,
        "run_error": run_error,
        "scorer_error": scorer_error,
    }


def load_trials(results_dir: str) -> dict[str, list[dict]]:
    """Returns the trials of each scenario from scores.csv, by scenario id.

    The trials of a scenario are in the order of `trial_index`. Each trial
    has these keys:

    - `eval_id`: the id of the trial, `<scenario>_trial_<k>`.
    - `trial_index`: the number of the trial. The first trial is 0.
    - `score`: the goal_completion score, or None for an unscored trial. A
      trial with an error is unscored, as in run_stats.csv.
    - `has_goal_row`: False if the trial has no goal_completion row, which
      is the result of a job without that scorer. The score is then None,
      but the job counts the trial as scored if it has no error.
    - `goals`, `summary`: the result of `parse_judge_log`.
    - `raw_log`: the full log of the scorer if it has no goals and no
      summary, such as "No eval result context passed.". If not, an empty
      string.
    - `run_error`: the error of the agent or of the simulated user, or an
      empty string.
    - `scorer_error`: the error of the goal_completion scorer, or an empty
      string.

    The result is empty for a run without trial labels in scores.csv. The
    result comes from a cache, so do not change it.
    """
    path = os.path.join(results_dir, SCORES_FILE)
    try:
        return _read_trials(path, os.stat(path).st_mtime_ns)
    except FileNotFoundError:
        return {}
    except Exception as e:
        logging.warning("Could not read %s: %s", path, e)
        return {}


# The Stability tab calls load_trials at each render with an open row. The
# cache reads a file again only after the file changes. It does not keep the
# result of a read that failed.
@functools.lru_cache(maxsize=8)
def _read_trials(path: str, mtime_ns: int) -> dict[str, list[dict]]:
    """Reads the trials from the scores.csv at `path`.

    `mtime_ns` is the change time of the file. It is a part of the cache key.
    """
    # Read the ids as text, as run_stats does. Without a text type, pandas
    # reads the id "001" as the number 1.
    scores = pd.read_csv(
        path, usecols=lambda column: column in _COLUMNS,
        dtype={"prompt_id": str, "id": str})
    if not _REQUIRED_COLUMNS <= set(scores.columns):
        return {}

    scores = scores.assign(
        trial_index=pd.to_numeric(scores["trial_index"], errors="coerce"))
    scores = scores[
        scores["prompt_id"].notna() & scores["trial_index"].notna()]
    trials: dict[str, list[dict]] = {}
    for (scenario_id, trial_index), eval_rows in scores.groupby(
            ["prompt_id", "trial_index"], sort=True):
        trials.setdefault(str(scenario_id), []).append(
            _trial(eval_rows, int(trial_index)))
    return trials
