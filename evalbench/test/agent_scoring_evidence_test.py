"""Regression tests for preserving agent execution and scoring evidence."""
import copy
import subprocess
from types import SimpleNamespace
from unittest import mock

import pytest

from evaluator.agentevaluator import AgentEvaluator
from reporting.analyzer import analyze_result
from reporting.runstats import compute_run_stats
from scorers import score as scoring_module
from scorers.comparator import Comparator, ComparisonResult
from scorers.pythonscorer import PythonScorer
from scorers.turncount import TurnCount


def finalize_with(config, existing_scores=(), *,
                  omit_scorers=False, scenario=None, database_configs=()):
    ev = AgentEvaluator.__new__(AgentEvaluator)
    ev.config = {"orchestrator": "agent"}
    if database_configs:
        ev.config["database_configs"] = list(database_configs)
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


@pytest.mark.parametrize("name", [
    pytest.param("custom_turns", id="string"),
    pytest.param(["bad"], id="list"),
    pytest.param({"bad": "name"}, id="dict"),
])
@pytest.mark.parametrize("failure", [
    "constructor", "dispatch", "native_python",
])
def test_error_metric_names_are_reportable(name, failure):
    # A scorer failure must not introduce an unhashable metric name
    # that prevents reporting of completed, independent executions.
    scorers = {"trajectory_matcher": {}}

    if failure == "native_python":
        scorers["python_scorer"] = {"scorer_name": name}
        prior_scorers = {"trajectory_matcher": {}}
    else:
        scorers["alias"] = {
            "type": "turn_count",
            "scorer_name": name,
        }
        prior_scorers = scorers

    prior = finalize_with(
        prior_scorers,
        scenario={
            "id": "A",
            "starting_prompt": "A",
            "expected_trajectory": [],
        },
    )
    existing = prior.scoring_results
    expected_existing = copy.deepcopy(existing)

    if failure == "constructor":
        with mock.patch.object(
            TurnCount, "__init__",
            side_effect=RuntimeError("AUDIT_CTOR"),
        ):
            result = finalize_with(
                scorers, existing_scores=existing
            )
        marker = "AUDIT_CTOR"

    elif failure == "dispatch":
        native_compare = scoring_module.compare

        def compare_then_fail(**kwargs):
            native_compare(**kwargs)
            raise RuntimeError("AUDIT_DISPATCH")

        with mock.patch.object(
            scoring_module, "compare",
            side_effect=compare_then_fail,
        ):
            result = finalize_with(
                scorers, existing_scores=existing
            )
        marker = "AUDIT_DISPATCH"

    else:
        # Missing script_path causes a real PythonScorer constructor
        # failure without executing an external script.
        result = finalize_with(
            scorers, existing_scores=existing
        )
        marker = "script_path is required"

    record = result.agent_results[0]
    assert record["returncode"] == 0
    assert record["generated_error"] is None

    rows = result.scoring_results
    assert rows[:len(expected_existing)] == expected_existing

    current = [row for row in rows if row["id"] == "B"]
    assert len(current) == 2

    failed = next(
        row for row in current
        if row["comparator"] != "trajectory_matcher"
    )
    assert failed["score"] == 0
    assert marker in failed["comparison_error"]

    trajectory = next(
        row for row in current
        if row["comparator"] == "trajectory_matcher"
    )

    if failure == "dispatch":
        assert trajectory["score"] == 0
        assert marker in trajectory["comparison_error"]
        assert marker in record["scoring_error"]
    else:
        assert trajectory["score"] == 100
        assert trajectory["comparison_error"] is None

    # Exercise actual downstream reporting, not only the helper.
    scores, summary = analyze_result(
        rows,
        {"orchestrator": "agent", "scorers": scorers},
        num_prompts=2,
    )

    assert len(scores) == len(rows)
    assert not summary.empty
    assert isinstance(failed["comparator"], str)
    assert failed["comparator"] == str(name)

    metrics = summary.set_index("metric_name")
    expected_count = 1 if failure == "dispatch" else 2
    assert metrics.loc["trajectory_matcher", "correct_results_count"] == expected_count
    assert metrics.loc["trajectory_matcher", "total_results_count"] == expected_count
    assert metrics.loc["executable", "correct_results_count"] == 2


