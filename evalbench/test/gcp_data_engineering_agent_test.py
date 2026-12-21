import asyncio
import concurrent.futures.thread
import datetime
import http.server
import json
import logging
import os
import socket
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import grpc
import pytest
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.oauth2.credentials import Credentials

from a2a.client import ClientCallContext, minimal_agent_card
from a2a.client.auth import AuthInterceptor
from a2a.client.base_client import BaseClient
from a2a.client.interceptors import BeforeArgs
from a2a.client.transports.base import ClientTransport
from a2a.types import (
    OAuth2SecurityScheme,
    SecurityRequirement,
    SecurityScheme,
    StringList,
    a2a_pb2 as pb,
)
from a2a.utils import TransportProtocol

# Add generators path to system path
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PROTO_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evalproto"
)
if os.path.isdir(_PROTO_DIR) and _PROTO_DIR not in sys.path:
    sys.path.insert(0, _PROTO_DIR)

from container import case_runner  # noqa: E402
from dataset.dataengineeringagentinput import EvalDeaRequest  # noqa: E402
import eval_service  # noqa: E402
from eval_service import EvalServicer  # noqa: E402
from evaluator.dataengineeringagentorchestrator import (  # noqa: E402
    DataEngineeringAgentOrchestrator,
)
from evaluator.dataengineeringagentevaluator import (  # noqa: E402
    DataEngineeringAgentEvaluator,
)
from generators.models import gcp_data_engineering_agent  # noqa: E402
from generators.models import get_generator  # noqa: E402
from generators.models.gcp_data_engineering_agent import (  # noqa: E402
    ALLOW_LOCAL_MODEL_ENV_SETTING,
    DataEngineeringAgentGenerator,
    GcpAdcCredentialService,
    InvalidDeaConfigError,
    InvalidDeaConfigTypeError,
    LocalModelEnvNotPermittedError,
    CONVERSATION_TOKEN_URI,
    MESSAGE_LEVEL_URI,
    _find_agent_text_recursive,
    _is_trusted_https_google_endpoint,
)
from util.context import rpc_id_var  # noqa: E402


@pytest.mark.anyio
async def test_get_credentials_invalid_scheme():
    service = GcpAdcCredentialService()

    with pytest.raises(ValueError) as excinfo:
        await service.get_credentials("basic", None)

    assert "only services 'oauth' or 'oauth2'" in str(excinfo.value)


@pytest.fixture
def valid_config():
    return {
        "generator": "data_engineering_agent",
        "gcp_project_id": "test-project-123",
        "gcp_region": "us-east1",
        "dataform_repository": "test-repo",
        "dataform_workspace": "test-workspace",
        "model_env": "prod",
    }


def test_generator_setup_missing_project_id(valid_config):
    config = valid_config.copy()
    del config["gcp_project_id"]
    with pytest.raises(ValueError) as excinfo:
        DataEngineeringAgentGenerator(config)
    assert "gcp_project_id' is required" in str(excinfo.value)


def test_generator_setup_missing_region(valid_config):
    config = valid_config.copy()
    del config["gcp_region"]
    with pytest.raises(ValueError) as excinfo:
        DataEngineeringAgentGenerator(config)
    assert "gcp_region' is required" in str(excinfo.value)


@pytest.mark.anyio
@patch("google.auth.default")
async def test_get_credentials_error_resiliency_default(mock_auth_default):
    mock_auth_default.side_effect = DefaultCredentialsError(
        "Credentials missing."
    )
    service = GcpAdcCredentialService()

    with pytest.raises(DefaultCredentialsError):
        await service.get_credentials("oauth", None)


@pytest.mark.anyio
@patch("google.auth.default")
async def test_get_credentials_error_resiliency_refresh(mock_auth_default):
    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.refresh.side_effect = RefreshError("Network timed out.")
    mock_auth_default.return_value = (mock_creds, "test-project")

    service = GcpAdcCredentialService()

    with pytest.raises(RefreshError):
        await service.get_credentials("oauth", None)


@pytest.mark.anyio
async def test_gcp_adc_credential_service_concurrency():
    service = GcpAdcCredentialService()
    mock_creds = MagicMock()
    mock_creds.valid = False
    mock_creds.token = "stub-token"

    def slow_refresh(*args, **kwargs):
        time.sleep(0.2)
        mock_creds.valid = True

    mock_creds.refresh.side_effect = slow_refresh

    with patch("google.auth.default") as mock_auth_default:
        mock_auth_default.return_value = (mock_creds, "test-project")

        results = []
        errors = []

        def run_in_thread():
            try:
                token = asyncio.run(service.get_credentials("oauth", None))
                results.append(token)
            except Exception as e:
                errors.append(e)

        num_threads = 3
        threads = [
            threading.Thread(target=run_in_thread, daemon=True)
            for _ in range(num_threads)
        ]
        for t in threads:
            t.start()

        for t in threads:
            t.join(timeout=3.0)
            if t.is_alive():
                pytest.fail("Deadlock detected in credential service")

        if errors:
            pytest.fail(f"Threads raised errors: {errors}")

        assert len(results) == num_threads
        assert all(t == "stub-token" for t in results)
        assert mock_creds.refresh.call_count == 1


def test_data_engineering_agent_generator_setup(valid_config):
    # Mock google.auth.default during initialization
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        generator = DataEngineeringAgentGenerator(valid_config)

        assert generator.name == "data_engineering_agent"
        expected_endpoint = (
            "https://geminidataanalytics.googleapis.com/v1/a2a/projects/"
            "test-project-123/locations/us-east1/agents/dataengineeringagent"
        )
        assert generator.endpoint == expected_endpoint
        assert generator.auth_interceptor is not None
        assert generator.agent_type_uri is None


