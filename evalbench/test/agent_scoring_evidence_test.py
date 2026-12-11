"""Regression tests for preserving agent execution and scoring evidence."""
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from evaluator.agentevaluator import AgentEvaluator
from reporting.analyzer import analyze_result
from reporting.runstats import compute_run_stats
from scorers import score as scoring_module
from scorers.comparator import Comparator
from scorers.turncount import TurnCount


def finalize_with(config, existing_scores=(), *,
                  omit_scorers=False, scenario=None):
    ev = AgentEvaluator.__new__(AgentEvaluator)
    ev.config = {"orchestrator": "agent"}
    if not omit_scorers:
        ev.config["scorers"] = config
    ev.generator = SimpleNamespace(fake_home=None)
    result = SimpleNamespace(
        agent_results=[], scoring_results=list(existing_scores)
    )
    completed = subprocess.CompletedProcess(
        args=["offline"], returncode=0, stdout="done:B", stderr=""
    )
    if scenario is None:
        scenario = {
            "id": "B", "starting_prompt": "B",
            "expected_trajectory": [],
        }
    ev._finalize_scenario(
        scenario=scenario,
        last_result=completed,
        conversation_history=[{"user": "B", "agent": "done:B"}],
        accumulated_tools=[], accumulated_skills=[],
        eval_result=result, job_id="EDGE_CANDIDATE", metadata={},
        generated_error=None,
    )
    assert len(result.agent_results) == 1
    assert result.agent_results[0]["eval_id"] == scenario["id"]
    return result


def test_named_scorer_ctor_error_uses_public_name():
    config = {"turns_slot": {"type": "turn_count", "scorer_name": "custom_turns"}}
    normal = finalize_with(config)
    assert [r["comparator"] for r in normal.scoring_results] == ["custom_turns"]
    with mock.patch.object(TurnCount, "__init__", side_effect=RuntimeError("NAMED_CTOR_FAIL")):
        failed = finalize_with(config)
    assert len(failed.scoring_results) == 1
    row = failed.scoring_results[0]
    assert row["comparator"] == "custom_turns", row
    assert row["score"] == 0
    assert "NAMED_CTOR_FAIL" in str(row.get("comparison_error"))
    assert not failed.agent_results[0].get("scoring_error")


def test_fallback_does_not_publish_partial_or_erase_sibling_scores():
    existing = {
        "id": "A", "comparator": "trajectory_matcher", "score": 100,
        "comparison_error": None,
    }

    def publish_then_throw(work):
        work.scoring_results.append({
            "id": "B", "comparator": "trajectory_matcher", "score": 100,
            "comparison_error": None,
        })
        raise RuntimeError("POST_PUBLICATION_DISPATCH_CRASH")

    with mock.patch(
        "evaluator.agentevaluator.AgentScoreWork.run", new=publish_then_throw
    ):
        result = finalize_with(
            {"trajectory_matcher": {}}, existing_scores=[existing]
        )
    # Keep A intact and reject the partial success for B. A single B row is
    # now required for execution accounting, but it must be explicitly unscored.
    assert result.scoring_results[0] == existing, result.scoring_results
    assert len(result.scoring_results) == 2, result.scoring_results
    b_row = result.scoring_results[1]
    assert b_row["id"] == "B" and b_row["comparator"] == "trajectory_matcher"
    assert b_row["score"] == 0 and b_row.get("generated_error") is None
    assert "POST_PUBLICATION_DISPATCH_CRASH" in b_row["comparison_error"]
    assert "POST_PUBLICATION_DISPATCH_CRASH" in result.agent_results[0].get("scoring_error", "")


@pytest.mark.parametrize("experiment", [
    pytest.param({}, id="missing"),
    pytest.param({"scorers": None}, id="null"),
    pytest.param({"scorers": ["turn_count"]}, id="list"),
    pytest.param({"scorers": "turn_count"}, id="string"),
    pytest.param({"scorers": 1}, id="integer"),
    pytest.param({"scorers": False}, id="boolean"),
    pytest.param({"scorers": {}}, id="empty"),
])
def test_missing_or_invalid_scorers_preserves_execution(experiment):
    result = finalize_with(
        experiment.get("scorers"),
        omit_scorers="scorers" not in experiment,
    )

    record = result.agent_results[0]
    assert record["returncode"] == 0
    assert record["stdout"] == "done:B"
    assert record["generated_error"] is None
    assert "scoring_error" not in record
    assert result.scoring_results == []


