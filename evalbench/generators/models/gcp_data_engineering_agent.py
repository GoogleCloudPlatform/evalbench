import asyncio
import base64
import collections.abc
import concurrent.futures
import datetime
import json
import logging
import os
import re
import sys
import threading
import urllib.parse
import uuid
from typing import Any, Coroutine

from a2a.client import (
    create_client,
    ClientConfig,
    ClientCallContext,
    minimal_agent_card,
)
from a2a.utils import TransportProtocol
from a2a.client.auth import AuthInterceptor, CredentialService
from a2a.types import (
    SecurityRequirement,
    SecurityScheme,
    OAuth2SecurityScheme,
    StringList,
    a2a_pb2 as pb,
)
import google.auth
from google.auth.exceptions import DefaultCredentialsError, RefreshError
from google.auth.transport.requests import Request

from .generator import QueryGenerator
from dataset.dataengineeringagentinput import EvalDeaRequest
# Standardized A2A Extension URIs
CONVERSATION_TOKEN_URI = (
    "https://geminidataanalytics.googleapis.com/a2a/extensions/"
    "conversationtoken/v1"
)
GCP_RESOURCE_URI = (
    "https://geminidataanalytics.googleapis.com/a2a/extensions/"
    "gcpresource/v1"
)
MESSAGE_LEVEL_URI = (
    "https://geminidataanalytics.googleapis.com/a2a/extensions/"
    "messagelevel/v1"
)
INSTRUCTION_URI = (
    "https://geminidataanalytics.googleapis.com/a2a/extensions/"
    "instruction/v1"
)
FINISH_REASON_URI = (
    "https://geminidataanalytics.googleapis.com/a2a/extensions/"
    "finishreason/v1"
)
AGENT_TYPE_URI = (
    "https://geminidataanalytics.googleapis.com/a2a/extensions/"
    "agenttype/v1"
)

# Mapping from agent_type to AGENT_TYPE_URI value
AGENT_TYPE_MAP = {
    "sparkagent": "SPARK_AGENT",
}


# All required A2A Extension Headers combined
ALL_EXTENSIONS = (
    f"{MESSAGE_LEVEL_URI},{INSTRUCTION_URI},{GCP_RESOURCE_URI},"
    f"{CONVERSATION_TOKEN_URI},{FINISH_REASON_URI},{AGENT_TYPE_URI}"
)

logger = logging.getLogger(__name__)


class GcpAdcCredentialService(CredentialService):
    """GCP Application Default Credentials (ADC) service for A2A SDK.

    This provider only services OAuth/OAuth2 schemes.
    Thread-safe and Loop-safe implementation utilizing standard threading.Lock
    and a fast-path check to avoid thread pool overhead for valid tokens.
    """

    def __init__(self):
        self.credentials = None
        self._lock = threading.Lock()

    async def get_credentials(
        self,
        security_scheme_name: str,
        context: ClientCallContext | None,
    ) -> str:
        if security_scheme_name.lower() not in ("oauth", "oauth2"):
            raise ValueError(
                f"GcpAdcCredentialService only services 'oauth' or 'oauth2' "
                f"schemes, got '{security_scheme_name}'"
            )

        try:
            return await asyncio.to_thread(self._get_and_refresh_token)
        except (DefaultCredentialsError, RefreshError) as e:
            logger.error("GCP ADC authentication failed: %s", e)
            raise
        except Exception as e:
            logger.exception(
                "Unexpected error while retrieving GCP ADC credentials: %s", e
            )
            raise

    def _get_and_refresh_token(self) -> str:
        with self._lock:
            if self.credentials is None:
                logger.debug(
                    "Initializing GCP Application Default Credentials."
                )
                credentials, _ = google.auth.default(
                    scopes=["https://www.googleapis.com/auth/cloud-platform"]
                )
                self.credentials = credentials

            if not self.credentials.valid:
                logger.debug(
                    "GCP ADC token is invalid or expired. Refreshing..."
                )
                self.credentials.refresh(Request())

            token_val = self.credentials.token
            if not token_val:
                raise ValueError(
                    "GCP ADC token is empty after retrieval/refresh."
                )

            return token_val


def _is_iterable(obj: Any) -> bool:
    """Safely checks if an object is iterable, excluding strings and bytes."""
    if isinstance(obj, (str, bytes)):
        return False
    try:
        iter(obj)
        return True
    except TypeError:
        return False


