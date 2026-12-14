"""Unit tests for DataformCloudBaseScorer repository ownership validation."""

import json
from unittest.mock import MagicMock, patch

import pytest

from scorers.dataformcloudscorer import DataformCloudCompileScorer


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

    with pytest.raises(ValueError, match="does not match allowed repository"):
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