def test_generator_parameterized_staging_env(valid_config):
    config = valid_config.copy()
    config["model_env"] = "staging"
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        generator = DataEngineeringAgentGenerator(config)

        expected_endpoint = (
            "https://staging-geminidataanalytics.sandbox.googleapis.com/"
            "v1/a2a/projects/test-project-123/locations/us-east1/agents/"
            "dataengineeringagent"
        )
        assert generator.endpoint == expected_endpoint
        assert generator.agent_type_uri is None


def test_generator_parameterized_autopush_env(valid_config):
    config = valid_config.copy()
    config["model_env"] = "autopush"
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        generator = DataEngineeringAgentGenerator(config)

        expected_endpoint = (
            "https://autopush-geminidataanalytics.sandbox.googleapis.com/"
            "v1/a2a/projects/test-project-123/locations/us-east1/agents/"
            "dataengineeringagent"
        )
        assert generator.endpoint == expected_endpoint
        assert generator.agent_type_uri is None


def test_generator_parameterized_sparkagent(valid_config):
    config = valid_config.copy()
    config["model_env"] = "staging"
    config["agent_type"] = "sparkagent"
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        generator = DataEngineeringAgentGenerator(config)

        expected_endpoint = (
            "https://staging-geminidataanalytics.sandbox.googleapis.com/"
            "v1/a2a/projects/test-project-123/locations/us-east1/agents/"
            "sparkagent"
        )
        assert generator.endpoint == expected_endpoint
        assert generator.agent_type == "sparkagent"
        assert generator.agent_type_uri == "SPARK_AGENT"


def test_generator_parameterized_local_env(valid_config):
    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = 9876
    config["agent_type"] = "sparkagent"
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        generator = DataEngineeringAgentGenerator(config)

        expected_endpoint = (
            "http://localhost:9876/v1/a2a/projects/test-project-123/"
            "locations/us-east1/agents/sparkagent"
        )
        assert generator.endpoint == expected_endpoint


def test_generator_parameterized_local_port_override(valid_config):
    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = 8080
    config["agent_type"] = "dataengineeringagent"
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        generator = DataEngineeringAgentGenerator(config)

        expected_endpoint = (
            "http://localhost:8080/v1/a2a/projects/test-project-123/"
            "locations/us-east1/agents/dataengineeringagent"
        )
        assert generator.endpoint == expected_endpoint
        assert generator.agent_type_uri is None


def test_generator_setup_unsupported_env_raises_value_error(valid_config):
    config = valid_config.copy()
    config["model_env"] = "invalid_env"
    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        with pytest.raises(ValueError) as excinfo:
            DataEngineeringAgentGenerator(config)

        assert "Unsupported env: 'invalid_env'" in str(excinfo.value)


@pytest.mark.anyio
@patch("google.auth.default")
@patch("generators.models.gcp_data_engineering_agent.create_client")
async def test_generate_internal_conversation_token_caching(
    mock_create_client, mock_auth_default, valid_config
):
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_auth_default.return_value = (mock_creds, "test-project")

    mock_client = MagicMock()
    sent_requests = []

    async def mock_send_message(request, *args, **kwargs):
        sent_requests.append(request)
        resp = pb.SendMessageResponse()
        resp.task.metadata[CONVERSATION_TOKEN_URI] = "stub-token-xyz"
        msg = pb.Message(role=pb.ROLE_AGENT)
        msg.metadata[MESSAGE_LEVEL_URI] = "USER"
        msg.parts.append(pb.Part(text="Response text"))
        resp.task.history.append(msg)
        yield resp

    mock_client.send_message.side_effect = mock_send_message
    mock_client.close.side_effect = lambda *a, **k: asyncio.sleep(0)
    mock_create_client.return_value = mock_client

    config = valid_config.copy()
    config["gcp_project_id"] = "test"
    config["gcp_region"] = "us-west4"
    generator = DataEngineeringAgentGenerator(config)

    # First call: no token cached yet
    req1 = EvalDeaRequest({
        "starting_prompt": "First message",
        "id": "conv-id-1",
    })
    req1.gcp_resource_id = (
        "projects/test/locations/us-west4/repositories/test-repo/"
        "workspaces/test-workspace"
    )
    generator.generate_internal(req1)

    assert CONVERSATION_TOKEN_URI not in sent_requests[0].metadata
    assert generator._conversation_token_cache["conv-id-1"] == "stub-token-xyz"

    # Second call (same conv ID): should send cached token
    req2 = EvalDeaRequest({
        "starting_prompt": "Second message",
        "id": "conv-id-1",
    })
    req2.gcp_resource_id = (
        "projects/test/locations/us-west4/repositories/test-repo/"
        "workspaces/test-workspace"
    )
    generator.generate_internal(req2)

    assert (
        sent_requests[1].metadata[CONVERSATION_TOKEN_URI]
        == "stub-token-xyz"
    )

    # Third call (different conv ID): should NOT send cached token
    req3 = EvalDeaRequest({
        "starting_prompt": "First message for conv 2",
        "id": "conv-id-2",
    })
    req3.gcp_resource_id = (
        "projects/test/locations/us-west4/repositories/test-repo/"
        "workspaces/test-workspace"
    )
    generator.generate_internal(req3)

    assert CONVERSATION_TOKEN_URI not in sent_requests[2].metadata