@pytest.mark.parametrize("name", [
    pytest.param("quality", id="string"),
    pytest.param(["bad"], id="list"),
    pytest.param({"bad": "name"}, id="dict"),
])
def test_serialization_error_metric_name_is_reportable(name):
    scorers = {
        "trajectory_matcher": {},
        "python_scorer": {
            "scorer_name": name,
            "script_path": "quality.py",
        },
    }
    original = ComparisonResult.to_dict

    def serialize(result):
        if isinstance(result.comparator, PythonScorer):
            raise RuntimeError("SERIALIZE_PY")
        return original(result)

    # Stub external script execution, not scorer construction or reporting.
    with mock.patch(
        "scorers.pythonscorer.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=["offline"], returncode=0,
            stdout='{"score": 100, "reason": "offline"}',
            stderr="",
        ),
    ), mock.patch.object(
        ComparisonResult, "to_dict", new=serialize
    ):
        result = finalize_with(scorers)

    rows = result.scoring_results
    assert len(rows) == 2
    assert result.agent_results[0]["returncode"] == 0

    scores, summary = analyze_result(
        rows,
        {"orchestrator": "agent", "scorers": scorers},
        num_prompts=1,
    )

    assert len(scores) == 2
    healthy, failed = rows
    assert healthy["comparator"] == "trajectory_matcher"
    assert healthy["score"] == 100
    assert healthy["comparison_error"] is None
    assert failed["comparator"] == str(name)
    assert failed["score"] == 0
    assert "SERIALIZE_PY" in failed["comparison_error"]

    metrics = summary.set_index("metric_name")
    assert metrics.loc["trajectory_matcher", "correct_results_count"] == 1
    assert metrics.loc["trajectory_matcher", "total_results_count"] == 1


def test_named_python_failure_preserves_healthy_trial(tmp_path):
    db = tmp_path / "db.yaml"
    scorers = {
        "trajectory_matcher": {},
        "review": {
            "scorer_name": "goal_completion",
            "python_scorer": {
                "script_path": "python_scorer_quality.py",
            },
        },
    }

    records = []
    rows = []

    with mock.patch(
        "scorers.pythonscorer.subprocess.run",
        return_value=subprocess.CompletedProcess(
            args=["offline"], returncode=0,
            stdout='{"score": 100, "reason": "offline"}',
            stderr="",
        ),
    ):
        for trial in range(2):
            # Real constructor failure for trial 0. Trial 1 can load
            # its database configuration and complete scoring normally.
            if trial == 1:
                db.write_text("db_type: sqlite\\n")

            result = finalize_with(
                scorers,
                existing_scores=rows,
                database_configs=[str(db)],
                scenario={
                    "id": f"B_trial_{trial}",
                    "prompt_id": "B",
                    "trial_index": trial,
                    "starting_prompt": "B",
                    "expected_trajectory": [],
                },
            )
            records.extend(result.agent_results)
            rows = result.scoring_results

    assert len(records) == 2
    assert len(rows) == 4
    assert all(r["returncode"] == 0 for r in records)
    assert all(r["generated_error"] is None for r in records)

    config = {"orchestrator": "agent", "scorers": scorers}
    scores, summary = analyze_result(rows, config, num_prompts=2)
    stats = compute_run_stats(scores, config, "NAMING_TEST", "now")

    assert stats is not None
    assert len(stats) == 1
    stat = stats.iloc[0]
    assert stat["num_trials"] == 2

    # Neither trial has an agent execution error. There is no canonical
    # goal_completion metric in this configuration.
    assert stat["scored_trials"] == 2

    python_rows = [
        r for r in rows if r["comparator"] != "trajectory_matcher"
    ]
    failed, healthy = python_rows

    assert failed["trial_index"] == 0
    assert healthy["trial_index"] == 1
    assert failed["comparison_error"]
    assert failed["score"] == 0
    assert healthy["comparison_error"] is None
    assert healthy["score"] == 100

    assert failed["comparator"] == healthy["comparator"]
    assert healthy["comparator"] == "goal_completion_quality"

    metrics = summary.set_index("metric_name")
    assert metrics.loc["goal_completion_quality", "correct_results_count"] == 1
    assert metrics.loc["goal_completion_quality", "total_results_count"] == 1