def _extract_message_text(msg: Any) -> str:
    """Extracts agent message text from a single Message object."""
    if getattr(msg, "role", None) != pb.ROLE_AGENT:
        return ""

    msg_level = ""
    if hasattr(msg, "metadata") and MESSAGE_LEVEL_URI in msg.metadata:
        msg_level = msg.metadata[MESSAGE_LEVEL_URI]

    if msg_level in ["DEBUG", "WARNING", "INFO"]:
        return ""

    text = ""
    if hasattr(msg, "parts"):
        for part in msg.parts:
            if getattr(part, "text", None):
                text += part.text
    return text


def _find_agent_text_recursive(obj: Any) -> str:
    """Recursively searches obj to find and accumulate agent texts."""
    texts = []

    self_text = _extract_message_text(obj)
    if self_text:
        texts.append(self_text)

    # 1. Handle dict-like mappings by traversing their values
    if isinstance(obj, collections.abc.Mapping):
        for val in obj.values():
            text = _find_agent_text_recursive(val)
            if text:
                texts.append(text)
        return "\n\n".join(texts)

    # 2. Handle iterables (exclude string/bytes)
    if _is_iterable(obj):
        for item in obj:
            text = _find_agent_text_recursive(item)
            if text:
                texts.append(text)
        return "\n\n".join(texts)

    # 3. Handle standard Protobuf Messages via ListFields
    elif hasattr(obj, "ListFields"):
        try:
            for field_desc, field_value in obj.ListFields():
                text = _find_agent_text_recursive(field_value)
                if text:
                    texts.append(text)
        except Exception:
            pass
        return "\n\n".join(texts)

    # 4. Fallback for other standard objects
    elif hasattr(obj, "__dict__"):
        for val in obj.__dict__.values():
            text = _find_agent_text_recursive(val)
            if text:
                texts.append(text)
        return "\n\n".join(texts)

    return "\n\n".join(texts)


def _find_json_objects(
    text: str,
) -> collections.abc.Iterable[dict[str, Any]]:
    """Finds top-level JSON objects starting with {"id": in text."""
    decoder = json.JSONDecoder()
    for match in re.finditer(r'\{"id":', text):
        start = match.start()
        try:
            obj, _ = decoder.raw_decode(text, start)
            if isinstance(obj, dict):
                yield obj
        except json.JSONDecodeError:
            continue


def _extract_tool_details_from_token(
    token_str: str,
) -> list[dict[str, Any]]:
    """Extracts tool execution details from A2A conversation token."""
    if not token_str:
        return []

    cleaned_token_str = re.sub(r"[^A-Za-z0-9+/=]", "", token_str)

    try:
        decoded_bytes = base64.b64decode(cleaned_token_str)
        decoded_str = decoded_bytes.decode("utf-8", errors="ignore")
    except (ValueError, UnicodeDecodeError) as e:
        logger.exception("Failed to decode token: %s", e)
        return []

    calls = {}
    responses = {}

    for js in _find_json_objects(decoded_str):
        content = js.get("content", {})
        if not isinstance(content, dict):
            continue
        parts = content.get("parts")
        if not isinstance(parts, list):
            continue
        for part in parts:
            if not isinstance(part, dict):
                continue
            if "functionCall" in part:
                fc = part["functionCall"]
                fc_id = fc.get("id")
                if fc_id:
                    calls[fc_id] = {
                        "id": fc_id,
                        "name": fc["name"],
                        "params": fc.get("args", {}),
                        "output": {},
                        "fail": 0,
                    }
            if "functionResponse" in part:
                fr = part["functionResponse"]
                fr_id = fr.get("id")
                if fr_id:
                    responses[fr_id] = fr.get("response", {})

    # Match calls and responses to determine failure and store output
    for fr_id, resp_payload in responses.items():
        if fr_id in calls:
            calls[fr_id]["output"] = resp_payload
            if isinstance(resp_payload, dict):
                if resp_payload.get("error") or resp_payload.get("errors"):
                    calls[fr_id]["fail"] = 1
            elif isinstance(resp_payload, str):
                if "error" in resp_payload.lower():
                    calls[fr_id]["fail"] = 1

    return list(calls.values())