@pytest.mark.anyio
@patch("google.auth.default")
@patch("generators.models.gcp_data_engineering_agent.create_client")
async def test_generate_internal_uses_minimal_agent_card(
    mock_create_client, mock_auth_default, valid_config
):
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_auth_default.return_value = (mock_creds, "test-project")
    mock_client = MagicMock()

    async def mock_send_message(*args, **kwargs):
        resp = pb.SendMessageResponse()
        resp.task.metadata[
            "https://geminidataanalytics.googleapis.com/a2a/extensions/"
            "conversationtoken/v1"
        ] = "stub-token-123"
        msg = pb.Message(role=pb.ROLE_AGENT)
        msg.metadata[
            "https://geminidataanalytics.googleapis.com/a2a/extensions/"
            "messagelevel/v1"
        ] = "USER"
        msg.parts.append(pb.Part(text="Analysis complete."))
        resp.task.history.append(msg)
        yield resp

    mock_client.send_message.side_effect = mock_send_message

    async def mock_close():
        pass
    mock_client.close.side_effect = mock_close
    mock_create_client.return_value = mock_client

    config = valid_config.copy()
    config["gcp_project_id"] = "test"
    config["gcp_region"] = "us-west4"

    generator = DataEngineeringAgentGenerator(config)
    req = EvalDeaRequest({
        "starting_prompt": "Please analyze table schema.",
        "id": "test-conv-id",
    })
    req.gcp_resource_id = (
        "projects/test/locations/us-west4/repositories/test-repo/"
        "workspaces/test-workspace"
    )
    result = generator.generate_internal(req)

    assert result.generated_nl_response == "Analysis complete."
    mock_create_client.assert_called_once()
    called_card = mock_create_client.call_args[0][0]
    assert len(called_card.supported_interfaces) == 1
    expected_endpoint = (
        "https://geminidataanalytics.googleapis.com/v1/a2a/projects/"
        "test/locations/us-west4/agents/dataengineeringagent"
    )
    assert called_card.supported_interfaces[0].url == expected_endpoint
    assert (
        called_card.supported_interfaces[0].protocol_binding
        == TransportProtocol.HTTP_JSON
    )
    assert called_card.capabilities.extended_agent_card is True


def test_generator_setup_unsupported_agent_type_raises_error(
    valid_config,
):
    config = valid_config.copy()
    config["agent_type"] = "unsupportedagent"

    with patch("google.auth.default") as mock_auth_default:
        mock_creds = MagicMock()
        mock_creds.valid = True
        mock_auth_default.return_value = (mock_creds, "test-project")

        with pytest.raises(ValueError) as excinfo:
            DataEngineeringAgentGenerator(config)

        assert "Unsupported agent_type 'unsupportedagent'" in str(excinfo.value)


@patch("evaluator.dataengineeringagentevaluator.AgentScoreWork")
@patch("evaluator.dataengineeringagentevaluator.SimulatedUser")
def test_evaluator_process_scenario(
    mock_sim_user_class, mock_score_work_class, valid_config
):
    mock_sim_user = MagicMock()
    mock_sim_user.get_next_response.side_effect = [
        "What is target workspace?",
        "TERMINATE",
    ]
    mock_sim_user_class.return_value = mock_sim_user

    mock_score_work = MagicMock()
    mock_score_work_class.return_value = mock_score_work

    config = valid_config.copy()
    config["gcp_project_id"] = "test-project"
    evaluator = DataEngineeringAgentEvaluator(config)

    mock_generator = MagicMock()

    def mock_generate(eval_result):
        if eval_result.nl_prompt == "hello":
            eval_result.generated_nl_response = "Hi user!"
        elif eval_result.nl_prompt == "What is target workspace?":
            eval_result.generated_nl_response = "It is test-workspace."
    mock_generator.generate.side_effect = mock_generate
    evaluator.generator = mock_generator

    scenario = {
        "id": "scenario-1",
        "starting_prompt": "hello",
        "max_turns": 3,
        "conversation_plan": ["Ask query"],
    }
    eval_result = EvalDeaRequest({
        "starting_prompt": "hello",
        "id": "scenario-1",
    })

    result = evaluator.process_scenario(
        scenario,
        eval_result,
        "job-1",
        {"metadata": "test"},
        simulated_user=mock_sim_user,
    )

    assert len(result.agent_results) == 1
    eval_output = result.agent_results[0]
    history = json.loads(eval_output["conversation_history"])
    assert history == [
        {
            "user": "hello",
            "agent": "Hi user!",
            "agent_stats": {"tools": {"byName": {}}},
        },
        {
            "user": "What is target workspace?",
            "agent": "It is test-workspace.",
            "agent_stats": {"tools": {"byName": {}}},
        },
    ]
    assert eval_output["stdout"] == "It is test-workspace."

    mock_score_work_class.assert_called_once()
    mock_score_work.run.assert_called_once()


@patch(
    "evaluator.dataengineeringagentorchestrator.DataEngineeringAgentEvaluator"
)
def test_orchestrator_evaluate(mock_evaluator_class):
    mock_evaluator = MagicMock()
    mock_evaluator.evaluate.return_value = (
        ["mock-eval-output"],
        ["mock-scoring-result"],
    )
    mock_evaluator_class.return_value = mock_evaluator

    config = {"generator": "data_engineering_agent"}
    orchestrator = DataEngineeringAgentOrchestrator(config)
    dataset = [EvalDeaRequest({"starting_prompt": "test", "id": "1"})]

    orchestrator.evaluate(dataset)

    mock_evaluator_class.assert_called_once_with(config)
    mock_evaluator.evaluate.assert_called_once_with(
        dataset, orchestrator.job_id, orchestrator.run_time
    )
    assert orchestrator.total_eval_outputs == ["mock-eval-output"]
    assert orchestrator.total_scoring_results == ["mock-scoring-result"]