@pytest.mark.parametrize("config_style", ["typed", "nested"])
@pytest.mark.parametrize("failure", ["constructor", "dispatch"])
def test_named_binary_rubric_failure_accounting(
    tmp_path, config_style, failure
):
    from scorers.binaryrubricscorer import BinaryRubricScorer

    judge = tmp_path / "judge.yaml"
    rubric_config = {"model_config": str(judge)}

    if config_style == "typed":
        named_config = {
            "type": "binary_rubric_scorer",
            "scorer_name": "goal_completion_2",
            **rubric_config,
        }
    else:
        named_config = {
            "scorer_name": "goal_completion_2",
            "binary_rubric_scorer": rubric_config,
        }

    scorers = {
        "trajectory_matcher": {},
        "review": named_config,
    }

    config = {
        "orchestrator": "agent",
        "num_trials": 2,
        "scorers": scorers,
    }

    native_compare = scoring_module.compare

    def compare_then_fail(**kwargs):
        native_compare(**kwargs)
        if (failure == "dispatch"
                and kwargs["eval_output_item"]["id"] == "B_trial_0"):
            raise RuntimeError("RUBRIC_DISPATCH_FAIL")

    records = []
    rows = []

    with mock.patch.object(
        BinaryRubricScorer, "compare",
        return_value=(100, "offline"),
    ), mock.patch.object(
        scoring_module, "compare", side_effect=compare_then_fail
    ):
        for trial in range(2):
            if trial == 1 or failure == "dispatch":
                judge.write_text("generator: noop" + chr(10))

            prior = copy.deepcopy(rows)

            result = finalize_with(
                scorers,
                existing_scores=rows,
                scenario={
                    "id": f"B_trial_{trial}",
                    "prompt_id": "B",
                    "trial_index": trial,
                    "starting_prompt": "B",
                    "expected_trajectory": [],
                    "binary_rubric": [
                        {
                            "criterion": "offline",
                            "description": "offline",
                        },
                    ],
                },
            )

            records.extend(result.agent_results)
            rows = result.scoring_results
            assert rows[:len(prior)] == prior

    assert len(records) == 2
    assert len(rows) == 4
    assert all(r["returncode"] == 0 for r in records)
    assert all(r["generated_error"] is None for r in records)

    rubric_rows = [
        row for row in rows
        if row["comparator"] != "trajectory_matcher"
    ]

    failed, healthy = rubric_rows

    assert failed["trial_index"] == 0
    assert failed["score"] == 0
    assert failed["comparison_error"]

    if failure == "constructor":
        assert "FileNotFoundError" in failed["comparison_error"]
        assert "judge.yaml" in failed["comparison_error"]
    else:
        assert "RUBRIC_DISPATCH_FAIL" in failed["comparison_error"]

    assert healthy["trial_index"] == 1
    assert healthy["comparator"] == "goal_completion_2_0"
    assert healthy["score"] == 100
    assert healthy["comparison_error"] is None

    # Reversing identical result rows must not change trial accounting.
    observed = []

    for ordered_rows in (rows, list(reversed(rows))):
        scores, summary = analyze_result(
            ordered_rows, config, num_prompts=2
        )

        stats = compute_run_stats(
            scores, config, "RUBRIC_TEST", "now"
        )

        assert stats is not None
        assert len(stats) == 1

        stat = stats.iloc[0]
        assert stat["num_trials"] == 2

        observed.append((
            int(stat["scored_trials"]),
            int(stat["unscored_trials"]),
        ))

    assert observed == [(2, 0), (2, 0)]
    assert failed["comparator"] == healthy["comparator"]

    # A completed execution is not necessarily a successful verdict.
    metrics = summary.set_index("metric_name")
    assert metrics.loc["goal_completion_2", "correct_results_count"] == 1
    assert metrics.loc["goal_completion_2", "total_results_count"] == 1
    assert metrics.loc["executable", "correct_results_count"] == 2
    assert metrics.loc["executable", "total_results_count"] == 2

    trajectory_count = 1 if failure == "dispatch" else 2
    assert metrics.loc["trajectory_matcher", "correct_results_count"] == trajectory_count
    assert metrics.loc["trajectory_matcher", "total_results_count"] == trajectory_count