# Environment variable that permits model_env='local' in restricted server
# processes (eval_server and containerized case_runner).
ALLOW_LOCAL_MODEL_ENV_SETTING = "EVALBENCH_ALLOW_LOCAL_DEA_ENV"

_DEFAULT_LOCAL_PORT = 9876
_MAX_GCP_PROJECT_ID_LENGTH = 100

_REMOTE_ENV_HOSTS = {
    "staging": (
        "https://staging-geminidataanalytics.sandbox.googleapis.com"
    ),
    "autopush": (
        "https://autopush-geminidataanalytics.sandbox.googleapis.com"
    ),
    "prod": "https://geminidataanalytics.googleapis.com",
}

_TRUSTED_HTTPS_HOSTS = frozenset(
    urllib.parse.urlsplit(url).hostname for url in _REMOTE_ENV_HOSTS.values()
)

# Strict ASCII integer port (no sign, whitespace, underscore, or leading zero).
_LOCAL_PORT_RE = re.compile(r"\A[1-9][0-9]{0,4}\Z")

# Valid GCP project ID, numeric project number, or domain-scoped project ID
# (e.g. 'example.com:my-project'). Forbids path separators, '..', '?', '#', '@',
# '%', whitespace, and control characters.
_GCP_PROJECT_ID_RE = re.compile(
    r"\A(?:(?:[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\.)+[a-z]{2,}:)?"
    r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?\Z"
)

# Valid GCP location/region identifier (e.g. 'us-central1', 'global').
_GCP_REGION_RE = re.compile(r"\A[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\Z")

# Set by EvalServicer and container case_runner because their configs come
# from remote clients.
_local_env_restricted = False
_local_env_allowed_by_flag = False


def configure_server_local_model_env(*, allow_local: bool = False) -> None:
    """Configures whether model_env='local' is permitted in a server process.

    The eval server and containerized case runner call this because their
    configs come from a client. Developers running a local server can opt in
    via --allow_local_dea_env or EVALBENCH_ALLOW_LOCAL_DEA_ENV=1.
    """
    global _local_env_restricted, _local_env_allowed_by_flag
    _local_env_restricted = True
    _local_env_allowed_by_flag = bool(allow_local)


def restrict_local_model_env() -> None:
    """Disables model_env='local' in this process unless opted in via env."""
    configure_server_local_model_env(allow_local=False)


def _is_running_on_eval_server() -> bool:
    """Returns True when running under eval_server or a restricted runner."""
    if _local_env_restricted:
        return True
    return bool(
        sys.argv
        and sys.argv[0].endswith(("eval_server.py", "case_runner.py"))
    )


def _is_local_model_env_allowed() -> bool:
    """Returns True if model_env='local' is permitted in this process."""
    if not _is_running_on_eval_server():
        return True
    if _local_env_allowed_by_flag:
        return True
    return (
        os.environ.get(ALLOW_LOCAL_MODEL_ENV_SETTING, "").strip().lower()
        in ("1", "true", "yes")
    )


class InvalidDeaConfigError(ValueError):
    """Raised when DataEngineeringAgentGenerator receives invalid config."""


class InvalidDeaConfigTypeError(TypeError):
    """Raised when a DEA generator config key has an invalid type."""


class LocalModelEnvNotPermittedError(ValueError):
    """Raised when model_env='local' is blocked in a restricted process."""


def _validate_local_port(raw_port: Any) -> int:
    """Validates and returns a TCP port in 1..65535 for model_env='local'."""
    if isinstance(raw_port, bool):
        raise InvalidDeaConfigError(
            f"Invalid port {raw_port!r}: must be an integer between 1 and "
            "65535."
        )
    if isinstance(raw_port, int):
        port = int(raw_port)
    elif isinstance(raw_port, str) and _LOCAL_PORT_RE.fullmatch(raw_port):
        port = int(raw_port)
    else:
        raise InvalidDeaConfigError(
            f"Invalid port {raw_port!r}: must be an integer between 1 and "
            "65535."
        )
    if not (1 <= port <= 65535):
        raise InvalidDeaConfigError(
            f"Invalid port {raw_port!r}: must be an integer between 1 and "
            "65535."
        )
    return port