@pytest.mark.parametrize("experiment", [
    pytest.param({}, id="missing"),
    pytest.param({"scorers": None}, id="null"),
    pytest.param({"scorers": ["turn_count"]}, id="list"),
    pytest.param({"scorers": "turn_count"}, id="string"),
    pytest.param({"scorers": 1}, id="integer"),
    pytest.param({"scorers": False}, id="boolean"),
    pytest.param({"scorers": {}}, id="empty"),
])
def test_fallback_without_scorer_mapping_preserves_execution(experiment):
    existing = {
        "id": "A", "comparator": "trajectory_matcher",
        "score": 100, "comparison_error": None,
    }

    def publish_then_throw(work):
        work.scoring_results.append({
            "id": "B", "comparator": "trajectory_matcher",
            "score": 100, "comparison_error": None,
        })
        raise RuntimeError("DISPATCH_WITHOUT_SCORER_MAPPING")

    with mock.patch(
        "evaluator.agentevaluator.AgentScoreWork.run",
        new=publish_then_throw,
    ):
        result = finalize_with(
            experiment.get("scorers"),
            existing_scores=[existing],
            omit_scorers="scorers" not in experiment,
        )

    record = result.agent_results[0]
    assert record["returncode"] == 0
    assert record["stdout"] == "done:B"
    assert record["generated_error"] is None
    assert "DISPATCH_WITHOUT_SCORER_MAPPING" in record["scoring_error"]
    assert result.scoring_results == [existing]


class OfflineGoalCompletion(Comparator):
    """Deterministic pass metric without external model calls."""

    def __init__(self, value):
        super().__init__({})
        self.name = "goal_completion"
        self.value = value

    def compare(self, *args, **kwargs):
        return self.value, None


@pytest.mark.parametrize("failure", ["constructor", "dispatch"])
def test_multitrial_scoring_failure_accounting(failure):
    scorers = {"goal_completion": {}, "trajectory_matcher": {}}
    config = {"orchestrator": "agent", "scorers": scorers}

    native_constructor = scoring_module.get_scorer_instance
    native_compare = scoring_module.compare

    def constructor(name, cfg, experiment, item, models):
        if name != "goal_completion":
            return native_constructor(
                name, cfg, experiment, item, models
            )
        if failure == "constructor" and item["id"] == "B_trial_1":
            raise RuntimeError("MULTITRIAL_CTOR_FAIL")
        value = 0 if item["id"] == "B_trial_2" else 100
        return [OfflineGoalCompletion(value)]

    def compare_then_fail(**kwargs):
        native_compare(**kwargs)
        if (failure == "dispatch"
                and kwargs["eval_output_item"]["id"] == "B_trial_1"):
            raise RuntimeError("MULTITRIAL_DISPATCH_FAIL")

    records = []
    rows = []

    with mock.patch.object(
        scoring_module, "get_scorer_instance", side_effect=constructor
    ):
        with mock.patch.object(
            scoring_module, "compare", side_effect=compare_then_fail
        ):
            for trial in range(3):
                scenario = {
                    "id": f"B_trial_{trial}",
                    "prompt_id": "B",
                    "trial_index": trial,
                    "starting_prompt": "B",
                    "expected_trajectory": [],
                }
                result = finalize_with(
                    scorers, existing_scores=rows, scenario=scenario
                )
                records.extend(result.agent_results)
                rows = result.scoring_results

    assert len(records) == 3
    assert len(rows) == 6

    assert [
        (record["eval_id"], record["prompt_id"], record["trial_index"])
        for record in records
    ] == [(f"B_trial_{i}", "B", i) for i in range(3)]

    assert all(record["returncode"] == 0 for record in records)
    assert all(record["generated_error"] is None for record in records)

    by_key = {
        (row["trial_index"], row["comparator"]): row for row in rows
    }
    assert len(by_key) == 6

    for trial in range(3):
        for metric in scorers:
            row = by_key[trial, metric]
            assert row["id"] == f"B_trial_{trial}"
            assert row["prompt_id"] == "B"
            assert row["trial_index"] == trial
            assert row["generated_error"] is None

    assert by_key[0, "goal_completion"]["score"] == 100
    assert by_key[0, "goal_completion"]["comparison_error"] is None

    failed = by_key[1, "goal_completion"]
    assert failed["score"] == 0

    marker = (
        "MULTITRIAL_CTOR_FAIL" if failure == "constructor"
        else "MULTITRIAL_DISPATCH_FAIL"
    )
    assert marker in failed["comparison_error"]

    independent = by_key[1, "trajectory_matcher"]
    if failure == "constructor":
        assert independent["score"] == 100
        assert independent["comparison_error"] is None
        assert "scoring_error" not in records[1]
    else:
        assert independent["score"] == 0
        assert marker in independent["comparison_error"]
        assert marker in records[1]["scoring_error"]

    # A genuine zero-score verdict is not a scoring error.
    assert by_key[2, "goal_completion"]["score"] == 0
    assert by_key[2, "goal_completion"]["comparison_error"] is None

    scores_df, _ = analyze_result(rows, config)

    # Do not supply expected_trials: missing trial labels must not be
    # concealed by the planned-trial accounting fallback.
    stats = compute_run_stats(
        scores_df, config, "EDGE_CANDIDATE", "now"
    )

    assert stats is not None
    assert len(stats) == 1

    row = stats.iloc[0]
    assert row["scenario_id"] == "B"
    assert row["num_trials"] == 3
    assert row["scored_trials"] == 2
    assert row["unscored_trials"] == 1
    assert row["passed_trials"] == 1
    assert row["pass_rate"] == 0.5
    assert row["status"] == "ERROR"