def test_orchestrator_process():
    config = {"generator": "data_engineering_agent"}
    orchestrator = DataEngineeringAgentOrchestrator(config)
    orchestrator.total_eval_outputs = [{"result": "success"}]
    orchestrator.total_scoring_results = [{"score": 1}]

    job_id, run_time, results_tf, scores_tf, err = orchestrator.process()

    assert job_id == orchestrator.job_id
    assert run_time == orchestrator.run_time
    assert err is None

    with open(results_tf, "r") as f:
        assert json.load(f) == [{"result": "success"}]
    with open(scores_tf, "r") as f:
        assert json.load(f) == [{"score": 1}]

    os.unlink(results_tf)
    os.unlink(scores_tf)


@patch("generators.models.gcp_data_engineering_agent.logger")
def test_log_api_error_details_httpx_json(mock_logger):
    # Mock httpx-style exception with JSON error message
    mock_response = MagicMock()
    mock_response.status_code = 403
    mock_response.text = '{"error": {"message": "GCP Permission Denied"}}'

    mock_exception = Exception("HTTP Error")
    mock_exception.response = mock_response

    DataEngineeringAgentGenerator._log_api_error_details(mock_exception)

    mock_logger.exception.assert_called_once_with(
        "API Error (Status 403): GCP Permission Denied"
    )


def test_extract_reply_text_heuristic_standard_node():
    resp = pb.SendMessageResponse()
    resp.message.role = pb.ROLE_AGENT
    resp.message.parts.append(pb.Part(text="Direct message text"))

    assert (
        DataEngineeringAgentGenerator._extract_reply_text(resp)
        == "Direct message text"
    )


def test_extract_reply_text_heuristic_recursive_fallback():
    nested_msg = pb.Message(role=pb.ROLE_AGENT)
    nested_msg.parts.append(pb.Part(text="Nested message text"))

    container = [{"some_key": "some_value"}, [nested_msg]]
    assert _find_agent_text_recursive(container) == "Nested message text"


def test_find_agent_text_recursive_accumulation():
    # 1. Test multiple agent messages are accumulated
    # and joined by double newlines
    nested_msg1 = pb.Message(role=pb.ROLE_AGENT)
    nested_msg1.parts.append(pb.Part(text="Part 1 text"))
    nested_msg2 = pb.Message(role=pb.ROLE_AGENT)
    nested_msg2.parts.append(pb.Part(text="Part 2 text"))

    container = [
        nested_msg1,
        {"some_other_key": nested_msg2},
    ]
    expected = "Part 1 text\n\nPart 2 text"
    assert _find_agent_text_recursive(container) == expected

    # 2. Test resilience against non-iterable primitives
    # (should skip them and not crash)
    class NonIterableObject:
        pass

    nested_msg3 = pb.Message(role=pb.ROLE_AGENT)
    nested_msg3.parts.append(pb.Part(text="Valid text"))

    mixed_container = {
        "number": 42,
        "flag": True,
        "none_value": None,
        "custom_obj": NonIterableObject(),
        "nested": nested_msg3,
    }
    assert _find_agent_text_recursive(mixed_container) == "Valid text"

    # 3. Test empty/edge cases return empty string
    assert _find_agent_text_recursive(None) == ""
    assert _find_agent_text_recursive([]) == ""
    assert _find_agent_text_recursive({}) == ""


def _start_capture_server():
    captured = []

    class _Handler(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            length = int(self.headers.get("Content-Length", "0"))
            _ = self.rfile.read(length)
            captured.append((self.path, self.headers.get("Authorization")))
            self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"error":"captured"}')

        def log_message(self, *args):
            pass

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv, srv.server_address[1], captured


def test_local_env_omits_adc_auth_and_bearer_header(monkeypatch, valid_config):
    srv, port, captured = _start_capture_server()
    orig_gai = socket.getaddrinfo
    monkeypatch.setattr(
        socket,
        "getaddrinfo",
        lambda h, p, *a, **k: orig_gai(
            "127.0.0.1" if h in ("localhost", b"localhost") else h, p, *a, **k
        ),
    )
    mock_auth_default = MagicMock(
        return_value=(Credentials(token="dummy-adc-token"), "test-project-123")
    )
    monkeypatch.setattr("google.auth.default", mock_auth_default)

    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = port

    try:
        generator = DataEngineeringAgentGenerator(config)
        assert generator.auth_interceptor is None

        req = EvalDeaRequest({"id": "local-1", "starting_prompt": "hello"})
        req.gcp_resource_id = (
            "projects/test-project-123/locations/us-east1/"
            "repositories/r/workspaces/w"
        )
        with pytest.raises(Exception):
            generator.generate_internal(req)

        assert len(captured) == 1
        assert captured[0][0].startswith(
            "/v1/a2a/projects/test-project-123/locations/us-east1/"
            "agents/dataengineeringagent"
        )
        assert captured[0][1] is None
        mock_auth_default.assert_not_called()
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "port,expected_port",
    [
        (1, 1),
        (8080, 8080),
        (9876, 9876),
        (65535, 65535),
        ("8080", 8080),
        ("9876", 9876),
    ],
)
def test_local_env_accepts_valid_ports(valid_config, port, expected_port):
    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = port

    generator = DataEngineeringAgentGenerator(config)
    assert generator.endpoint.startswith(f"http://localhost:{expected_port}/")
    assert generator.auth_interceptor is None