def _validate_gcp_project_id(project_id: Any) -> str:
    """Validates gcp_project_id before interpolating it into the endpoint."""
    if not project_id:
        raise InvalidDeaConfigError(
            "Configuration key 'gcp_project_id' is required for "
            "DataEngineeringAgentGenerator."
        )
    if (
        not isinstance(project_id, str)
        or len(project_id) > _MAX_GCP_PROJECT_ID_LENGTH
        or not _GCP_PROJECT_ID_RE.fullmatch(project_id)
    ):
        raise InvalidDeaConfigError(
            f"Invalid gcp_project_id {project_id!r}: must be a valid GCP "
            "project identifier."
        )
    return project_id


def _validate_gcp_region(region: Any) -> str:
    """Validates gcp_region before interpolating it into the endpoint."""
    if not region:
        raise InvalidDeaConfigError(
            "Configuration key 'gcp_region' is required for "
            "DataEngineeringAgentGenerator."
        )
    if not isinstance(region, str) or not _GCP_REGION_RE.fullmatch(region):
        raise InvalidDeaConfigError(
            f"Invalid gcp_region {region!r}: must contain only lowercase "
            "letters, digits, and hyphens."
        )
    return region


def _is_trusted_https_google_endpoint(url: Any) -> bool:
    """Returns True only for strict HTTPS URLs targeting allowlisted GDA hosts."""
    if not isinstance(url, str) or not url.startswith("https://"):
        return False
    if any(ord(ch) <= 0x20 or ord(ch) == 0x7F or ch == "\\" for ch in url):
        return False
    parsed = urllib.parse.urlsplit(url)
    return (
        parsed.scheme == "https"
        and parsed.netloc in _TRUSTED_HTTPS_HOSTS
        and not parsed.query
        and not parsed.fragment
    )


class _TrustedHostAuthInterceptor(AuthInterceptor):
    """AuthInterceptor that attaches GCP ADC tokens only to trusted GDA hosts."""

    async def before(self, args: Any) -> None:
        agent_card = getattr(args, "agent_card", None)
        interfaces = (
            list(agent_card.supported_interfaces)
            if agent_card is not None
            else []
        )
        if not interfaces or not all(
            _is_trusted_https_google_endpoint(iface.url)
            for iface in interfaces
        ):
            raise ValueError(
                "Refusing to attach GCP ADC credentials for untrusted or "
                "non-HTTPS agent endpoint."
            )
        await super().before(args)


