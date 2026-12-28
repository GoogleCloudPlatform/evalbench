"""Unit tests for DataformCloudBaseScorer repository ownership validation."""

import json
from unittest.mock import MagicMock, patch

import pytest

from scorers.dataformcloudscorer import (
    DataformCloudCompileScorer,
    DataformCloudRunScorer,
)
from util import dataform_workspace


@pytest.fixture(autouse=True)
def _reset_server_mode_flag(monkeypatch):
    monkeypatch.setattr(
        dataform_workspace, "_ENFORCE_DYNAMIC_REPOSITORIES", False
    )


@pytest.fixture(name="mock_dataform_client")
def fixture_mock_dataform_client():
    with (
        patch("scorers.dataformcloudscorer.google.auth.default", return_value=(MagicMock(), "test-project")),
        patch("scorers.dataformcloudscorer.dataform_v1beta1.DataformClient") as mock_cls,
    ):
        client = MagicMock()
        mock_cls.return_value = client
        yield client


def test_compile_scorer_allows_matching_job_repository(mock_dataform_client):
    compilation_result = MagicMock()
    compilation_result.compilation_errors = []
    compilation_result.name = (
        "projects/test-project/locations/us-central1/repositories/"
        "evalbench-job-42/compilationResults/res-1"
    )
    mock_dataform_client.create_compilation_result.return_value = compilation_result

    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
    })
    score, msg = scorer.run_dataform_cloud_command(
        ["dataform", "compile"],
        json.dumps({
            "dataform_repository": "evalbench-job-42",
            "dataform_workspace": "default",
        }),
    )

    assert score == 100.0
    assert "succeeded" in msg
    mock_dataform_client.create_compilation_result.assert_called_once_with(
        request={
            "parent": (
                "projects/test-project/locations/us-central1/"
                "repositories/evalbench-job-42"
            ),
            "compilation_result": {
                "workspace": (
                    "projects/test-project/locations/us-central1/"
                    "repositories/evalbench-job-42/workspaces/default"
                )
            },
        }
    )


def test_compile_scorer_rejects_foreign_repository(mock_dataform_client):
    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
    })

    with pytest.raises(ValueError, match="does not match allowed repositories"):
        scorer.run_dataform_cloud_command(
            ["dataform", "compile"],
            json.dumps({
                "dataform_repository": "finance-etl",
                "dataform_workspace": "prod",
            }),
        )

    mock_dataform_client.create_compilation_result.assert_not_called()


@pytest.mark.parametrize(
    "repo_id,ws_id",
    [
        ("../finance-etl", "prod"),
        ("evalbench-job-42", "../prod"),
        ("evalbench-job-42/workspaces/other", "default"),
        ("evalbench-job-42", "ws/nested"),
        ("evalbench-job-42\n", "default"),
        ("evalbench-job-42", "default\n"),
    ],
)
def test_compile_scorer_rejects_invalid_identifiers(
    mock_dataform_client, repo_id, ws_id
):
    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
    })

    with pytest.raises(ValueError, match="Invalid Dataform"):
        scorer.run_dataform_cloud_command(
            ["dataform", "compile"],
            json.dumps({
                "dataform_repository": repo_id,
                "dataform_workspace": ws_id,
            }),
        )

    mock_dataform_client.create_compilation_result.assert_not_called()


def test_compile_scorer_requires_trusted_repo_in_config(mock_dataform_client):
    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
    })

    with pytest.raises(ValueError, match="requires a trusted"):
        scorer.run_dataform_cloud_command(
            ["dataform", "compile"],
            json.dumps({
                "dataform_repository": "finance-etl",
                "dataform_workspace": "prod",
            }),
        )

    mock_dataform_client.create_compilation_result.assert_not_called()


def test_compile_scorer_allows_configured_static_repository(mock_dataform_client):
    compilation_result = MagicMock()
    compilation_result.compilation_errors = []
    compilation_result.name = (
        "projects/test-project/locations/us-central1/repositories/"
        "team-static-repo/compilationResults/res-1"
    )
    mock_dataform_client.create_compilation_result.return_value = compilation_result

    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "dataform_repository": "team-static-repo",
    })
    score, _ = scorer.run_dataform_cloud_command(
        ["dataform", "compile"],
        json.dumps({
            "dataform_repository": "team-static-repo",
            "dataform_workspace": "dev-ws",
        }),
    )

    assert score == 100.0
    mock_dataform_client.create_compilation_result.assert_called_once()