def test_local_env_uses_default_port_when_omitted(valid_config):
    config = valid_config.copy()
    config["model_env"] = "local"
    config.pop("port", None)

    generator = DataEngineeringAgentGenerator(config)
    assert generator.endpoint.startswith("http://localhost:9876/")
    assert generator.auth_interceptor is None


@pytest.mark.parametrize(
    "bad_port",
    [
        "80@192.0.2.10:8080",
        "80@127.0.0.1:9999",
        "9876/../../evil",
        "9876?x=1",
        "9876#frag",
        " 9876 ",
        "9876\n",
        "9_876",
        "+9876",
        "08080",
        "0",
        "\u0669\u0668\u0667\u0666",
        "",
        None,
        0,
        -1,
        65536,
        True,
        False,
        9876.0,
        [9876],
    ],
)
def test_local_env_rejects_invalid_and_ssrf_ports(valid_config, bad_port):
    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = bad_port

    with pytest.raises(ValueError, match="Invalid port"):
        DataEngineeringAgentGenerator(config)


def test_local_env_userinfo_ssrf_never_contacts_remote_host(valid_config):
    srv, port_remote, captured = _start_capture_server()
    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = f"80@127.0.0.1:{port_remote}"

    try:
        with pytest.raises(ValueError, match="Invalid port"):
            DataEngineeringAgentGenerator(config)
        assert captured == []
    finally:
        srv.shutdown()
        srv.server_close()


@pytest.mark.parametrize(
    "project_id",
    [
        "test-project-123",
        "test",
        "demo",
        "123456789012",
        "example.com:my-project",
    ],
)
def test_generator_accepts_valid_gcp_project_ids(valid_config, project_id):
    config = valid_config.copy()
    config["gcp_project_id"] = project_id

    generator = DataEngineeringAgentGenerator(config)
    assert f"/projects/{project_id}/locations/" in generator.endpoint


@pytest.mark.parametrize(
    "bad_project_id",
    [
        "../other",
        "..",
        ".",
        "demo/locations/us-central1",
        "demo?foo=bar",
        "demo#frag",
        "demo%2f..",
        "demo@evil.com",
        "demo\n",
        "a..b:c",
        "-bad",
        "bad-",
        "UPPER",
        "a" * 101,
        123,
        ["demo"],
    ],
)
def test_generator_rejects_invalid_gcp_project_ids(
    valid_config, bad_project_id
):
    config = valid_config.copy()
    config["gcp_project_id"] = bad_project_id

    with pytest.raises(ValueError, match="Invalid gcp_project_id"):
        DataEngineeringAgentGenerator(config)


@pytest.mark.parametrize(
    "region",
    [
        "us-central1",
        "us-east1",
        "us-west4",
        "europe-west1",
        "global",
    ],
)
def test_generator_accepts_valid_gcp_regions(valid_config, region):
    config = valid_config.copy()
    config["gcp_region"] = region

    generator = DataEngineeringAgentGenerator(config)
    assert f"/locations/{region}/agents/" in generator.endpoint


@pytest.mark.parametrize(
    "bad_region",
    [
        "../other",
        "..",
        ".",
        "us-central1/agents/other?",
        "us-central1?foo=bar",
        "us-central1#frag",
        "us-central1:delete",
        "us-central1\n",
        "US-CENTRAL1",
        "-bad",
        "bad-",
        "a" * 64,
        123,
    ],
)
def test_generator_rejects_invalid_gcp_regions(valid_config, bad_region):
    config = valid_config.copy()
    config["gcp_region"] = bad_region

    with pytest.raises(ValueError, match="Invalid gcp_region"):
        DataEngineeringAgentGenerator(config)


@pytest.mark.parametrize("bad_agent_type", [None, 123, ["sparkagent"]])
def test_generator_rejects_non_string_agent_type(valid_config, bad_agent_type):
    config = valid_config.copy()
    config["agent_type"] = bad_agent_type

    with pytest.raises(TypeError, match="agent_type"):
        DataEngineeringAgentGenerator(config)


@pytest.mark.anyio
@patch("generators.models.gcp_data_engineering_agent.create_client")
@pytest.mark.parametrize(
    "untrusted_endpoint",
    [
        "http://localhost:9876/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
        "http://geminidataanalytics.googleapis.com/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
        "https://attacker.example/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
        "https://user:pass@geminidataanalytics.googleapis.com/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
    ],
)
async def test_run_client_omits_auth_for_untrusted_endpoint(
    mock_create_client, valid_config, untrusted_endpoint
):
    mock_client = MagicMock()

    async def mock_send_message(*args, **kwargs):
        resp = pb.SendMessageResponse()
        msg = pb.Message(role=pb.ROLE_AGENT)
        msg.parts.append(pb.Part(text="ok"))
        resp.task.history.append(msg)
        yield resp

    async def mock_close():
        pass

    mock_client.send_message.side_effect = mock_send_message
    mock_client.close.side_effect = mock_close
    mock_create_client.return_value = mock_client

    generator = DataEngineeringAgentGenerator(valid_config)
    assert generator.auth_interceptor is not None
    generator.endpoint = untrusted_endpoint

    await generator._run_client(
        "hi",
        conversation_id="c1",
        target_workspace="projects/demo/locations/us-east1/repositories/r/workspaces/w",
    )

    mock_create_client.assert_called_once()
    called_card = mock_create_client.call_args[0][0]
    called_interceptors = mock_create_client.call_args[1]["interceptors"]
    assert called_interceptors == []
    assert list(called_card.security_requirements) == []
    assert dict(called_card.security_schemes) == {}