class DataEngineeringAgentGenerator(QueryGenerator):
    """Data Engineering Agent (DEA) Query Generator using the A2A SDK."""

    def __init__(self, querygenerator_config: dict[str, Any]):
        """Initializes the DataEngineeringAgentGenerator with config.

        Args:
            querygenerator_config: Configuration dictionary containing
              'endpoint' and 'target_workspace' settings.
        """
        super().__init__(querygenerator_config)
        self.name = "data_engineering_agent"
        env_val = querygenerator_config.get("model_env")

        if not isinstance(env_val, str):
            raise InvalidDeaConfigTypeError(
                "Configuration key 'model_env' must be a string, "
                f"got {type(env_val).__name__}."
            )
        env = env_val.lower()

        agent_type_val = querygenerator_config.get(
            "agent_type", "dataengineeringagent"
        )
        if not isinstance(agent_type_val, str):
            raise InvalidDeaConfigTypeError(
                "Configuration key 'agent_type' must be a string, "
                f"got {type(agent_type_val).__name__}."
            )
        self.agent_type = agent_type_val.lower()
        match self.agent_type:
            case "dataengineeringagent":
                self.agent_type_uri = None
            case "sparkagent":
                self.agent_type_uri = AGENT_TYPE_MAP.get(self.agent_type)
            case _:
                raise InvalidDeaConfigError(
                    f"Unsupported agent_type '{self.agent_type}'. "
                    "Must be 'dataengineeringagent' or 'sparkagent'."
                )

        gcp_project_id = _validate_gcp_project_id(
            querygenerator_config.get("gcp_project_id", "")
        )
        gcp_region = _validate_gcp_region(
            querygenerator_config.get("gcp_region", "")
        )

        self.auth_interceptor: AuthInterceptor | None = None
        if env == "local":
            if not _is_local_model_env_allowed():
                raise LocalModelEnvNotPermittedError(
                    "model_env='local' is disabled on eval_server. Start the "
                    "server with --allow_local_dea_env or set "
                    f"{ALLOW_LOCAL_MODEL_ENV_SETTING}=1 to opt in for local "
                    "development."
                )
            port = _validate_local_port(
                querygenerator_config.get("port", _DEFAULT_LOCAL_PORT)
            )
            host = f"http://localhost:{port}"
        elif env in _REMOTE_ENV_HOSTS:
            host = _REMOTE_ENV_HOSTS[env]
            self.auth_interceptor = _TrustedHostAuthInterceptor(
                GcpAdcCredentialService()
            )
        else:
            raise InvalidDeaConfigError(
                f"Unsupported env: '{env}'. "
                "Expected 'local', 'staging', 'autopush', or 'prod'."
            )

        self.endpoint = (
            f"{host}/v1/a2a/projects/{gcp_project_id}/"
            f"locations/{gcp_region}/agents/{self.agent_type}"
        )

        # Cache to maintain conversation-isolated ConversationTokens
        # thread-safely in memory
        self._conversation_token_cache: dict[str, str] = {}
        self._token_lock = threading.Lock()

        if self.auth_interceptor is not None:
            logger.info(
                "A2A AuthInterceptor successfully configured with "
                "GcpAdcCredentialService."
            )
        else:
            logger.info(
                "Using local non-HTTPS endpoint without GCP ADC "
                "authentication."
            )

    def generate_internal(self, prompt: EvalDeaRequest) -> EvalDeaRequest:
        """Entry point that integrates with DataEngineeringAgentEvaluator."""
        prompt_text = prompt.nl_prompt
        conversation_id = prompt.id
        target_workspace = getattr(prompt, "gcp_resource_id", None)

        if not target_workspace:
            raise ValueError(
                "gcp_resource_id is missing from prompt object. "
                "Ensure Dataform workspace coordinates are configured "
                "in the evaluator."
            )

        coro = self._run_client(
            prompt_text,
            conversation_id=conversation_id,
            target_workspace=target_workspace,
        )

        try:
            reply_text, new_token = self.run_async(coro)
            prompt.generated_nl_response = reply_text
            if new_token:
                all_tools = _extract_tool_details_from_token(new_token)
                this_turn_tools = [
                    t for t in all_tools
                    if t.get("id") and t["id"] not in prompt.seen_tool_ids
                ]
                if not any(t.get("id") for t in all_tools):
                    this_turn_tools = all_tools

                prompt.seen_tool_ids.update(
                    t["id"] for t in all_tools if t.get("id")
                )
                prompt.this_turn_tool_details = this_turn_tools
                tool_names = [t["name"] for t in all_tools]
                prompt.accumulated_tools = list(
                    dict.fromkeys([*prompt.accumulated_tools, *tool_names])
                )
        except Exception:
            logger.exception("A2A SDK messaging error")
            raise
        return prompt

    async def _run_client(
        self,
        prompt: str,
        conversation_id: str | None,
        target_workspace: str,
    ) -> tuple[str, str]:
        """Core asynchronous A2A SDK connection loop."""
        # Configure Client in standard Non-Streaming Mode
        config = ClientConfig(
            supported_protocol_bindings=[
                TransportProtocol.HTTP_JSON,
            ],
            streaming=False
        )

        agent_card = minimal_agent_card(
            self.endpoint,
            transports=[TransportProtocol.HTTP_JSON]
        )

        interceptors: list[AuthInterceptor] = []
        if (
            self.auth_interceptor is not None
            and _is_trusted_https_google_endpoint(self.endpoint)
        ):
            security_req = SecurityRequirement()
            security_req.schemes["oauth2"].CopyFrom(StringList(list=[]))
            agent_card.security_requirements.append(security_req)

            scheme = SecurityScheme(
                oauth2_security_scheme=OAuth2SecurityScheme(
                    description="OAuth2 for GCP authentication"
                )
            )
            agent_card.security_schemes["oauth2"].CopyFrom(scheme)
            interceptors.append(self.auth_interceptor)

        # Enforce legacy v0.3 protocol version to trigger compatibility
        # transport layers
        for interface in agent_card.supported_interfaces:
            interface.protocol_version = "0.3"

        client = await create_client(
            agent_card,
            client_config=config,
            interceptors=interceptors,
        )

        if not conversation_id:
            conversation_id = f"conv-{uuid.uuid4()}"

        message_req = pb.SendMessageRequest(
            message=pb.Message(
                message_id=str(uuid.uuid4()),
                role=pb.ROLE_USER,
                context_id=conversation_id,
                parts=[pb.Part(text=prompt)]
            )
        )

        # Configure GCP Resource extension
        message_req.metadata[GCP_RESOURCE_URI] = {
            "gcpResourceId": target_workspace
        }
        # Configure Agent Type extension
        if self.agent_type_uri:
            message_req.metadata[AGENT_TYPE_URI] = self.agent_type_uri

        # Handle ConversationToken state memory thread-safely
        conversation_token = ""
        with self._token_lock:
            conversation_token = self._conversation_token_cache.get(
                conversation_id, ""
            )
        if conversation_token:
            message_req.metadata[CONVERSATION_TOKEN_URI] = conversation_token

        context = ClientCallContext(
            timeout=300.0,
            service_parameters={
                "A2A-Extensions": ALL_EXTENSIONS
            }
        )

        reply_text = ""
        new_conversation_token = ""

        try:
            async for resp in client.send_message(
                message_req, context=context
            ):
                extracted_text = self._extract_reply_text(resp)
                if extracted_text:
                    # We use non-streaming mode. The A2A SDK does one call,
                    # gets the complete response, and yields it once.
                    # Overwriting works because the loop runs only once.
                    reply_text = extracted_text

                # Extract Conversation Token
                if (
                    resp.HasField("task")
                    and CONVERSATION_TOKEN_URI in resp.task.metadata
                ):
                    new_conversation_token = resp.task.metadata[
                        CONVERSATION_TOKEN_URI
                    ]
        except Exception as e:
            self._log_api_error_details(e)
            raise
        finally:
            await client.close()

        # Cache the new token thread-safely
        if new_conversation_token:
            with self._token_lock:
                self._conversation_token_cache[
                    conversation_id
                ] = new_conversation_token

        return reply_text.strip(), new_conversation_token

    @staticmethod
    def run_async(coro: Coroutine[Any, Any, Any]) -> Any:
        """Safely runs an async coroutine in a synchronous context.

        Handles cases where an event loop is already running (e.g., in Jupyter
        notebooks or nested async environments) by offloading to a thread.
        """
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None

        if loop is not None and loop.is_running():
            # Run in a separate thread to avoid "Event loop is already running"
            ThreadPoolExecutor = concurrent.futures.ThreadPoolExecutor
            with ThreadPoolExecutor(max_workers=1) as executor:
                future = executor.submit(asyncio.run, coro)
                return future.result()
        else:
            return asyncio.run(coro)

    @staticmethod
    def _extract_reply_text(resp: pb.SendMessageResponse) -> str:
        """Extracts user-facing agent response text.

        Filters out internal logs.
        """
        try:
            return _find_agent_text_recursive(resp)
        except Exception as e:
            logger.exception(
                "Failed to parse message text from response: %s", e
            )
            return ""

    @staticmethod
    def _log_api_error_details(e: Exception) -> None:
        """Extracts and logs detailed error messages from API exceptions."""
        try:
            if hasattr(e, "response") and e.response is not None:
                response = e.response
                status_code = getattr(response, "status_code", "unknown")
                response_text = getattr(response, "text", "")

                error_msg = f"API Error (Status {status_code})"
                if response_text:
                    try:
                        body = json.loads(response_text)
                        if isinstance(body, dict):
                            inner_error = body.get("error")
                            if (
                                isinstance(inner_error, dict)
                                and "message" in inner_error
                            ):
                                error_msg += f": {inner_error['message']}"
                            elif "message" in body:
                                error_msg += f": {body['message']}"
                            elif "error_description" in body:
                                error_msg += f": {body['error_description']}"
                            else:
                                error_msg += f": {response_text}"
                        else:
                            error_msg += f": {response_text}"
                    except json.JSONDecodeError:
                        error_msg += f": {response_text}"
                logger.exception(error_msg)
                return

            logger.exception("API Unexpected connection error: %s", e)
        except Exception as parse_err:
            logger.exception(
                "Failed to parse API error details: %s", parse_err
            )
