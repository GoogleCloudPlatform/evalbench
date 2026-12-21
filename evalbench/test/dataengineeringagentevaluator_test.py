"""Unit tests for DataEngineeringAgentEvaluator Dataform workspace security."""

import datetime
from unittest.mock import MagicMock, patch

import pytest

from dataset.dataengineeringagentinput import EvalDeaRequest
import eval_service
from evaluator.dataengineeringagentevaluator import (
    DataEngineeringAgentEvaluator,
)
from util import dataform_workspace


@pytest.fixture(autouse=True)
def _reset_server_mode_flag(monkeypatch):
    monkeypatch.setattr(
        dataform_workspace, "_ENFORCE_DYNAMIC_REPOSITORIES", False
    )


def _make_evaluator(config: dict) -> DataEngineeringAgentEvaluator:
    with patch(
        "evaluator.dataengineeringagentevaluator.DataEngineeringAgentGenerator"
    ):
        return DataEngineeringAgentEvaluator(config)


def _make_item() -> EvalDeaRequest:
    return EvalDeaRequest(
        raw_dict={
            "id": "scenario-1",
            "starting_prompt": "Build a Dataform model.",
            "max_turns": 1,
        },
        job_id="job-42",
        trace_id="trace-1",
    )


def test_evaluate_rejects_tampered_target_workspace_before_generation(tmp_path):
    job_id = "job-42"
    session_dir = tmp_path / job_id
    session_dir.mkdir(parents=True)
    (session_dir / "target_workspace.txt").write_text(
        "projects/corp-prod/locations/us-central1/repositories/"
        "finance-etl/workspaces/prod",
        encoding="utf-8",
    )

    evaluator = _make_evaluator({
        "gcp_project_id": "evalbench-sandbox",
        "gcp_region": "us-central1",
        "reporting": {"csv": {"output_directory": str(tmp_path)}},
    })
    evaluator.generator.generate = MagicMock()

    with pytest.raises(ValueError, match="is not the repository of job"):
        evaluator.evaluate([_make_item()], job_id, datetime.datetime.now())

    evaluator.generator.generate.assert_not_called()


def test_evaluate_rejects_static_repo_on_eval_server(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "evaluator.dataengineeringagentevaluator.is_eval_server_process",
        lambda: True,
    )
    evaluator = _make_evaluator({
        "gcp_project_id": "evalbench-sandbox",
        "gcp_region": "us-central1",
        "dataform_repository": "finance-etl",
        "dataform_workspace": "prod",
        "reporting": {"csv": {"output_directory": str(tmp_path)}},
    })
    evaluator.generator.generate = MagicMock()

    with pytest.raises(ValueError, match="not permitted on eval_server.py"):
        evaluator.evaluate([_make_item()], "job-42", datetime.datetime.now())

    evaluator.generator.generate.assert_not_called()


@patch("evaluator.dataengineeringagentevaluator.storage.Client")
@patch("evaluator.dataengineeringagentevaluator.DataformWorkspaceManager")
def test_archive_workspace_to_gcs_passes_job_id_and_allowed_repo(
    mock_mgr_cls, mock_storage_cls
):
    mock_mgr = MagicMock()
    mock_mgr.download_and_zip.return_value = b"PK\x05\x06" + b"\x00" * 18
    mock_mgr_cls.return_value = mock_mgr

    mock_bucket = MagicMock()
    mock_storage_cls.return_value.get_bucket.return_value = mock_bucket

    evaluator = _make_evaluator({
        "dataform_workspace_gcs_archive": {
            "bucket": "test-bucket",
            "gcp_project_id": "evalbench-sandbox",
            "gcp_region": "us-central1",
        }
    })
    item = _make_item()
    uri = (
        "projects/evalbench-sandbox/locations/us-central1/repositories/"
        "team-static-repo/workspaces/dev"
    )

    evaluator._archive_workspace_to_gcs(
        uri, "job-42", [item], allowed_repository_id="team-static-repo"
    )

    mock_mgr.download_and_zip.assert_called_once_with(
        uri, "job-42", allowed_repository_id="team-static-repo"
    )
    mock_bucket.blob.return_value.upload_from_string.assert_called_once()


@patch("scorers.dataformcloudscorer.dataform_v1beta1.DataformClient")
@patch(
    "scorers.dataformcloudscorer.google.auth.default",
    return_value=(MagicMock(), "evalbench-sandbox"),
)
def test_finalize_scenario_hands_off_job_id_to_cloud_scorer(
    _mock_auth, mock_client_cls
):
    compilation_result = MagicMock()
    compilation_result.compilation_errors = []
    compilation_result.name = (
        "projects/evalbench-sandbox/locations/us-central1/repositories/"
        "evalbench-job-42/compilationResults/res-1"
    )
    mock_client_cls.return_value.create_compilation_result.return_value = (
        compilation_result
    )

    config = {
        "gcp_project_id": "evalbench-sandbox",
        "gcp_region": "us-central1",
        "scorers": {
            "dataform_cloud_compile": {
                "gcp_project_id": "evalbench-sandbox",
                "gcp_region": "us-central1",
                "timeout_seconds": 60,
            }
        },
    }
    evaluator = _make_evaluator(config)
    item = _make_item()
    item.dataform_repository = "evalbench-job-42"
    item.dataform_workspace = "default"

    evaluator._finalize_scenario(
        scenario=item.scenario,
        last_response="Done",
        conversation_history=[],
        eval_result=item,
        job_id="job-42",
        metadata={"dialects": [], "database": "unknown", "scorers": config["scorers"]},
    )

    assert len(item.scoring_results) == 1
    assert item.scoring_results[0]["score"] == 100.0
    mock_client_cls.return_value.create_compilation_result.assert_called_once()


@pytest.mark.parametrize(
    "bad_config",
    [
        {"dataform_repository": "finance-etl"},
        {
            "scorers": {
                "dataform_cloud_compile": {"repository_id": "finance-etl"}
            }
        },
        {
            "scorers": {
                "custom_df": {
                    "type": "dataform_cloud_run",
                    "dataform_repository": "finance-etl",
                }
            }
        },
        {
            "scorers": {
                "named_df": {
                    "dataform_cloud_compile": {"repository_id": "finance-etl"}
                }
            }
        },
        {
            "scorers": {
                "combined_bypass": {
                    "type": "dataform_cloud_compile",
                    "dataform_cloud_compile": {"timeout_seconds": 60},
                    "repository_id": "finance-etl",
                }
            }
        },
        {
            "scorers": {
                "dataform_cloud_compile": {"job_id": "victim-job"}
            }
        },
        {
            "scorers": {
                "named_df": {
                    "dataform_cloud_run": {"job_id": "victim-job"}
                }
            }
        },
    ],
)
def test_eval_service_rejects_static_dataform_overrides(bad_config):
    with pytest.raises(ValueError, match="cannot set"):
        eval_service._reject_static_dataform_overrides(bad_config)


def test_apply_eval_config_rejects_dataform_overrides_from_yaml():
    request = MagicMock()
    request.resources = []
    request.yaml_config = (
        b"scorers:\n"
        b"  custom_df:\n"
        b"    type: dataform_cloud_compile\n"
        b"    dataform_cloud_compile:\n"
        b"      timeout_seconds: 60\n"
        b"    repository_id: finance-etl\n"
    )
    with pytest.raises(
        eval_service._InvalidEvalConfigError, match="cannot set"
    ):
        eval_service._apply_eval_config(request, "session-test-1")