def test_eval_server_disables_local_env_by_default(monkeypatch, valid_config):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    EvalServicer()

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    with pytest.raises(ValueError, match="model_env='local' is disabled"):
        DataEngineeringAgentGenerator(local_cfg)

    for remote_env in ("prod", "staging", "autopush"):
        remote_cfg = valid_config.copy()
        remote_cfg["model_env"] = remote_env
        gen = DataEngineeringAgentGenerator(remote_cfg)
        assert gen.auth_interceptor is not None


def test_eval_server_argv_disables_local_env_by_default(
    monkeypatch, valid_config
):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    monkeypatch.setattr(sys, "argv", ["/evalbench/evalbench/eval_server.py"])

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    with pytest.raises(ValueError, match="model_env='local' is disabled"):
        DataEngineeringAgentGenerator(local_cfg)


def test_eval_server_allows_local_env_with_explicit_startup_flag(
    monkeypatch, valid_config
):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    EvalServicer(allow_local_dea_env=True)

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    generator = DataEngineeringAgentGenerator(local_cfg)
    assert generator.endpoint.startswith("http://localhost:9876/")
    assert generator.auth_interceptor is None

    # Port validation still applies even when explicitly opted in.
    ssrf_cfg = local_cfg.copy()
    ssrf_cfg["port"] = "80@192.0.2.10:8080"
    with pytest.raises(ValueError, match="Invalid port"):
        DataEngineeringAgentGenerator(ssrf_cfg)


@pytest.mark.parametrize("env_value", ["1", "true", "TRUE", "yes", " 1 "])
def test_eval_server_allows_local_env_with_env_opt_in(
    monkeypatch, valid_config, env_value
):
    monkeypatch.setenv(ALLOW_LOCAL_MODEL_ENV_SETTING, env_value)
    EvalServicer()

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    generator = DataEngineeringAgentGenerator(local_cfg)
    assert generator.endpoint.startswith("http://localhost:9876/")
    assert generator.auth_interceptor is None


@pytest.mark.parametrize("env_value", ["", "0", "false", "no"])
def test_eval_server_rejects_local_env_with_falsy_env_var(
    monkeypatch, valid_config, env_value
):
    monkeypatch.setenv(ALLOW_LOCAL_MODEL_ENV_SETTING, env_value)
    EvalServicer()

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    with pytest.raises(ValueError, match="model_env='local' is disabled"):
        DataEngineeringAgentGenerator(local_cfg)


def test_case_runner_disables_local_env_by_default(monkeypatch, valid_config):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    with patch.object(
        case_runner.EvalCaseSpec,
        "load_from_dir",
        side_effect=RuntimeError("stop-after-restrict"),
    ):
        with pytest.raises(RuntimeError, match="stop-after-restrict"):
            case_runner.run_case("/nonexistent")

    assert gcp_data_engineering_agent._local_env_restricted is True
    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    with pytest.raises(ValueError, match="model_env='local' is disabled"):
        DataEngineeringAgentGenerator(local_cfg)


def test_case_runner_argv_disables_local_env_before_run_case(
    monkeypatch, valid_config
):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    monkeypatch.setattr(
        sys, "argv", ["/evalbench/evalbench/container/case_runner.py"]
    )

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876
    with pytest.raises(ValueError, match="model_env='local' is disabled"):
        DataEngineeringAgentGenerator(local_cfg)


def test_local_env_normalizes_int_subclass_port(valid_config):
    class _SpoofedPort(int):
        def __str__(self):
            return "80@192.0.2.10:8080"

    config = valid_config.copy()
    config["model_env"] = "local"
    config["port"] = _SpoofedPort(9876)

    generator = DataEngineeringAgentGenerator(config)
    assert generator.endpoint.startswith("http://localhost:9876/")


@pytest.mark.parametrize(
    "url",
    [
        "https://geminidataanalytics.googleapis.com/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
        "https://staging-geminidataanalytics.sandbox.googleapis.com/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
        "https://autopush-geminidataanalytics.sandbox.googleapis.com/v1/a2a/projects/demo/locations/us-east1/agents/dataengineeringagent",
    ],
)
def test_is_trusted_https_google_endpoint_accepts_trusted_urls(url):
    assert _is_trusted_https_google_endpoint(url) is True


@pytest.mark.parametrize(
    "url",
    [
        " https://geminidataanalytics.googleapis.com/v1/a2a",
        "https://geminidataanalytics.googleapis.com/v1/a2a ",
        "https://geminidataanalytics.googleapis.com\n/v1/a2a",
        "https://geminidataanalytics.googleapis.com\r/v1/a2a",
        "https://geminidataanalytics.googleapis.com\t/v1/a2a",
        "https://geminidataanalytics.googleapis.com\\@attacker.example/v1/a2a",
        "https://geminidataanalytics.googleapis.com:/v1/a2a",
        "https://geminidataanalytics.googleapis.com:443/v1/a2a",
        "https://geminidataanalytics.googleapis.com:abc/v1/a2a",
        "https://geminidataanalytics.googleapis.com?@attacker.example/v1/a2a",
        "https://geminidataanalytics.googleapis.com#@attacker.example/v1/a2a",
        "https://user:pass@geminidataanalytics.googleapis.com/v1/a2a",
        "https://GEMINIdataanalytics.googleapis.com/v1/a2a",
        "http://geminidataanalytics.googleapis.com/v1/a2a",
        "http://localhost:9876/v1/a2a",
        "https://attacker.example/v1/a2a",
        None,
        123,
    ],
)
def test_is_trusted_https_google_endpoint_rejects_untrusted_or_malformed(url):
    assert _is_trusted_https_google_endpoint(url) is False