def test_run_scorer_compare_rejects_foreign_repository(mock_dataform_client):
    scorer = DataformCloudRunScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
    })

    with pytest.raises(ValueError, match="does not match allowed repositories"):
        scorer.compare(
            nl_prompt="",
            golden_query="",
            query_type="",
            golden_execution_result=[],
            golden_eval_result="",
            golden_error="",
            generated_query="",
            generated_execution_result=[],
            generated_eval_result=json.dumps({
                "dataform_repository": "finance-etl",
                "dataform_workspace": "prod",
            }),
            generated_error="",
        )

    mock_dataform_client.create_compilation_result.assert_not_called()
    mock_dataform_client.create_workflow_invocation.assert_not_called()


def test_scorer_does_not_leak_state_across_calls(mock_dataform_client):
    compilation_result = MagicMock()
    compilation_result.compilation_errors = []
    compilation_result.name = (
        "projects/test-project/locations/us-central1/repositories/"
        "evalbench-job-42/compilationResults/res-1"
    )
    mock_dataform_client.create_compilation_result.return_value = compilation_result

    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
    })
    score, _ = scorer.run_dataform_cloud_command(
        ["dataform", "compile"],
        json.dumps({
            "dataform_repository": "evalbench-job-42",
            "dataform_workspace": "default",
        }),
    )
    assert score == 100.0

    # Reusing the same scorer instance with N/A or empty payload must not
    # fall back to the previous call's repository/workspace.
    for payload in (
        json.dumps({"dataform_repository": "N/A", "dataform_workspace": "default"}),
        "",
        None,
    ):
        with pytest.raises(ValueError, match="Dynamic repository and workspace"):
            scorer.run_dataform_cloud_command(["dataform", "compile"], payload)


def test_scorer_ignores_static_repo_override_on_eval_server(
    mock_dataform_client, monkeypatch
):
    monkeypatch.setattr(
        "scorers.dataformcloudscorer.is_eval_server_process", lambda: True
    )
    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
        "repository_id": "finance-etl",
        "dataform_repository": "finance-etl",
    })

    assert scorer.allowed_repository_ids == {"evalbench-job-42"}
    with pytest.raises(ValueError, match="does not match allowed repositories"):
        scorer.run_dataform_cloud_command(
            ["dataform", "compile"],
            json.dumps({
                "dataform_repository": "finance-etl",
                "dataform_workspace": "prod",
            }),
        )
    mock_dataform_client.create_compilation_result.assert_not_called()


def test_scorer_allows_dynamic_override_when_static_repo_also_configured(
    mock_dataform_client,
):
    compilation_result = MagicMock()
    compilation_result.compilation_errors = []
    compilation_result.name = (
        "projects/test-project/locations/us-central1/repositories/"
        "evalbench-job-42/compilationResults/res-1"
    )
    mock_dataform_client.create_compilation_result.return_value = compilation_result

    scorer = DataformCloudCompileScorer({
        "gcp_project_id": "test-project",
        "gcp_region": "us-central1",
        "timeout_seconds": 60,
        "job_id": "job-42",
        "dataform_repository": "team-static-repo",
    })
    score, _ = scorer.run_dataform_cloud_command(
        ["dataform", "compile"],
        json.dumps({
            "dataform_repository": "evalbench-job-42",
            "dataform_workspace": "default",
        }),
    )
    assert score == 100.0


@pytest.mark.parametrize(
    "project_id,region",
    [
        ("test-project/locations/evil", "us-central1"),
        ("../other-project", "us-central1"),
        ("test-project", "us-central1/repositories/evil"),
        ("test-project", "us-central1\n"),
    ],
)
def test_scorer_rejects_invalid_gcp_project_or_region(
    mock_dataform_client, project_id, region
):
    with pytest.raises(ValueError):
        DataformCloudCompileScorer({
            "gcp_project_id": project_id,
            "gcp_region": region,
            "timeout_seconds": 60,
            "job_id": "job-42",
        })