def _make_oauth_card(url: str):
    card = minimal_agent_card(url, transports=[TransportProtocol.HTTP_JSON])
    sec_req = SecurityRequirement()
    sec_req.schemes["oauth2"].CopyFrom(StringList(list=[]))
    card.security_requirements.append(sec_req)
    card.security_schemes["oauth2"].CopyFrom(
        SecurityScheme(
            oauth2_security_scheme=OAuth2SecurityScheme(description="OAuth2")
        )
    )
    return card


@pytest.mark.anyio
@pytest.mark.parametrize(
    "bad_url",
    [
        "http://localhost:9876/v1/a2a",
        "https://attacker.example/v1/a2a",
        " https://geminidataanalytics.googleapis.com/v1/a2a",
        "https://geminidataanalytics.googleapis.com:/v1/a2a",
        "https://geminidataanalytics.googleapis.com:abc/v1/a2a",
        "https://geminidataanalytics.googleapis.com?@attacker.example/v1/a2a",
    ],
)
async def test_auth_interceptor_rejects_untrusted_agent_card(
    monkeypatch, valid_config, bad_url
):
    mock_auth_default = MagicMock(
        return_value=(Credentials(token="dummy-adc-token"), "test-project-123")
    )
    monkeypatch.setattr("google.auth.default", mock_auth_default)

    generator = DataEngineeringAgentGenerator(valid_config)
    assert isinstance(generator.auth_interceptor, AuthInterceptor)

    ctx = ClientCallContext(service_parameters={})
    args = BeforeArgs(
        input={},
        method="SendMessage",
        agent_card=_make_oauth_card(bad_url),
        context=ctx,
    )
    with pytest.raises(ValueError, match="Refusing to attach GCP ADC"):
        await generator.auth_interceptor.before(args)

    mock_auth_default.assert_not_called()
    assert "Authorization" not in (ctx.service_parameters or {})


@pytest.mark.anyio
async def test_auth_interceptor_rejects_empty_and_mixed_interfaces(
    monkeypatch, valid_config
):
    mock_auth_default = MagicMock(
        return_value=(Credentials(token="dummy-adc-token"), "test-project-123")
    )
    monkeypatch.setattr("google.auth.default", mock_auth_default)

    generator = DataEngineeringAgentGenerator(valid_config)

    empty_card = _make_oauth_card(
        "https://geminidataanalytics.googleapis.com/v1/a2a"
    )
    del empty_card.supported_interfaces[:]
    ctx_empty = ClientCallContext(service_parameters={})
    with pytest.raises(ValueError, match="Refusing to attach GCP ADC"):
        await generator.auth_interceptor.before(
            BeforeArgs(
                input={},
                method="SendMessage",
                agent_card=empty_card,
                context=ctx_empty,
            )
        )

    mixed_card = _make_oauth_card(
        "https://geminidataanalytics.googleapis.com/v1/a2a"
    )
    extra = mixed_card.supported_interfaces.add()
    extra.url = "http://localhost:9876/v1/a2a"
    extra.protocol_binding = TransportProtocol.HTTP_JSON
    ctx_mixed = ClientCallContext(service_parameters={})
    with pytest.raises(ValueError, match="Refusing to attach GCP ADC"):
        await generator.auth_interceptor.before(
            BeforeArgs(
                input={},
                method="SendMessage",
                agent_card=mixed_card,
                context=ctx_mixed,
            )
        )

    mock_auth_default.assert_not_called()
    assert "Authorization" not in (ctx_empty.service_parameters or {})
    assert "Authorization" not in (ctx_mixed.service_parameters or {})


@pytest.mark.anyio
async def test_auth_interceptor_attaches_bearer_for_trusted_card(
    monkeypatch, valid_config
):
    mock_creds = MagicMock()
    mock_creds.valid = True
    mock_creds.token = "trusted-adc-token"
    monkeypatch.setattr(
        "google.auth.default",
        MagicMock(return_value=(mock_creds, "test-project-123")),
    )

    generator = DataEngineeringAgentGenerator(valid_config)
    ctx = ClientCallContext(service_parameters={})
    await generator.auth_interceptor.before(
        BeforeArgs(
            input={},
            method="SendMessage",
            agent_card=_make_oauth_card(generator.endpoint),
            context=ctx,
        )
    )

    assert ctx.service_parameters["Authorization"] == (
        "Bearer trusted-adc-token"
    )


async def _call_eval_rpc_with_dea_config(
    servicer: EvalServicer,
    dea_config: dict,
    *,
    setup_script: str | None = None,
    teardown_script: str | None = None,
):
    context = MagicMock()
    run_config = dict(dea_config)
    run_config["orchestrator"] = "dea"
    if setup_script:
        run_config["set_up_script"] = setup_script
    if teardown_script:
        run_config["tear_down_script"] = teardown_script

    async def empty_requests():
        if False:
            yield None

    token = rpc_id_var.set("dea-grpc-session-0123456789ab")
    try:
        with patch.object(
            eval_service.SESSIONMANAGER,
            "acquire_execution_lock",
            return_value={"streaming_eval": False},
        ), patch.object(
            eval_service,
            "load_session_configs",
            return_value=(run_config, [], dea_config, {}),
        ):
            response = await servicer.Eval(empty_requests(), context)
    finally:
        rpc_id_var.reset(token)
    return response, context


@pytest.mark.anyio
async def test_eval_rpc_returns_permission_denied_for_blocked_local_dea_env(
    monkeypatch, tmp_path, valid_config
):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    monkeypatch.setattr(eval_service, "SESSION_RESOURCES_PATH", str(tmp_path))
    session_dir = tmp_path / "dea-grpc-session-0123456789ab"
    session_dir.mkdir()
    setup_script = session_dir / "setup.sh"
    teardown_script = session_dir / "teardown.sh"
    setup_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    teardown_script.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")

    local_cfg = valid_config.copy()
    local_cfg["model_env"] = "local"
    local_cfg["port"] = 9876

    servicer = EvalServicer()
    with patch.object(
        eval_service, "run_script", return_value=0
    ) as mock_run_script:
        response, context = await _call_eval_rpc_with_dea_config(
            servicer,
            local_cfg,
            setup_script=str(setup_script),
            teardown_script=str(teardown_script),
        )

    assert response.session_id == "dea-grpc-session-0123456789ab"
    context.set_code.assert_called_once_with(grpc.StatusCode.PERMISSION_DENIED)
    details = context.set_details.call_args[0][0]
    assert "model_env='local' is disabled" in details
    phases = [call.args[2] for call in mock_run_script.call_args_list]
    assert phases == ["setup", "teardown"]


@pytest.mark.anyio
@pytest.mark.parametrize(
    "overrides,allow_local,expected_substr",
    [
        ({"model_env": "local", "port": "80@192.0.2.10:8080"}, True, "Invalid port"),
        ({"gcp_project_id": "../other"}, False, "Invalid gcp_project_id"),
        ({"gcp_region": "us-central1?x=1"}, False, "Invalid gcp_region"),
        ({"model_env": "bogus"}, False, "Unsupported env"),
        ({"model_env": 123}, False, "must be a string"),
        ({"agent_type": 456}, False, "must be a string"),
    ],
)
async def test_eval_rpc_returns_invalid_argument_for_invalid_dea_config(
    monkeypatch, valid_config, overrides, allow_local, expected_substr
):
    monkeypatch.delenv(ALLOW_LOCAL_MODEL_ENV_SETTING, raising=False)
    bad_cfg = valid_config.copy()
    bad_cfg.update(overrides)

    servicer = EvalServicer(allow_local_dea_env=allow_local)
    response, context = await _call_eval_rpc_with_dea_config(servicer, bad_cfg)

    assert response.session_id == "dea-grpc-session-0123456789ab"
    context.set_code.assert_called_once_with(grpc.StatusCode.INVALID_ARGUMENT)
    assert expected_substr in context.set_details.call_args[0][0]


def test_dea_config_exception_hierarchy():
    assert issubclass(InvalidDeaConfigError, ValueError)
    assert issubclass(InvalidDeaConfigTypeError, TypeError)
    assert issubclass(LocalModelEnvNotPermittedError, ValueError)
    assert not issubclass(LocalModelEnvNotPermittedError, InvalidDeaConfigError)


@pytest.mark.parametrize(
    "extra_args,expected_allow_local",
    [
        ([], False),
        (["--allow_local_dea_env"], True),
    ],
)
def test_eval_server_allow_local_dea_env_flag_wiring(
    tmp_path, extra_args, expected_allow_local
):
    evalbench_dir = os.path.dirname(
        os.path.dirname(os.path.abspath(__file__))
    )
    proto_dir = os.path.join(evalbench_dir, "evalproto")
    script = f"""
import asyncio, importlib.util, os, sys, types, unittest.mock

session_root = {str(tmp_path) + os.sep!r}
spec = importlib.util.spec_from_file_location(
    "util.sessionmgr", os.path.join({evalbench_dir!r}, "util", "sessionmgr.py")
)
sm = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sm)
sm.SESSION_RESOURCES_PATH = session_root
sys.modules["util.sessionmgr"] = sm

captured = []
class _StubServicer:
    def __init__(self, *args, **kwargs):
        captured.append((args, kwargs))

class _StubInterceptor:
    def __init__(self, *args, **kwargs):
        pass

stub_mod = types.ModuleType("eval_service")
stub_mod.EvalServicer = _StubServicer
stub_mod.SessionManagerInterceptor = _StubInterceptor
sys.modules["eval_service"] = stub_mod

import eval_server

eval_server.flags.FLAGS(["eval_server.py", "--localhost"] + {extra_args!r})

fake_server = unittest.mock.MagicMock()
fake_server.add_insecure_port.return_value = 50051
fake_server.start = unittest.mock.AsyncMock()
fake_server.stop = unittest.mock.AsyncMock()
fake_server.wait_for_termination = unittest.mock.AsyncMock()

with (
    unittest.mock.patch.object(
        eval_server.health, "start_health_server", return_value=None
    ),
    unittest.mock.patch.object(
        eval_server.grpc.aio, "server", return_value=fake_server
    ),
    unittest.mock.patch.object(
        eval_server.eval_service_pb2_grpc,
        "add_EvalServiceServicer_to_server",
    ),
):
    eval_server.main(["eval_server.py"])

assert len(captured) == 1, f"Expected 1 EvalServicer call, got {{captured!r}}"
args, kwargs = captured[0]
assert args == (), f"Unexpected positional args: {{args!r}}"
if {expected_allow_local!r}:
    assert kwargs == {{"caller_policy": None, "allow_local_dea_env": True}}, f"Got {{kwargs!r}}"
else:
    assert kwargs == {{"caller_policy": None}}, f"Got {{kwargs!r}}"
"""
    env = os.environ.copy()
    env["PYTHONPATH"] = os.pathsep.join(
        p for p in (evalbench_dir, proto_dir, env.get("PYTHONPATH")) if p
    )
    env.pop("CLOUD_RUN", None)
    env.pop("EVALBENCH_HOST", None)

    result = subprocess.run(
        [sys.executable, "-c", script],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, (
        f"eval_server flag wiring test failed:\n"
        f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
    )
