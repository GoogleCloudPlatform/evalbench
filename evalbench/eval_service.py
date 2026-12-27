"""A gRPC servicer that handles EvalService requests."""

import asyncio
import concurrent.futures
import json
import math
import os
import stat
from collections.abc import AsyncIterator
from typing import AsyncGenerator

from absl import logging
from typing import Any, Awaitable, Callable, Optional
import contextlib
import contextvars
import functools
import yaml
import grpc
import pathlib
import queue
from dataset.dataset import load_json
from dataset import evalinput
from evaluator import get_orchestrator, get_streaming_orchestrator
from evaluator.streamingorchestrator import StreamingOrchestrator

import reporting.report as report
from reporting import get_reporters
import reporting.analyzer as analyzer
import reporting.runstats as runstats
from util.config import (
    InvalidContainerModelError,
    allow_yaml_env_var,
    update_google3_relative_paths,
    set_session_configs,
    config_to_df,
    redact_secrets,
)
from util.config import with_agent_version, with_containerization_override
from util.config import get_script_timeout
from util import callerauth
from util import class_loader
from util import netguard
from util import secretauth
from util.dataform_workspace import enforce_dynamic_dataform_repositories
from util import get_SessionManager
from util.scriptrunner import (
    run_script,
    server_script_env_names,
    TIMEOUT_RETURN_CODE,
)
import sys
from util.sessionmgr import (
    SESSION_RESOURCES_PATH,
    SessionActiveError,
    safe_resource_path,
    safe_script_path,
    validate_session_id,
)
from util.eval_executor import EvalExecutor, get_container_eval_executor, get_eval_executor
from container.cancellation import new_rpc_token
from container.config import (
    CONTAINERIZATION_ENABLED_ENV,
    MAX_SLOT_WAIT_ENV,
    containerization_requested,
    is_containerization_allowed,
    max_slot_wait_from_env,
    reject_server_owned_settings,
)
from container.pool_router import SlotWaitTimedOut
from container.spec import (
    MAX_SHIPPED_RESOURCE_BYTES,
    MODEL_CONFIG_KEYS,
    SESSION_ROOTS,
    partition_scorers,
)
from scorers.score import configured_host_scorers
from dataset.dataset import (
    MAX_DATASET_FILE_BYTES,
    load_dataset_from_json,
    server_env_names,
)

# protoc generates flat imports in eval_service_pb2_grpc (e.g. import
# eval_agent_pb2). Ensure evalproto is in sys.path so stubs resolve cleanly.
_PROTO_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "evalproto")
if _PROTO_DIR not in sys.path:
    sys.path.insert(0, _PROTO_DIR)

from evalproto import (
    eval_request_pb2,
    eval_response_pb2,
    eval_service_pb2_grpc,
    eval_agent_pb2,
)
from util.service import (
    load_session_configs,
    get_dataset_from_request,
)
from generators.models import gcp_data_engineering_agent
from generators.models import mcp_tools
from generators.models.grpc_proxy import PROXY_QUEUES
from generators.models.agent_grpc_proxy import AGENT_GRPC_PROXY_QUEUES

import threading
from util.context import (
    confined_session_dir_var,
    enable_server_session_confinement,
    rpc_id_var,
)
from util.safepath import (
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
    read_confined_text,
    safe_session_path,
)
from util import get_SessionManager


SESSIONMANAGER = get_SessionManager()

# Server default and maximum time limit (in seconds) for set_up_script and
# tear_down_script. Set EVALBENCH_SCRIPT_TIMEOUT_SECONDS to override.
SCRIPT_TIMEOUT_ENV = "EVALBENCH_SCRIPT_TIMEOUT_SECONDS"
DEFAULT_SCRIPT_TIMEOUT_SECONDS = 1800.0


def server_script_timeout_seconds() -> float:
    """Returns the server default and cap for script timeouts in seconds."""
    raw = os.environ.get(SCRIPT_TIMEOUT_ENV, "").strip()
    if not raw:
        return DEFAULT_SCRIPT_TIMEOUT_SECONDS
    try:
        val = float(raw)
    except ValueError as e:
        raise ValueError(
            f"{SCRIPT_TIMEOUT_ENV} must be a positive number of seconds, "
            f"got {raw!r}."
        ) from e
    if not math.isfinite(val) or val <= 0:
        raise ValueError(
            f"{SCRIPT_TIMEOUT_ENV} must be a finite number greater than 0, "
            f"got {raw!r}."
        )
    return val


class EmptyEvalResultError(Exception):
    """Raised when an Eval run produces no result rows — a client/config issue,
    not a server fault. Translated to gRPC FAILED_PRECONDITION."""


class SetUpScriptError(Exception):
    """Raised when set_up_script fails, so that the evaluation does not run on
    a broken set-up. Translated to gRPC FAILED_PRECONDITION."""

    def __init__(self, script_path: str, return_code: int, timeout_seconds: float):
        if return_code == TIMEOUT_RETURN_CODE:
            reason = f"timed out after {timeout_seconds:g}s (script_timeout)"
        else:
            reason = f"failed with return code {return_code}"
        super().__init__(
            f"set_up_script '{script_path}' {reason}. The evaluation did not "
            "run. The script output is in the server log and in "
            "setup_execution.log of the session directory.")


def _run_if_active(
    cancelled: threading.Event, session: dict, fn: Callable[..., Any], *args: Any
) -> Any:
    # Shielding keeps queued futures alive too. Do not start new work for a
    # caller that left while the executor was full.
    if cancelled.is_set() or session.get("tombstone"):
        raise asyncio.CancelledError()
    return fn(*args)


async def _run_script_off_loop(
    script_path: str,
    session_dir: str,
    label: str,
    timeout_seconds: float,
    *,
    executor: EvalExecutor,
    cancelled: threading.Event,
    session: dict,
) -> int:
    """Runs the setup script on the evaluation thread pool.

    run_script blocks until the script exits. A direct call from an RPC
    handler stops the event loop, and every other RPC of the server waits.

    If the RPC is cancelled, the script continues in its thread. The timeout
    is the limit of that time.
    """
    ctx = contextvars.copy_context()
    script = functools.partial(
        run_script, script_path, session_dir, label,
        timeout_seconds=timeout_seconds,
        allowed_env_names=server_script_env_names())
    return await executor.run(ctx.run, _run_if_active, cancelled, session, script)


class ReportingError(RuntimeError):
    """Raised when one or more reporters fail and fail_on_reporting_errors is True.

    Translated to terminal gRPC INTERNAL so downstream clients do not treat
    post-eval reporting failures as retriable UNKNOWN errors.
    """


class ReportingConfigError(ReportingError):
    """Raised when the `reporting` section of a run config is malformed.

    Translated to terminal gRPC INVALID_ARGUMENT.
    """


def _guarded_handler(
    handler: Optional[grpc.RpcMethodHandler],
    guard: Callable[[grpc.aio.ServicerContext], Awaitable[None]],
) -> Optional[grpc.RpcMethodHandler]:
    """Returns a handler of the same RPC kind as `handler` that awaits
    `guard(context)` before the RPC method.

    To reject the RPC, `guard` aborts it. Then the RPC method does not run.

    An RPC method that streams its response must be an async generator, as
    each such method of EvalServicer is.
    """
    if handler is None:
        return None

    def unary_response(method):
        async def guarded(request_or_iterator, context):
            await guard(context)
            return await method(request_or_iterator, context)
        return guarded

    def stream_response(method):
        async def guarded(request_or_iterator, context):
            await guard(context)
            # When gRPC closes this generator, aclosing() closes the RPC
            # method too, so that its `finally` blocks run immediately.
            async with contextlib.aclosing(
                    method(request_or_iterator, context)) as responses:
                async for response in responses:
                    yield response
        return guarded

    kwargs = dict(
        request_deserializer=handler.request_deserializer,
        response_serializer=handler.response_serializer,
    )
    if handler.request_streaming and handler.response_streaming:
        return grpc.stream_stream_rpc_method_handler(
            stream_response(handler.stream_stream), **kwargs)
    if handler.request_streaming:
        return grpc.stream_unary_rpc_method_handler(
            unary_response(handler.stream_unary), **kwargs)
    if handler.response_streaming:
        return grpc.unary_stream_rpc_method_handler(
            stream_response(handler.unary_stream), **kwargs)
    return grpc.unary_unary_rpc_method_handler(
        unary_response(handler.unary_unary), **kwargs)


_SESSION_CREATING_METHODS = frozenset({
    "Ping",
    "Connect",
    "EvalConfig",
})


def _rpc_method_name(method: str) -> str:
    """Returns the bare RPC method name from a full gRPC method path."""
    return method.rsplit("/", 1)[-1]


class SessionManagerInterceptor(grpc.aio.ServerInterceptor):
    def __init__(
        self,
        tag: str,
        rpc_id: Optional[str] = None,
        caller_policy: Optional[callerauth.CallerPolicy] = None,
    ) -> None:
        self.tag = tag
        self.rpc_id = rpc_id
        # None if the server does not use ALTS (--localhost). Callers then
        # have no identity, and the server checks no caller.
        self.caller_policy = caller_policy

    async def intercept_service(
        self,
        continuation: Callable[
            [grpc.HandlerCallDetails], Awaitable[grpc.RpcMethodHandler]
        ],
        handler_call_details: grpc.HandlerCallDetails,
    ) -> grpc.RpcMethodHandler:
        method = handler_call_details.method
        # Validate on every RPC. Do not depend on the inherited rpc_id_var.
        _metadata = dict(handler_call_details.invocation_metadata)
        client_rpc_id = _metadata.get("client-rpc-id")
        try:
            validate_session_id(client_rpc_id)
            valid_rpc_id = True
        except ValueError:
            valid_rpc_id = False
        if valid_rpc_id:
            rpc_id_var.set(client_rpc_id)
            allow_yaml_env_var.set(False)

        # gRPC gives the identity of the caller to the handler only, not to
        # this interceptor. Thus the checks run in the handler, before the
        # RPC method.
        async def guard(context: grpc.aio.ServicerContext) -> None:
            # The caller check is first. A caller that is not permitted gets
            # no session and no other answer.
            caller = await self._check_caller(method, context)
            if not valid_rpc_id:
                logging.warning(
                    "Rejecting RPC %s: invalid client-rpc-id metadata %r",
                    method,
                    client_rpc_id,
                )
                await context.abort(
                    grpc.StatusCode.INVALID_ARGUMENT,
                    "Missing or invalid client-rpc-id metadata",
                )
            await self._open_session(method, client_rpc_id, caller, context)

        return _guarded_handler(
            await continuation(handler_call_details), guard)

    async def _check_caller(
        self, method: str, context: grpc.aio.ServicerContext
    ) -> Optional[str]:
        """Returns the ALTS identity of the caller.

        Aborts the RPC if the policy rejects the caller. Returns None if the
        server has no policy, or if the caller has no ALTS identity.
        """
        policy = self.caller_policy
        if policy is None:
            return None
        caller = callerauth.alts_identity(context.auth_context())
        # The rejections are warnings, not errors: the release gate fails on
        # an ERROR line, and a rejected caller is not a fault of the server.
        if policy.permits(caller):
            logging.info("RPC %s: caller %s is permitted.", method, caller)
        elif policy.enforce:
            logging.warning(
                "Rejecting RPC %s: caller %r is not in %s.",
                method, caller, callerauth.ALLOWED_CALLERS_SETTING)
            await context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                "The caller is not permitted to use this server.")
        elif caller is None:
            logging.warning(
                "Rejecting RPC %s: missing ALTS caller identity.", method)
            await context.abort(
                grpc.StatusCode.UNAUTHENTICATED,
                "Missing authenticated ALTS caller identity.")
        elif policy.allowed_callers:
            logging.warning(
                "RPC %s: caller %r is not in %s. %s=%s rejects this caller.",
                method, caller, callerauth.ALLOWED_CALLERS_SETTING,
                callerauth.CALLER_CHECK_SETTING, callerauth.ENFORCE)
        else:
            logging.info("RPC %s: caller %r.", method, caller)
        return caller

    async def _open_session(
        self,
        method: str,
        session_id: str,
        caller: Optional[str],
        context: grpc.aio.ServicerContext,
    ) -> None:
        """Opens or validates the session for `method` and `caller`.

        Only Ping, Connect, and EvalConfig create a new session. Execution and
        input-listing RPCs require an existing live session. On all ALTS
        servers (including log mode), only the session owner may use it.
        Pre-restart disk tombstones are rejected in all modes.
        """
        can_create = _rpc_method_name(method) in _SESSION_CREATING_METHODS
        if can_create:
            session = SESSIONMANAGER.create_session(session_id, owner=caller)
        else:
            session = SESSIONMANAGER.get_session(session_id)
            if session is None:
                logging.warning(
                    "Rejecting RPC %s: session %s does not exist.",
                    method, session_id)
                await context.abort(
                    grpc.StatusCode.FAILED_PRECONDITION,
                    "Session not configured",
                )

        policy = self.caller_policy
        owner = session.get("owner")
        if session.get("tombstone") or (policy is not None and owner is None):
            # The server restarted and restored this directory from disk as a
            # reaper-only tombstone without its config or owner. Return the
            # same status and details as an unconfigured session so that a
            # client recovers by starting a new session.
            logging.warning(
                "Rejecting RPC %s: session %s is a pre-restart tombstone.",
                method, session_id)
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "Session not configured")

        if policy is not None and owner != caller:
            logging.warning(
                "Rejecting RPC %s: caller %r uses session %s of owner %r.",
                method, caller, session_id, owner)
            await context.abort(
                grpc.StatusCode.PERMISSION_DENIED,
                "The session belongs to a different caller.")


_YAML_CONFIG_KEYS = frozenset({
    "model_config",
    "simulated_user_model_config",
    "vuser_model_config",
    "tools_generator_config",
    "database_configs",
    "endpoints_config",
    "exceptions_config",
})


def _referenced_yaml_paths(config) -> set[str]:
    """Collects resource paths referenced by keys loaded as YAML configs."""
    paths: set[str] = set()
    if isinstance(config, dict):
        for key, value in config.items():
            if key in _YAML_CONFIG_KEYS:
                if isinstance(value, str):
                    paths.add(value)
                elif isinstance(value, list):
                    paths.update(item for item in value if isinstance(item, str))
            else:
                paths.update(_referenced_yaml_paths(value))
    elif isinstance(config, list):
        for item in config:
            paths.update(_referenced_yaml_paths(item))
    return paths


class _InvalidDatasetError(ValueError):
    """Raised when a client dataset path or file fails validation or reading."""


def _validate_dataset_file_path(session_dir: str, path: object) -> str:
    """Validates a dataset file path stays inside `session_dir`."""
    resolved = safe_session_path(session_dir, path)
    try:
        st = os.lstat(resolved)
    except FileNotFoundError:
        return resolved
    except OSError as e:
        raise SessionPathConfinementError(
            f"Dataset path failed confinement check: {path!r}"
        ) from e
    if st.st_nlink > 1:
        raise SessionPathConfinementError(
            f"Dataset path must not be a hard link: {path!r}"
        )
    return resolved


def _validate_dataset_paths(config: dict, session_dir: str) -> None:
    """Validates dataset paths in `config` stay confined to `session_dir`."""
    has_dataset = False
    if "dataset_config" in config:
        dataset_config = config["dataset_config"]
        if dataset_config is None or dataset_config == "":
            pass
        elif isinstance(dataset_config, str):
            _validate_dataset_file_path(session_dir, dataset_config)
            has_dataset = True
        elif isinstance(dataset_config, dict):
            if "prompts_file" not in dataset_config:
                raise ValueError(
                    "dataset_config mapping must specify 'prompts_file'."
                )
            _validate_dataset_file_path(
                session_dir, dataset_config["prompts_file"]
            )
            has_dataset = True
        else:
            raise ValueError(
                "dataset_config must be a path string or mapping, got "
                f"{type(dataset_config).__name__}"
            )

    dataset_format = config.get("dataset_format")
    if "dataset_directory" in config:
        dataset_dir = config["dataset_directory"]
        if dataset_dir is None or dataset_dir == "":
            if dataset_format == "bird-interact-format" and has_dataset:
                raise ValueError(
                    "bird-interact-format requires dataset_directory "
                    "inside the session directory."
                )
        else:
            resolved_dir = safe_session_path(
                session_dir, dataset_dir, allow_directory=True
            )
            try:
                dir_st = os.lstat(resolved_dir)
            except FileNotFoundError:
                dir_st = None
            except OSError as e:
                raise SessionPathConfinementError(
                    f"dataset_directory failed confinement check: {dataset_dir!r}"
                ) from e
            if dir_st is not None and not stat.S_ISDIR(dir_st.st_mode):
                raise SessionPathConfinementError(
                    f"dataset_directory must be a directory: {dataset_dir!r}"
                )
    elif dataset_format == "bird-interact-format" and has_dataset:
        raise ValueError(
            "bird-interact-format requires dataset_directory "
            "inside the session directory."
        )


def _load_client_dataset(
    dataset_config_json,
    config,
    *,
    session_dir: str,
) -> dict:
    """Loads the dataset of a session confined to `session_dir`.

    The dataset comes from the client. File paths must stay inside
    `session_dir` (read with dir_fd and O_NOFOLLOW), and a ${VAR} placeholder
    can read only the variables from server_env_names(). This does not depend
    on sys.argv[0].
    """
    if not isinstance(config, dict):
        raise _InvalidDatasetError(
            f"Run config must be a mapping, got {type(config).__name__}"
        )
    try:
        return load_dataset_from_json(
            dataset_config_json,
            config,
            allowed_env_names=server_env_names(),
            session_dir=session_dir,
            max_bytes=MAX_DATASET_FILE_BYTES,
        )
    except (ValueError, OSError) as e:
        raise _InvalidDatasetError(str(e)) from e


_SCRIPT_CONFIG_KEYS = ("set_up_script", "tear_down_script")


class _ScriptCallerNotPermittedError(PermissionError):
    """Raised when a caller is not permitted to run setup/teardown scripts."""


class _HostScorerNotPermittedError(PermissionError):
    """Raised when a caller is not permitted to run host-executed scorers."""


class _ServerConfigError(Exception):
    """Raised when server-side configuration is invalid for an RPC."""


def _uses_containerized_eval(
    config,
    *,
    streaming_eval: bool = False,
    caller_policy: Optional[callerauth.CallerPolicy] = None,
) -> bool:
    """Returns True when a batch Eval run dispatches cases to worker pods."""
    if (
        streaming_eval
        or not isinstance(config, dict)
        or config.get("orchestrator") not in ("geminicli", "agent")
        or not containerization_requested(config)
    ):
        return False
    try:
        return is_containerization_allowed()
    except ValueError as e:
        if caller_policy is not None:
            pod_scorers, _ = partition_scorers(config.get("scorers"))
            if configured_host_scorers({"scorers": pod_scorers}):
                logging.error(
                    "EvalConfig: invalid %s configuration: %s",
                    CONTAINERIZATION_ENABLED_ENV,
                    e,
                )
                raise _ServerConfigError(str(e)) from e
        return False


def _check_host_scorers(
    rpc_name: str,
    config,
    caller_policy: Optional[callerauth.CallerPolicy],
    caller: Optional[str],
    *,
    containerized: bool = False,
) -> None:
    """Checks that `caller` may run host-executed scorers requested by `config`."""
    if caller_policy is None or not isinstance(config, dict):
        return
    if containerized:
        _, server_scorers = partition_scorers(config.get("scorers"))
        host_scorers = configured_host_scorers({"scorers": server_scorers})
    else:
        host_scorers = configured_host_scorers(config)
    if not host_scorers:
        return

    if all(
        caller_policy.permits_host_scorer(caller, s) for s in host_scorers
    ):
        return

    disallowed_scorers = [
        s for s in host_scorers
        if s not in caller_policy.allowed_host_scorers
    ]
    caller_ok = (
        caller_policy.permits(caller)
        and caller in caller_policy.host_scorer_allowed_callers
    )

    reasons = []
    if disallowed_scorers:
        reasons.append(
            f"scorer(s) {', '.join(disallowed_scorers)} not in "
            f"{callerauth.ALLOWED_HOST_SCORERS_SETTING}"
        )
    if not caller_ok:
        missing_setting = (
            callerauth.ALLOWED_CALLERS_SETTING
            if caller is not None
            and caller in caller_policy.host_scorer_allowed_callers
            else callerauth.HOST_SCORER_ALLOWED_CALLERS_SETTING
        )
        reasons.append(f"caller {caller!r} not in {missing_setting}")
    reason_text = " and ".join(reasons)
    denied_scorers = disallowed_scorers if caller_ok else host_scorers
    requested = ", ".join(denied_scorers)

    if caller_policy.enforce:
        logging.warning(
            "Rejecting %s: host-executed scorer(s) %s denied (%s).",
            rpc_name,
            requested,
            reason_text,
        )
        raise _HostScorerNotPermittedError(
            "The server does not permit host-executed scorer(s) "
            f"{requested} for this caller."
        )
    logging.warning(
        "%s: host-executed scorer(s) %s denied (%s). %s=%s rejects this RPC.",
        rpc_name,
        requested,
        reason_text,
        callerauth.CALLER_CHECK_SETTING,
        callerauth.ENFORCE,
    )


def _configured_scripts(config) -> list[tuple[str, object]]:
    """Returns (key, value) for each configured setup/teardown script."""
    if not isinstance(config, dict):
        return []
    return [
        (key, config[key])
        for key in _SCRIPT_CONFIG_KEYS
        if key in config and config[key] is not None and config[key] != ""
    ]


def _check_script_caller(
    rpc_name: str,
    config,
    caller_policy: Optional[callerauth.CallerPolicy],
    caller: Optional[str],
) -> None:
    """Checks that `caller` may run scripts requested by `config`."""
    scripts = _configured_scripts(config)
    if not scripts or caller_policy is None:
        return
    if caller_policy.permits_scripts(caller):
        return
    keys = ", ".join(key for key, _ in scripts)
    missing_setting = (
        callerauth.ALLOWED_CALLERS_SETTING
        if caller is not None
        and caller in caller_policy.script_allowed_callers
        else callerauth.SCRIPT_ALLOWED_CALLERS_SETTING
    )
    if caller_policy.enforce:
        logging.warning(
            "Rejecting %s: caller %r requested %s, but is not in %s.",
            rpc_name,
            caller,
            keys,
            missing_setting,
        )
        raise _ScriptCallerNotPermittedError(
            "The caller is not permitted to run setup or teardown scripts."
        )
    logging.warning(
        "%s: caller %r requested %s, but is not in %s. %s=%s rejects "
        "this RPC.",
        rpc_name,
        caller,
        keys,
        missing_setting,
        callerauth.CALLER_CHECK_SETTING,
        callerauth.ENFORCE,
    )


def _validate_script_paths(config, session_dir: str) -> dict[str, str]:
    """Validates configured script paths stay inside `session_dir`."""
    resolved: dict[str, str] = {}
    for key, value in _configured_scripts(config):
        resolved[key] = safe_script_path(session_dir, value)
    return resolved


def _run_tear_down_script(
    config: Optional[dict],
    session_dir: Optional[str],
    timeout_seconds: Optional[float] = None,
) -> None:
    if not config or not session_dir:
        return
    tear_down_script = config.get("tear_down_script")
    if tear_down_script is None or tear_down_script == "":
        return
    try:
        resolved_script = safe_script_path(session_dir, tear_down_script)
    except ValueError as e:
        logging.warning("Eval: Refusing to run tear_down_script: %s", e)
        return
    if os.path.isfile(resolved_script):
        logging.info(
            f"Eval: Executing tear_down_script '{resolved_script}'")
        run_script(
            resolved_script,
            session_dir,
            "teardown",
            timeout_seconds=timeout_seconds,
            allowed_env_names=server_script_env_names(),
        )
    else:
        logging.error(
            f"Eval: Cannot run tear_down_script, file not found at '{resolved_script}'")


async def _run_tear_down_script_off_loop(
    config: Optional[dict],
    session_dir: Optional[str],
    timeout_seconds: float,
    *,
    executor: EvalExecutor,
    session: dict,
) -> None:
    """Runs tear_down_script on the chosen evaluation thread pool."""
    # A run without the script has no work for the pool.
    if not config or not config.get("tear_down_script"):
        return

    def teardown() -> None:
        # Check after the executor queue: the active-session cap can expire
        # while we wait, and the same path could belong to another session.
        if not session.get("tombstone"):
            _run_tear_down_script(config, session_dir, timeout_seconds)

    await executor.run(contextvars.copy_context().run, teardown)


# Bound the cancelled handler's wait, not the lifetime of a worker or script.
_CANCEL_GRACE_SECONDS = 5


async def _finish_stream(
    tasks: list[asyncio.Future[None]],
    evaluator: StreamingOrchestrator,
    executor: EvalExecutor,
) -> list[BaseException | None]:
    results = await asyncio.gather(*tasks, return_exceptions=True)
    await executor.run(evaluator.cleanup)
    return results


async def _finish_eval(
    setup: Optional[asyncio.Task[int]],
    worker: Optional[asyncio.Future[Any]],
    completed: bool,
    teardown: Callable[[], Awaitable[None]],
) -> None:
    """Drain submitted work before running the session's teardown script."""
    if setup is not None:
        try:
            if await setup != 0:
                return
        except (Exception, asyncio.CancelledError):
            # Setup never succeeded. Do not delete pre-existing resources.
            return
    if worker is not None:
        # Eval propagates worker failures. If the caller left first, retrieve
        # the result here so a late exception cannot replace cancellation.
        await asyncio.gather(worker, return_exceptions=True)
    if not completed and setup is None:
        return
    try:
        await teardown()
    except (Exception, asyncio.CancelledError) as error:
        logging.warning("Eval teardown failed: %s", type(error).__name__)


async def _wait_for_cleanup(
    cleanup: asyncio.Task[None], rpc_cancelled: threading.Event, completed: bool
) -> None:
    """Wait normally, but bound the RPC's wait after caller cancellation."""
    try:
        if not rpc_cancelled.is_set():
            await asyncio.shield(cleanup)
    except asyncio.CancelledError:
        rpc_cancelled.set()
        # Propagate cancellation unless another error is already in flight.
        if completed:
            raise
    finally:
        if not cleanup.done():
            # Unlike wait_for, wait never cancels the task on timeout. A
            # second cancellation must not replace the first one either.
            with contextlib.suppress(asyncio.CancelledError):
                await asyncio.wait({cleanup}, timeout=_CANCEL_GRACE_SECONDS)


class _InvalidEvalConfigError(ValueError):
    """Raised when EvalConfig validation fails inside the worker thread."""


# Serializes EvalConfig's synchronous YAML/disk work off the asyncio event loop
# without competing with Interact/AgentInteract queue polling on the default
# executor or allowing concurrent/retried EvalConfig calls to race on disk.
_EVAL_CONFIG_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=1, thread_name_prefix="evalbench-config"
)


# Matches _MAX_GRPC_RECEIVE_MESSAGE_BYTES in eval_server.py without importing
# eval_server (whose top-level logging setup mutates the absl handler).
_MAX_YAML_RESOURCE_BYTES = 32 * 1024 * 1024
_SESSION_PATH_CONFINEMENT_MESSAGE = (
    "Configured path must stay inside the session directory."
)


def _has_invalid_fs_chars(path: str) -> bool:
    """Returns True if `path` contains NUL bytes or lone surrogates."""
    if "\x00" in path:
        return True
    try:
        os.fsencode(path)
    except UnicodeEncodeError:
        return True
    return False


def _resolve_rpc_session_dir(session_id: object) -> str:
    """Validates `session_id` and returns its normalized session directory."""
    if session_id in (None, ""):
        raise ValueError(f"Invalid session_id: {session_id!r}")
    valid_id = validate_session_id(session_id)
    return os.path.normpath(os.path.join(SESSION_RESOURCES_PATH, valid_id))


def _is_session_scoped_path(path: str) -> bool:
    """Returns True if `path` targets a session resource root or `google3/`."""
    if not path:
        return False
    if _has_invalid_fs_chars(path):
        return True
    if path.startswith("google3/") or path.startswith(SESSION_ROOTS):
        return True
    norm_root = os.path.normpath(os.path.abspath(SESSION_RESOURCES_PATH))
    roots = [norm_root]
    for sroot in SESSION_ROOTS:
        trimmed = os.path.normpath(sroot)
        if trimmed not in roots:
            roots.append(trimmed)
    for root in roots:
        if path == root or path.startswith(root + os.sep):
            return True
        stripped = root.lstrip("/")
        if stripped and (
            path == "//" + stripped or path.startswith("//" + stripped + "/")
        ):
            return True
    # Resolve relative paths against cwd too (matching util.config.load_yaml_config)
    # so `../tmp_sessions/<victim>/...` cannot bypass session confinement.
    abs_path = os.path.abspath(path)
    real_path = os.path.realpath(path)
    for root in roots:
        for resolved_root in (root, os.path.realpath(root)):
            for candidate in (abs_path, real_path):
                try:
                    if os.path.commonpath([resolved_root, candidate]) == resolved_root:
                        return True
                except ValueError:
                    continue
    return False


def _reject_static_dataform_overrides(config: object) -> None:
    """Rejects client-supplied Dataform repository/job_id overrides on eval_server."""
    if not isinstance(config, dict):
        return
    if config.get("dataform_repository"):
        raise ValueError(
            "A run config sent to the eval server cannot set "
            "`dataform_repository`. Dynamic per-job repositories are enforced."
        )
    scorers = config.get("scorers")
    if not isinstance(scorers, dict):
        return
    for scorer_name, scorer_cfg in scorers.items():
        if not isinstance(scorer_cfg, dict):
            continue
        is_df_cloud = (
            scorer_name in ("dataform_cloud_compile", "dataform_cloud_run")
            or scorer_cfg.get("type")
            in ("dataform_cloud_compile", "dataform_cloud_run")
            or "dataform_cloud_compile" in scorer_cfg
            or "dataform_cloud_run" in scorer_cfg
        )
        if not is_df_cloud:
            continue
        for cfg in (
            scorer_cfg,
            scorer_cfg.get("dataform_cloud_compile"),
            scorer_cfg.get("dataform_cloud_run"),
        ):
            if isinstance(cfg, dict) and (
                cfg.get("repository_id")
                or cfg.get("dataform_repository")
                or cfg.get("job_id")
            ):
                raise ValueError(
                    f"A run config sent to the eval server cannot set "
                    f"`repository_id`, `dataform_repository`, or `job_id` on "
                    f"scorer {scorer_name!r}."
                )


def _apply_eval_config(
    request,
    session_id: str,
    caller_policy: Optional[callerauth.CallerPolicy] = None,
    caller: Optional[str] = None,
) -> None:
    """Validates, rewrites, and writes EvalConfig resources off the event loop."""
    resource_map = {r.address: r.address for r in request.resources}
    try:
        experiment_config = yaml.safe_load(request.yaml_config.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        logging.warning(f"EvalConfig rejected invalid run config YAML: {e}")
        raise _InvalidEvalConfigError(str(e)) from e
    if not isinstance(experiment_config, dict):
        logging.warning(
            "EvalConfig rejected non-mapping run config YAML: %s",
            type(experiment_config).__name__,
        )
        raise _InvalidEvalConfigError(
            "Run config YAML must be a mapping, got "
            f"{type(experiment_config).__name__}"
        )
    try:
        # A run config that is sent here may only set run settings.
        reject_server_owned_settings(experiment_config)
        get_script_timeout(experiment_config)
        _reject_static_dataform_overrides(experiment_config)
    except ValueError as e:
        logging.warning(f"EvalConfig rejected the run config: {e}")
        raise _InvalidEvalConfigError(str(e)) from e
    _check_script_caller("EvalConfig", experiment_config, caller_policy, caller)
    existing_session = SESSIONMANAGER.get_session(session_id)
    streaming_eval = (
        bool(existing_session.get("streaming_eval", False))
        if existing_session
        else False
    )
    _check_host_scorers(
        "EvalConfig",
        experiment_config,
        caller_policy,
        caller,
        containerized=_uses_containerized_eval(
            experiment_config,
            streaming_eval=streaming_eval,
            caller_policy=caller_policy,
        ),
    )
    try:
        session_dir = _resolve_rpc_session_dir(session_id)
    except ValueError as e:
        logging.warning("EvalConfig rejected invalid session_id %r.", session_id)
        raise _InvalidEvalConfigError("Missing or invalid session_id") from e

    # Inspect raw referenced paths before rewriting or normpath so `..`
    # segments (e.g. `google3/../../<own_sid>/x`) and NUL bytes cannot hide.
    raw_referenced_yaml = _referenced_yaml_paths(experiment_config)
    raw_top_level_models = (
        {
            key: experiment_config[key]
            for key in MODEL_CONFIG_KEYS
            if key in experiment_config
        }
        if isinstance(experiment_config, dict)
        else {}
    )
    for raw_path in raw_referenced_yaml:
        if _has_invalid_fs_chars(raw_path):
            logging.warning(
                "EvalConfig rejected config path with invalid characters."
            )
            raise _InvalidEvalConfigError(_SESSION_PATH_CONFINEMENT_MESSAGE)
        if raw_path.startswith("google3/") and ".." in pathlib.PurePath(raw_path).parts:
            logging.warning(
                "EvalConfig rejected config path with traversal: %r", raw_path
            )
            raise _InvalidEvalConfigError(_SESSION_PATH_CONFINEMENT_MESSAGE)

    update_google3_relative_paths(experiment_config, session_id, resource_map)
    try:
        _validate_script_paths(experiment_config, session_dir)
    except ValueError as e:
        logging.warning(f"EvalConfig rejected script path: {e}")
        raise _InvalidEvalConfigError(str(e)) from e
    try:
        _validate_dataset_paths(experiment_config, session_dir)
    except ValueError as e:
        logging.warning(f"EvalConfig rejected dataset path: {e}")
        raise _InvalidEvalConfigError(str(e)) from e

    # Confine top-level model configs for containerized runs before
    # set_session_configs or write_resource_files touch disk.
    is_containerized = isinstance(
        experiment_config, dict
    ) and containerization_requested(experiment_config)
    container_model_canonical_paths: set[str] = set()
    if is_containerized:
        for key, raw_val in raw_top_level_models.items():
            if not isinstance(raw_val, str) or (
                key == "simulated_user_model_config" and not raw_val
            ):
                continue
            post_val = experiment_config.get(key)
            if (
                _has_invalid_fs_chars(raw_val)
                or ".." in pathlib.PurePath(raw_val).parts
            ):
                logging.warning(
                    "EvalConfig rejected containerized %s path: %r",
                    key,
                    raw_val,
                )
                raise _InvalidEvalConfigError(_SESSION_PATH_CONFINEMENT_MESSAGE)
            try:
                canonical_model = safe_session_path(session_dir, post_val)
            except SessionPathConfinementError as e:
                logging.warning(
                    "EvalConfig rejected containerized %s path %r: %s",
                    key,
                    post_val,
                    e,
                )
                raise _InvalidEvalConfigError(
                    _SESSION_PATH_CONFINEMENT_MESSAGE
                ) from e
            container_model_canonical_paths.add(canonical_model)

    post_referenced_yaml = _referenced_yaml_paths(experiment_config)
    for ref_path in post_referenced_yaml:
        if _has_invalid_fs_chars(ref_path):
            logging.warning(
                "EvalConfig rejected config path with invalid characters."
            )
            raise _InvalidEvalConfigError(_SESSION_PATH_CONFINEMENT_MESSAGE)
    # Used only to match uploaded non-.yaml resource names, never for
    # confinement checks or joining bare relative paths to `session_dir`.
    # Do not call realpath on unvalidated paths here (avoids symlink oracles).
    norm_post_referenced_yaml = {
        os.path.normpath(path) for path in post_referenced_yaml
    }
    validated_yaml_paths: set[str] = set()
    for resource in request.resources:
        if _has_invalid_fs_chars(resource.address):
            logging.warning(
                "EvalConfig rejected resource address with invalid characters."
            )
            raise _InvalidEvalConfigError(_SESSION_PATH_CONFINEMENT_MESSAGE)
        try:
            safe_resource = safe_resource_path(session_id, resource.address)
        except ValueError as e:
            logging.warning("EvalConfig rejected resources: %s", e)
            raise _InvalidEvalConfigError(str(e)) from e
        resource_path = os.path.normpath(
            os.path.join(session_dir, resource.address)
        )
        if (
            resource.address.lower().endswith((".yaml", ".yml"))
            or resource.address in raw_referenced_yaml
            or resource_path in norm_post_referenced_yaml
            or safe_resource in norm_post_referenced_yaml
        ):
            if (
                is_containerized
                and safe_resource in container_model_canonical_paths
                and len(resource.content) > MAX_SHIPPED_RESOURCE_BYTES
            ):
                logging.warning(
                    "EvalConfig rejected oversized YAML resource %r "
                    "(%d bytes).",
                    resource.address,
                    len(resource.content),
                )
                raise _InvalidEvalConfigError(
                    f"YAML resource exceeds {MAX_SHIPPED_RESOURCE_BYTES} bytes."
                )
            try:
                yaml_config = yaml.safe_load(resource.content.decode("utf-8"))
            except (UnicodeDecodeError, yaml.YAMLError) as e:
                logging.warning(
                    f"EvalConfig rejected invalid YAML resource "
                    f"{resource.address!r}: {e}")
                raise _InvalidEvalConfigError(str(e)) from e
            validated_yaml_paths.add(safe_resource)
            update_google3_relative_paths(
                yaml_config, session_id, resource_map)
            resource.content = yaml.dump(yaml_config).encode("utf-8")
    for ref_path in post_referenced_yaml:
        if not _is_session_scoped_path(ref_path):
            continue
        try:
            canonical = safe_session_path(session_dir, ref_path)
        except SessionPathConfinementError as e:
            logging.warning(
                "EvalConfig rejected confined YAML resource %r: %s",
                ref_path,
                e,
            )
            raise _InvalidEvalConfigError(
                _SESSION_PATH_CONFINEMENT_MESSAGE
            ) from e
        if canonical in validated_yaml_paths:
            continue
        max_bytes = (
            MAX_SHIPPED_RESOURCE_BYTES
            if (is_containerized and canonical in container_model_canonical_paths)
            else _MAX_YAML_RESOURCE_BYTES
        )
        try:
            content = read_confined_text(
                session_dir, ref_path, max_bytes=max_bytes
            )
            yaml.safe_load(content)
        except FileNotFoundError:
            continue
        except (SessionPathConfinementError, IsADirectoryError) as e:
            logging.warning(
                "EvalConfig rejected confined YAML resource %r: %s",
                ref_path,
                e,
            )
            raise _InvalidEvalConfigError(
                _SESSION_PATH_CONFINEMENT_MESSAGE
            ) from e
        except ConfinedFileTooLargeError as e:
            logging.warning(
                "EvalConfig rejected oversized YAML resource %r: %s",
                ref_path,
                e,
            )
            raise _InvalidEvalConfigError(
                f"YAML resource exceeds {max_bytes} bytes."
            ) from e
        except (UnicodeDecodeError, yaml.YAMLError) as e:
            logging.warning(
                f"EvalConfig rejected invalid YAML resource "
                f"{ref_path!r}: {e}")
            raise _InvalidEvalConfigError(str(e)) from e
    session = SESSIONMANAGER.get_session(session_id)
    try:
        SESSIONMANAGER.write_resource_files(session_id, request.resources)
    except ValueError as e:
        logging.warning(f"EvalConfig rejected resources: {e}")
        raise _InvalidEvalConfigError(str(e)) from e
    try:
        set_session_configs(session, experiment_config, expand_env=False)
    except (UnicodeDecodeError, yaml.YAMLError) as e:
        logging.warning(f"EvalConfig rejected invalid config YAML: {e}")
        raise _InvalidEvalConfigError(str(e)) from e


class EvalServicer(eval_service_pb2_grpc.EvalServiceServicer):
    """A gRPC servicer that handles EvalService requests."""

    def __init__(
        self,
        caller_policy: Optional[callerauth.CallerPolicy] = None,
        allow_local_dea_env: bool = False,
    ) -> None:
        super().__init__()
        self.caller_policy = caller_policy
        self._pending_cleanups: set[asyncio.Task[None]] = set()
        logging.info("EvalBench v1.0.0")
        # Validate server script timeout setting at startup so bad values fail fast.
        server_script_timeout_seconds()
        # The configs of a session come from the client.
        class_loader.restrict_custom_classes()
        netguard.restrict_mcp_tools()
        enable_server_session_confinement()
        if caller_policy is not None or bool(
            os.environ.get(secretauth.SECRET_CHECK_SETTING, "").strip()
        ):
            secretauth.SecretPolicy.from_env()
            secretauth.restrict_secret_access()
        enforce_dynamic_dataform_repositories()
        # Client-supplied configs must not target local HTTP ports on the
        # server unless the operator explicitly opted in at startup.
        gcp_data_engineering_agent.configure_server_local_model_env(
            allow_local=allow_local_dea_env
        )
        try:
            containerization_allowed = is_containerization_allowed()
        except ValueError as e:
            containerization_allowed = True
            # Log an error at startup so rollout checks surface typos right
            # away without crashing the server for in-process RPCs.
            logging.error(
                "Invalid %s configuration: %s (containerized Eval RPCs will "
                "fail until fixed).",
                CONTAINERIZATION_ENABLED_ENV,
                e,
            )
        else:
            if not containerization_allowed:
                logging.warning(
                    "Containerized eval execution is disabled by %s=%r; "
                    "containerized runs will fall back to in-process "
                    "execution.",
                    CONTAINERIZATION_ENABLED_ENV,
                    os.environ.get(CONTAINERIZATION_ENABLED_ENV),
                )

        if containerization_allowed:
            try:
                slot_wait = max_slot_wait_from_env()
            except ValueError as e:
                # Log at WARNING so weekly image-only rollouts do not roll back
                # over a Deployment env var typo; containerized Eval RPCs still
                # fail loudly with INTERNAL until fixed.
                logging.warning(
                    "Invalid %s configuration: %s. Containerized runs will "
                    "fail until fixed. In-process runs are unaffected.",
                    MAX_SLOT_WAIT_ENV,
                    e,
                )
            else:
                if slot_wait is not None:
                    logging.info(
                        "Containerized eval slot wait timeout configured: "
                        "%s=%gs",
                        MAX_SLOT_WAIT_ENV,
                        slot_wait,
                    )

    async def Ping(
        self,
        request: eval_request_pb2.PingRequest,
        context: grpc.ServicerContext,
    ) -> eval_response_pb2.EvalResponse:
        session_id = rpc_id_var.get()
        return eval_response_pb2.EvalResponse(response="ack", session_id=session_id)

    async def Connect(
        self,
        request,
        context,
    ) -> eval_response_pb2.EvalResponse:
        session_id = rpc_id_var.get()
        try:
            session = SESSIONMANAGER.acquire_config_lock(session_id)
        except SessionActiveError:
            logging.warning(
                "Rejecting Connect RPC for session %s: session is active.",
                session_id,
            )
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "Session is currently active",
            )
        if session is None:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "Session not configured"
            )
        try:
            session["streaming_eval"] = request.streaming_eval
            session["bidirectional_stream"] = request.bidirectional_stream
        finally:
            SESSIONMANAGER.release_config_lock(session_id)
        return eval_response_pb2.EvalResponse(response="ack", session_id=session_id)

    async def EvalConfig(
        self,
        request,
        context,
    ) -> eval_response_pb2.EvalResponse:
        session_id = rpc_id_var.get()
        try:
            _resolve_rpc_session_dir(session_id)
        except ValueError:
            logging.warning(
                "Rejecting EvalConfig RPC: invalid session_id %r", session_id
            )
            await context.abort(
                grpc.StatusCode.INVALID_ARGUMENT,
                "Missing or invalid session_id",
            )
            return eval_response_pb2.EvalResponse()
        caller = (
            callerauth.alts_identity(context.auth_context())
            if self.caller_policy is not None
            else None
        )
        try:
            session = SESSIONMANAGER.acquire_config_lock(session_id)
        except SessionActiveError:
            logging.warning(
                "Rejecting EvalConfig RPC for session %s: session is active.",
                session_id,
            )
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION,
                "Session is currently active",
            )
        if session is None:
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "Session not configured"
            )
        try:
            await asyncio.get_running_loop().run_in_executor(
                _EVAL_CONFIG_EXECUTOR,
                contextvars.copy_context().run,
                _apply_eval_config,
                request,
                session_id,
                self.caller_policy,
                caller,
            )
        except (_ScriptCallerNotPermittedError, _HostScorerNotPermittedError) as e:
            await context.abort(grpc.StatusCode.PERMISSION_DENIED, str(e))
        except _ServerConfigError as e:
            await context.abort(grpc.StatusCode.INTERNAL, str(e))
        except _InvalidEvalConfigError as e:
            await context.abort(grpc.StatusCode.INVALID_ARGUMENT, str(e))
        finally:
            SESSIONMANAGER.release_config_lock(session_id)
        return eval_response_pb2.EvalResponse(response="ack", session_id=session_id)

    async def ListEvalInputs(
        self,
        request,
        context,
    ) -> AsyncGenerator[eval_request_pb2.EvalInputRequest, None]:
        session_id = rpc_id_var.get()
        session = SESSIONMANAGER.get_session(session_id)
        if (
            session is None
            or session.get("tombstone")
            or session.get("config") is None
        ):
            await context.abort(
                grpc.StatusCode.FAILED_PRECONDITION, "Session not configured"
            )
        logging.info("Retrieving Evals for: %s.", session_id)
        experiment_config = session["config"]
        # dataset_config is optional: some orchestrators drive their work from
        # the run config itself, in which case load_dataset_from_json returns {}.
        dataset_config_json = experiment_config.get("dataset_config")
        try:
            session_dir = _resolve_rpc_session_dir(session_id)
            dataset = _load_client_dataset(
                dataset_config_json,
                experiment_config,
                session_dir=session_dir,
            )
        except (_InvalidDatasetError, ValueError) as e:
            logging.warning("ListEvalInputs rejected dataset: %s", e)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return
        for _, eval_inputs in dataset.items():
            for eval_input in eval_inputs:
                eval_input_request = eval_input.to_proto()
                yield eval_input_request

    async def Eval(
        self,
        request_iterator: AsyncIterator[eval_request_pb2.EvalInputRequest],
        context: grpc.ServicerContext,
    ) -> eval_response_pb2.EvalResponse:
        # Set when the caller goes away. The evaluation started below inherits
        # it through its context, and a containerized run stops its cases.
        rpc_cancelled = new_rpc_token()
        session_id = rpc_id_var.get()
        try:
            session_dir = _resolve_rpc_session_dir(session_id)
        except ValueError:
            logging.warning(
                "Rejecting Eval RPC: invalid session_id %r", session_id
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Missing or invalid session_id")
            return eval_response_pb2.EvalResponse()
        cleanup = None
        try:
            session = SESSIONMANAGER.acquire_execution_lock(session_id)
        except SessionActiveError:
            logging.warning(
                "Rejecting Eval RPC for session %s: session is already active.",
                session_id,
            )
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session is already active")
            return eval_response_pb2.EvalResponse(session_id=session_id)
        if session is None:
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session not configured")
            return eval_response_pb2.EvalResponse()
        token = confined_session_dir_var.set(session_dir)
        try:
            config, db_configs, model_config, setup_config = load_session_configs(
                session)
            if config is None:
                context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
                context.set_details("Session not configured")
                return eval_response_pb2.EvalResponse()

            config["session_id"] = session_id
            server_limit = server_script_timeout_seconds()
            try:
                script_timeout = get_script_timeout(
                    config, default=server_limit, max_seconds=server_limit)
            except ValueError as e:
                logging.warning(f"Eval rejected invalid script_timeout: {e}")
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(str(e))
                return eval_response_pb2.EvalResponse(session_id=session_id)

            caller = (
                callerauth.alts_identity(context.auth_context())
                if self.caller_policy is not None
                else None
            )
            _check_script_caller("Eval", config, self.caller_policy, caller)
            streaming_eval = session.get(
                "streaming_eval", False) if session else False
            wants_container = (
                not streaming_eval
                and config.get("orchestrator") in ("geminicli", "agent")
                and containerization_requested(config)
            )
            if wants_container:
                try:
                    containerized = is_containerization_allowed()
                except ValueError as e:
                    logging.error(
                        "Eval: invalid %s configuration: %s",
                        CONTAINERIZATION_ENABLED_ENV,
                        e,
                    )
                    context.set_code(grpc.StatusCode.INTERNAL)
                    context.set_details(str(e))
                    return eval_response_pb2.EvalResponse(
                        session_id=session_id
                    )
            else:
                containerized = False
            _check_host_scorers(
                "Eval",
                config,
                self.caller_policy,
                caller,
                containerized=containerized,
            )
            try:
                resolved_scripts = _validate_script_paths(config, session_dir)
            except ValueError as e:
                logging.warning(f"Eval rejected script path: {e}")
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(str(e))
                return eval_response_pb2.EvalResponse(session_id=session_id)
            if containerized:
                try:
                    max_slot_wait_from_env()
                except ValueError as e:
                    logging.error(
                        "Invalid %s configuration: %s",
                        MAX_SLOT_WAIT_ENV,
                        e,
                    )
                    context.set_code(grpc.StatusCode.INTERNAL)
                    context.set_details(str(e))
                    return eval_response_pb2.EvalResponse(
                        session_id=session_id
                    )
            executor = (
                get_container_eval_executor()
                if containerized
                else get_eval_executor()
            )

            setup = worker = None
            completed = False
            try:
                set_up_script = resolved_scripts.get("set_up_script")
                if set_up_script:
                    if os.path.isfile(set_up_script):
                        logging.info(
                            f"Eval: Executing set_up_script '{set_up_script}'")
                        setup = asyncio.create_task(_run_script_off_loop(
                            set_up_script, session_dir, "setup", script_timeout,
                            executor=executor, cancelled=rpc_cancelled, session=session))
                        return_code = await asyncio.shield(setup)
                        if return_code != 0:
                            raise SetUpScriptError(
                                set_up_script, return_code, script_timeout)
                    else:
                        logging.error(
                            f"Eval: Cannot run set_up_script, file not found at '{set_up_script}'")

                if streaming_eval:
                    evaluator = get_streaming_orchestrator(
                        config, db_configs, setup_config, report_progress=True
                    )
                    logging.info(
                        "Streaming eval mode: evaluating items as they arrive..."
                    )
                    tasks = []
                    try:
                        async for request in request_iterator:
                            eval_input = evalinput.EvalInputRequest.init_from_proto(
                                request
                            )
                            ctx = contextvars.copy_context()

                            task = executor.run(
                                ctx.run, _run_if_active, rpc_cancelled, session,
                                evaluator.evaluate_item, eval_input
                            )
                            tasks.append(task)
                    finally:
                        # Even a failed request stream must drain the submitted items
                        # before evaluator cleanup closes their databases.
                        worker = asyncio.create_task(
                            _finish_stream(tasks, evaluator, executor))
                    results = await asyncio.shield(worker)
                    for result in results:
                        if isinstance(result, BaseException):
                            raise result
                else:
                    dataset = await get_dataset_from_request(request_iterator)
                    evaluator = get_orchestrator(
                        config, db_configs, setup_config, report_progress=True
                    )
                    logging.info(
                        "Batch eval mode: evaluating all items together...")
                    ctx = contextvars.copy_context()
                    worker = executor.run(
                        ctx.run, _run_if_active, rpc_cancelled, session,
                        evaluator.evaluate, dataset)
                    await asyncio.shield(worker)

                job_id, run_time, results_tf, scores_tf, multi_trial_scores_tf = evaluator.process()

                # Offload blocking results processing and reporter setup to a thread pool
                logging.info("Offloading results processing to thread pool...")
                ctx = contextvars.copy_context()
                worker = executor.run(
                    ctx.run,
                    _process_results,
                    None,
                    job_id,
                    run_time,
                    results_tf,
                    scores_tf,
                    multi_trial_scores_tf,
                    with_containerization_override(config, evaluator),
                    with_agent_version(model_config, evaluator),
                    db_configs,
                    getattr(evaluator, "expected_trials", None),
                    _should_fail_on_reporting_errors(
                        config,
                        has_summary=bool(config.get("summary_in_response")),
                    ),
                    lambda: not rpc_cancelled.is_set() and not session.get("tombstone", False),
                )

                summary = await asyncio.shield(worker)

                logging.info(
                    f"Finished Job ID {job_id} Thread count:{threading.active_count()}"
                )

                if config.get("summary_in_response"):
                    response = json.dumps({"job_id": job_id, "summary": summary})
                else:
                    response = f"{job_id}"

                completed = True
            except asyncio.CancelledError:
                # Signal case containers before waiting for the evaluation thread.
                rpc_cancelled.set()
                raise
            finally:
                teardown = functools.partial(
                    _run_tear_down_script_off_loop, config, session_dir,
                    script_timeout, executor=executor, session=session)
                cleanup = asyncio.create_task(
                    _finish_eval(setup, worker, completed, teardown))
                await _wait_for_cleanup(cleanup, rpc_cancelled, completed)

            # A containerized case that produced no result has a row in the
            # results but no scores, so the summary does not show it. The
            # results of the other cases are stored, and the run still counts
            # as failed, as it does on the command line.
            #
            # An orchestrator can ask for the same for its own runs with
            # `fails_rpc_when_incomplete`: MCP readability stores the endpoints
            # that it could check and fails the run for those it could not.
            # The comparison is by identity, so that a mock orchestrator in a
            # test does not read as one that asked.
            incomplete_reason = getattr(evaluator, "incomplete_reason", None)
            fails_when_incomplete = containerized or getattr(
                evaluator, "fails_rpc_when_incomplete", False) is True
            if fails_when_incomplete and incomplete_reason:
                logging.error(
                    f"Eval: job {job_id} is incomplete. {incomplete_reason}")
                context.set_code(grpc.StatusCode.INTERNAL)
                context.set_details(
                    f"Job {job_id} is incomplete. {incomplete_reason}")
                return eval_response_pb2.EvalResponse(session_id=session_id)

            return eval_response_pb2.EvalResponse(response=response, session_id=session_id)

        except asyncio.CancelledError:
            logging.warning(
                f"Eval RPC for session {rpc_id_var.get()} was cancelled "
                f"before it finished.")
            raise

        except (_ScriptCallerNotPermittedError, _HostScorerNotPermittedError) as e:
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except SetUpScriptError as e:
            logging.warning(f"Eval did not run: {e}")
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except class_loader.CustomClassNotPermittedError as e:
            logging.warning(f"Eval rejected a custom class: {e}")
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except secretauth.SecretNotPermittedError as e:
            logging.warning(f"Eval rejected a secret request: {e}")
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except gcp_data_engineering_agent.LocalModelEnvNotPermittedError as e:
            logging.warning(f"Eval rejected DEA local model_env: {e}")
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except (
            InvalidContainerModelError,
            gcp_data_engineering_agent.InvalidDeaConfigError,
            gcp_data_engineering_agent.InvalidDeaConfigTypeError,
        ) as e:
            logging.warning(f"Eval rejected invalid generator config: {e}")
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except mcp_tools.McpToolsNotPermittedError as e:
            logging.warning("Eval rejected MCP tools source: %s", e)
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except mcp_tools.McpToolsInvalidConfigError as e:
            logging.warning("Eval rejected invalid MCP tools config: %s", e)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except (SessionPathConfinementError, ConfinedFileTooLargeError) as e:
            logging.warning("Eval rejected confined path or resource: %s", e)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except SessionConfinementContextError as e:
            logging.error("Eval missing confined session context: %s", e)
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)
        except SlotWaitTimedOut as e:
            details = str(e) or "Timed out waiting for a worker-pool slot."
            logging.warning(
                "Eval RPC for session %s timed out waiting for capacity: %s",
                session_id,
                details,
            )
            context.set_code(grpc.StatusCode.RESOURCE_EXHAUSTED)
            context.set_details(details)
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except EmptyEvalResultError as e:
            logging.warning(f"Eval produced no results: {e}")
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except ReportingConfigError as e:
            logging.warning(f"Eval rejected invalid reporting config: {e}")
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except ReportingError as e:
            logging.error(f"Eval reporting failed: {e}")
            context.set_code(grpc.StatusCode.INTERNAL)
            context.set_details(str(e))
            return eval_response_pb2.EvalResponse(session_id=session_id)

        except Exception as e:
            display_config = "Unknown"
            # Attempt retrieval of configuration details if successfully loaded
            try:
                loaded_config = SESSIONMANAGER.get_session(
                    rpc_id_var.get()).get("config", {})
                cand = loaded_config.get("dataset_config", "Unknown")
                g3_idx = cand.find("google3/")
                display_config = cand[g3_idx:] if g3_idx != -1 else cand
            except Exception as e_ctx:
                # Best effort retrieval of metadata for tracing. Do not mask original fault.
                logging.debug(
                    f"Unable to determine active dataset path for log context: {e_ctx}")

            logging.exception(
                f"gRPC Eval failed for config/dataset '{display_config}': {e}")
            raise
        finally:
            try:
                confined_session_dir_var.reset(token)
            finally:
                if cleanup is not None and not cleanup.done():
                    self._defer_unlock(cleanup, session_id, session)
                else:
                    SESSIONMANAGER.release_execution_lock(session_id, expected=session)

    def _defer_unlock(
        self, cleanup: asyncio.Task[None], session_id: str, session: dict
    ) -> None:
        """Keep the session busy until the last worker and teardown finish."""
        self._pending_cleanups.add(cleanup)

        def done(task: asyncio.Task[None]) -> None:
            self._pending_cleanups.discard(task)
            SESSIONMANAGER.release_execution_lock(session_id, expected=session)
            if not task.cancelled() and task.exception() is not None:
                logging.warning("Deferred Eval cleanup failed for session %s", session_id)

        cleanup.add_done_callback(done)
        logging.info("Deferred Eval cleanup for session %s", session_id)

    async def Interact(
        self,
        request_iterator: AsyncIterator[eval_request_pb2.EvalInputRequest],
        context: grpc.ServicerContext,
    ) -> AsyncGenerator[eval_request_pb2.EvalInputRequest, None]:
        """Bidirectional stream linking Google3 Agents to Evalbench Orchestrators."""
        session_id = rpc_id_var.get()
        try:
            session_dir = _resolve_rpc_session_dir(session_id)
        except ValueError:
            logging.warning(
                "Rejecting Interact RPC: invalid session_id %r", session_id
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Missing or invalid session_id")
            return
        try:
            session = SESSIONMANAGER.acquire_execution_lock(session_id)
        except SessionActiveError:
            logging.warning(
                "Rejecting Interact RPC for session %s: session is already active.",
                session_id,
            )
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session is already active")
            return
        if session is None:
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session not configured")
            return
        try:
            async with contextlib.aclosing(
                self._interact_locked(
                    session_id, session, session_dir, request_iterator, context
                )
            ) as responses:
                async for response in responses:
                    yield response
        finally:
            SESSIONMANAGER.release_execution_lock(session_id)

    async def _interact_locked(
        self,
        session_id: str,
        session: dict,
        session_dir: str,
        request_iterator: AsyncIterator[eval_request_pb2.EvalInputRequest],
        context: grpc.ServicerContext,
    ) -> AsyncGenerator[eval_request_pb2.EvalInputRequest, None]:
        config, db_configs, model_config, setup_config = load_session_configs(
            session)

        if config is None:
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session not configured")
            return

        caller = (
            callerauth.alts_identity(context.auth_context())
            if self.caller_policy is not None
            else None
        )
        try:
            _check_host_scorers("Interact", config, self.caller_policy, caller)
        except _HostScorerNotPermittedError as e:
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return

        is_bidirectional = session.get(
            "bidirectional_stream", False) if session else False

        if not is_bidirectional:
            error_msg = (
                "Interact must be used with bidirectional streaming"
            )
            logging.error(error_msg)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(error_msg)
            return
        logging.info("Starting a bidirectional Interact stream...")

        config["session_id"] = session_id

        # Create thread-safe queues
        in_queue = {}  # Google3 -> Evalbench (mapped by conversation_id)
        out_queue = queue.Queue()  # Evalbench -> Google3

        config["grpc_in_queues"] = in_queue
        config["grpc_out_queue"] = out_queue
        logging.info(f"CONFIG: {redact_secrets(config)}")
        generator = model_config.get("generator")

        if generator != "grpc_proxy":
            error_msg = (
                "Interactive evaluation failed: must use 'grpc_proxy' generator"
            )
            logging.error(error_msg)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(error_msg)
            return

        # Load dataset and instantiate the Orchestrator. dataset_config is
        # optional (datasetless orchestrators drive from the run config).
        dataset_config_json = config.get("dataset_config")
        try:
            dataset_dict = _load_client_dataset(
                dataset_config_json, config, session_dir=session_dir
            )
        except (_InvalidDatasetError, ValueError) as e:
            logging.warning("Interact rejected dataset: %s", e)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return

        dataset = []
        for _, item_list in dataset_dict.items():
            dataset.extend(item_list)

        num_evals = config.get("num_evals_to_run")
        if num_evals and int(num_evals) > 0:
            dataset = dataset[:int(num_evals)]

        # Keep set/reset synchronous (no await/yield) so closing this async
        # generator from another task cannot fail ContextVar.reset().
        token = confined_session_dir_var.set(session_dir)
        try:
            orchestrator = get_orchestrator(
                config, db_configs, setup_config, report_progress=True)
            ctx = contextvars.copy_context()
        except mcp_tools.McpToolsNotPermittedError as e:
            logging.warning("Interact rejected MCP tools source: %s", e)
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return
        except mcp_tools.McpToolsInvalidConfigError as e:
            logging.warning(
                "Interact rejected invalid MCP tools config: %s", e
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return
        except (SessionPathConfinementError, ConfinedFileTooLargeError) as e:
            logging.warning(
                "Interact rejected confined path or resource: %s", e
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return
        except secretauth.SecretNotPermittedError as e:
            logging.warning("Interact rejected a secret request: %s", e)
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return
        finally:
            confined_session_dir_var.reset(token)
        executor = get_eval_executor()

        queue_entry = (in_queue, out_queue)
        try:
            PROXY_QUEUES[session_id] = queue_entry

            def _cleanup_on_drop(ctx):
                if PROXY_QUEUES.get(session_id) is queue_entry:
                    PROXY_QUEUES.pop(session_id, None)
                    logging.info(
                        f"Cleaned up proxy queues for session {session_id} via disconnect callback")

            context.add_done_callback(_cleanup_on_drop)

            eval_task = executor.run(ctx.run, orchestrator.evaluate, dataset)

            async def read_from_client():
                """Reads messages from the Google3 client stream."""
                async for response in request_iterator:
                    conv_id = str(
                        getattr(response, "conversation_id", getattr(response, "id", "")))
                    logging.debug(
                        "Server-Inbound: Received from Google3 for conv_id %s", conv_id)

                    if conv_id in in_queue:
                        logging.info(
                            f"[TRACE] Server-Inbound: Matched {conv_id} to active thread. Unblocking...")
                        in_queue[conv_id].put(response)
                    else:
                        logging.error(
                            "Server-Inbound: Orphaned reply! conv_id: '%s' not in active queues. Active keys: %s",
                            conv_id, list(in_queue.keys())
                        )
            read_task = asyncio.create_task(read_from_client())

            # Yield Loop: Read from out_queue and yield to Google3
            while True:
                if eval_task.done():
                    logging.info(
                        "Evaluator task finished for session %s.", session_id)
                    try:
                        eval_task.result()  # Propagate exceptions
                    except mcp_tools.McpToolsNotPermittedError as e:
                        logging.warning(
                            "Interact rejected MCP tools source: %s", e
                        )
                        read_task.cancel()
                        try:
                            await read_task
                        except asyncio.CancelledError:
                            logging.debug("Read task cancelled as expected.")
                        context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                        context.set_details(str(e))
                        return
                    except mcp_tools.McpToolsInvalidConfigError as e:
                        logging.warning(
                            "Interact rejected invalid MCP tools config: %s", e
                        )
                        read_task.cancel()
                        try:
                            await read_task
                        except asyncio.CancelledError:
                            logging.debug("Read task cancelled as expected.")
                        context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                        context.set_details(str(e))
                        return
                    except (
                        SessionPathConfinementError,
                        ConfinedFileTooLargeError,
                    ) as e:
                        logging.warning(
                            "Interact rejected confined path or resource: %s",
                            e,
                        )
                        read_task.cancel()
                        context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                        context.set_details(str(e))
                        return
                    except secretauth.SecretNotPermittedError as e:
                        logging.warning(
                            "Interact rejected a secret request: %s", e
                        )
                        read_task.cancel()
                        try:
                            await read_task
                        except asyncio.CancelledError:
                            logging.debug("Read task cancelled as expected.")
                        context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                        context.set_details(str(e))
                        return
                    except Exception as e:
                        logging.error(
                            "Orchestrator/Evaluator task failed: %s", e, exc_info=True)
                    break

                if SESSIONMANAGER.get_session(session_id) is None:
                    logging.warning(
                        f"Session {session_id} deleted. Terminating stream.")
                    context.set_code(grpc.StatusCode.NOT_FOUND)
                    context.set_details("Session deleted")
                    return

                try:
                    out_request: eval_request_pb2.EvalInputRequest = await asyncio.to_thread(out_queue.get, True, 1.0)

                    logging.debug(
                        "Server-Outbound: Yielding to Google3 for conv_id %s", out_request.conversation_id)
                    yield out_request

                except queue.Empty:
                    continue  # Loop back and check if eval_task is done
                except Exception as e:
                    import traceback
                    logging.error(
                        "Server-Outbound: Yield Loop error: %s", e, exc_info=True)
                    continue

            read_task.cancel()
            try:
                await read_task
            except asyncio.CancelledError:
                logging.debug("Read task cancelled as expected.")

            # Process final scoring and reporting
            job_id, run_time, results_tf, scores_tf = orchestrator.process()

            logging.info(
                "Offloading interactive results processing to thread pool...")

            try:
                summary = await executor.run(
                    ctx.run,
                    _process_results,
                    None,
                    job_id,
                    run_time,
                    results_tf,
                    scores_tf,
                    None,  # Added None for multi_trial_scores_tf
                    config,
                    with_agent_version(model_config, orchestrator),
                    db_configs,
                    None,
                    _should_fail_on_reporting_errors(config, has_summary=True),
                )
            except ReportingConfigError as e:
                logging.warning(
                    "Interact rejected invalid reporting config: %s", e
                )
                context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                context.set_details(str(e))
                return
            except ReportingError as e:
                logging.error("Interact reporting failed: %s", e)
                context.set_code(grpc.StatusCode.INTERNAL)
                context.set_details(str(e))
                return
            logging.info(
                f"Finished Interactive Job ID {job_id}. Summary: {summary}")

            # Send the final payload back to the client to close the stream cleanly.
            final_request = eval_request_pb2.EvalInputRequest()
            final_request.payload = json.dumps(
                {"job_id": job_id, "summary": summary})

            if dataset:
                first_item = dataset[0]
                conv_id = str(getattr(first_item, "id", ""))
                if conv_id:
                    final_request.conversation_id = conv_id
            logging.info(f"Yielding final summary payload: {final_request}")
            yield final_request

        finally:
            # Clean up the global registry to prevent memory leaks.
            if PROXY_QUEUES.get(session_id) is queue_entry:
                PROXY_QUEUES.pop(session_id, None)
                logging.info(f"Cleaned up proxy queues for session {session_id}")

    async def AgentInteract(
        self,
        request_iterator: AsyncIterator[eval_agent_pb2.AgentStreamMessage],
        context: grpc.ServicerContext,
    ) -> AsyncGenerator[eval_agent_pb2.AgentStreamMessage, None]:
        """Bidirectional stream linking remote autonomous agents to Evalbench
        AgentEvaluator.
        """
        session_id = rpc_id_var.get()
        try:
            session_dir = _resolve_rpc_session_dir(session_id)
        except ValueError:
            logging.warning(
                "Rejecting AgentInteract RPC: invalid session_id %r", session_id
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details("Missing or invalid session_id")
            return
        try:
            session = SESSIONMANAGER.acquire_execution_lock(session_id)
        except SessionActiveError:
            logging.warning(
                "Rejecting AgentInteract RPC for session %s: session is already active.",
                session_id,
            )
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session is already active")
            return
        if session is None:
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session not configured")
            return
        try:
            async with contextlib.aclosing(
                self._agent_interact_locked(
                    session_id, session, session_dir, request_iterator, context
                )
            ) as responses:
                async for response in responses:
                    yield response
        finally:
            SESSIONMANAGER.release_execution_lock(session_id)

    async def _agent_interact_locked(
        self,
        session_id: str,
        session: dict,
        session_dir: str,
        request_iterator: AsyncIterator[eval_agent_pb2.AgentStreamMessage],
        context: grpc.ServicerContext,
    ) -> AsyncGenerator[eval_agent_pb2.AgentStreamMessage, None]:
        config, db_configs, model_config, setup_config = load_session_configs(
            session
        )

        if config is None:
            context.set_code(grpc.StatusCode.FAILED_PRECONDITION)
            context.set_details("Session not configured")
            return

        caller = (
            callerauth.alts_identity(context.auth_context())
            if self.caller_policy is not None
            else None
        )
        try:
            _check_host_scorers(
                "AgentInteract", config, self.caller_policy, caller
            )
        except _HostScorerNotPermittedError as e:
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return

        is_bidirectional = (
            session.get("bidirectional_stream", False) if session else False
        )
        if not is_bidirectional:
            error_msg = (
                "AgentInteract must be used with bidirectional streaming"
            )
            logging.error(error_msg)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(error_msg)
            return

        generator = (model_config or {}).get("generator")
        if generator != "agent_grpc_proxy":
            error_msg = (
                "AgentInteract stream failed: run config must use "
                f"'agent_grpc_proxy' generator (received '{generator}')"
            )
            logging.error(error_msg)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(error_msg)
            return

        logging.info(
            "Starting an AgentInteract bidirectional stream for session %s...",
            session_id,
        )
        config["session_id"] = session_id

        inboxes: dict[str, queue.Queue] = {}  # correlation_id -> queue.Queue
        out_queue = queue.Queue()  # Evalbench -> worker

        config["agent_inboxes"] = inboxes
        config["agent_out_queue"] = out_queue
        queue_entry = (inboxes, out_queue)

        # Load dataset and instantiate orchestrator
        dataset_config_json = config.get("dataset_config")
        try:
            dataset_dict = _load_client_dataset(
                dataset_config_json, config, session_dir=session_dir
            )
        except (_InvalidDatasetError, ValueError) as e:
            logging.warning("AgentInteract rejected dataset: %s", e)
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return

        dataset = []
        for _, item_list in dataset_dict.items():
            dataset.extend(item_list)

        num_evals = config.get("num_evals_to_run")
        if num_evals and int(num_evals) > 0:
            dataset = dataset[:int(num_evals)]

        # Keep set/reset synchronous (no await/yield) so closing this async
        # generator from another task cannot fail ContextVar.reset().
        token = confined_session_dir_var.set(session_dir)
        try:
            orchestrator = get_orchestrator(
                config, db_configs, setup_config, report_progress=True
            )
            ctx = contextvars.copy_context()
        except mcp_tools.McpToolsNotPermittedError as e:
            logging.warning("AgentInteract rejected MCP tools source: %s", e)
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return
        except mcp_tools.McpToolsInvalidConfigError as e:
            logging.warning(
                "AgentInteract rejected invalid MCP tools config: %s", e
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return
        except (SessionPathConfinementError, ConfinedFileTooLargeError) as e:
            logging.warning(
                "AgentInteract rejected confined path or resource: %s", e
            )
            context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
            context.set_details(str(e))
            return
        except secretauth.SecretNotPermittedError as e:
            logging.warning("AgentInteract rejected a secret request: %s", e)
            context.set_code(grpc.StatusCode.PERMISSION_DENIED)
            context.set_details(str(e))
            return
        finally:
            confined_session_dir_var.reset(token)
        executor = get_eval_executor()

        read_task = None
        try:
            AGENT_GRPC_PROXY_QUEUES[session_id] = queue_entry

            def _cleanup_on_drop(ctx):
                if AGENT_GRPC_PROXY_QUEUES.get(session_id) is queue_entry:
                    AGENT_GRPC_PROXY_QUEUES.pop(session_id, None)
                    logging.info(
                        "Cleaned up agent proxy queues for session %s",
                        session_id,
                    )

            context.add_done_callback(_cleanup_on_drop)

            async def run_eval_and_process():
                await executor.run(ctx.run, orchestrator.evaluate, dataset)
                (
                    job_id,
                    run_time,
                    results_tf,
                    scores_tf,
                    multi_trial_scores_tf,
                ) = orchestrator.process()
                logging.info("Processing agent evaluation results...")
                summary = await executor.run(
                    ctx.run,
                    _process_results,
                    None,
                    job_id,
                    run_time,
                    results_tf,
                    scores_tf,
                    multi_trial_scores_tf,
                    with_containerization_override(config, orchestrator),
                    with_agent_version(model_config, orchestrator),
                    db_configs,
                    getattr(orchestrator, "expected_trials", None),
                    _should_fail_on_reporting_errors(config, has_summary=True),
                )
                return job_id, summary

            eval_task = asyncio.create_task(run_eval_and_process())

            async def read_from_client():
                async for response in request_iterator:
                    corr_id = response.correlation_id
                    logging.info(
                        "Server-Inbound: Received AgentStreamMessage "
                        "(correlation_id=%s, payload=%s)",
                        corr_id,
                        response.WhichOneof("payload"),
                    )
                    if corr_id in inboxes:
                        inboxes[corr_id].put(response)
                    else:
                        logging.warning(
                            "Server-Inbound: Orphaned AgentStreamMessage "
                            "correlation_id '%s' (active inboxes: %s)",
                            corr_id,
                            list(inboxes.keys()),
                        )

            read_task = asyncio.create_task(read_from_client())

            # Yield loop: pop from out_queue and yield to worker
            job_id = None
            summary = None
            while True:
                if eval_task.done():
                    logging.info(
                        "Agent Evaluator & Reporting task finished for "
                        "session %s.",
                        session_id,
                    )
                    try:
                        job_id, summary = eval_task.result()
                    except mcp_tools.McpToolsNotPermittedError as e:
                        logging.warning(
                            "AgentInteract rejected MCP tools source: %s", e
                        )
                        context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                        context.set_details(str(e))
                        return
                    except mcp_tools.McpToolsInvalidConfigError as e:
                        logging.warning(
                            "AgentInteract rejected invalid MCP tools config: %s",
                            e,
                        )
                        context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                        context.set_details(str(e))
                        return
                    except (
                        SessionPathConfinementError,
                        ConfinedFileTooLargeError,
                    ) as e:
                        logging.warning(
                            "AgentInteract rejected confined path or "
                            "resource: %s",
                            e,
                        )
                        context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                        context.set_details(str(e))
                        return
                    except secretauth.SecretNotPermittedError as e:
                        logging.warning(
                            "AgentInteract rejected a secret request: %s", e
                        )
                        context.set_code(grpc.StatusCode.PERMISSION_DENIED)
                        context.set_details(str(e))
                        return
                    except ReportingConfigError as e:
                        logging.warning(
                            "AgentInteract rejected invalid reporting config: %s",
                            e,
                        )
                        context.set_code(grpc.StatusCode.INVALID_ARGUMENT)
                        context.set_details(str(e))
                        return
                    except ReportingError as e:
                        logging.error("AgentInteract reporting failed: %s", e)
                        context.set_code(grpc.StatusCode.INTERNAL)
                        context.set_details(str(e))
                        return
                    except Exception as e:
                        logging.error(
                            "Agent Evaluator & Reporting task failed: %s",
                            e,
                            exc_info=True,
                        )
                        context.set_code(grpc.StatusCode.INTERNAL)
                        context.set_details(f"Agent evaluation failed: {e}")
                        return
                    break

                if SESSIONMANAGER.get_session(session_id) is None:
                    logging.warning(
                        "Session %s deleted. Terminating stream.",
                        session_id,
                    )
                    context.set_code(grpc.StatusCode.NOT_FOUND)
                    context.set_details("Session deleted")
                    return

                try:
                    out_msg: eval_agent_pb2.AgentStreamMessage = (
                        await asyncio.to_thread(out_queue.get, True, 0.5)
                    )
                    logging.info(
                        "Server-Outbound: Yielding AgentStreamMessage "
                        "(correlation_id=%s, payload=%s)",
                        out_msg.correlation_id,
                        out_msg.WhichOneof("payload"),
                    )
                    yield out_msg
                except queue.Empty:
                    continue
                except Exception as e:
                    logging.error(
                        "Server-Outbound: Error yielding message: %s",
                        e,
                        exc_info=True,
                    )
                    continue

            # Flush any remaining messages from out_queue before finishing
            while not out_queue.empty():
                try:
                    out_msg = out_queue.get_nowait()
                    yield out_msg
                except Exception:
                    break

            read_task.cancel()
            try:
                await read_task
            except asyncio.CancelledError:
                # Expected when cleaning up inbound reader task upon eval
                pass

            if job_id and summary:
                logging.info(
                    "Finished Agent Evaluation Job ID %s. Summary: %s",
                    job_id,
                    summary,
                )
                final_msg = eval_agent_pb2.AgentStreamMessage(
                    session_id=session_id,
                    correlation_id="final_summary",
                    session_summary=eval_agent_pb2.SessionSummaryMessage(
                        job_id=job_id,
                        summary_json=json.dumps(summary),
                    ),
                )
                yield final_msg

        finally:
            if read_task is not None and not read_task.done():
                read_task.cancel()
                try:
                    await read_task
                except asyncio.CancelledError:
                    # Expected during stream cleanup after cancelling read_task.
                    pass
            if AGENT_GRPC_PROXY_QUEUES.get(session_id) is queue_entry:
                AGENT_GRPC_PROXY_QUEUES.pop(session_id, None)
                logging.info(
                    "Cleaned up agent proxy queues for session %s",
                    session_id,
                )


def _summary_count(value) -> float | int:
    """Returns a result count without truncation.

    Partial-credit and averaged metrics report a fractional count, which int()
    truncates. A whole count stays an int.
    """
    count = float(value)
    return int(count) if count.is_integer() else round(count, 2)


def _should_fail_on_reporting_errors(config, *, has_summary: bool) -> bool:
    """Returns whether reporting errors should fail the gRPC RPC.

    Defaults to True across Eval, Interact, and AgentInteract (matching
    evalbench.py) so callers never receive OK with missing reporting outputs.
    Callers that receive a summary payload can opt into best-effort reporting
    (OK + summary["reporting_errors"]) with `ignore_reporting_errors: true`.
    """
    if config.get("ignore_reporting_errors"):
        if has_summary:
            return False
        logging.warning(
            "ignore_reporting_errors requires summary_in_response=true on "
            "Eval(); reporting errors will still fail this RPC."
        )
    return True


def _build_reporters(
    reporting_config, job_id, run_time
) -> tuple[list, list[dict[str, str]]]:
    """Constructs each configured reporter with per-reporter error isolation."""
    reporters = []
    errors: list[dict[str, str]] = []
    if reporting_config is None:
        return reporters, errors
    if not isinstance(reporting_config, dict):
        msg = (
            "Invalid 'reporting' config: expected a mapping, got "
            f"{type(reporting_config).__name__}"
        )
        logging.error(msg)
        errors.append({
            "reporter": "reporting",
            "stage": "config",
            "error": msg,
        })
        return reporters, errors
    for key, cfg in reporting_config.items():
        try:
            reporters.extend(get_reporters({key: cfg}, job_id, run_time))
        except Exception as exc:
            logging.exception(
                "Reporter %s failed to initialize: %s",
                key,
                exc,
            )
            errors.append({
                "reporter": str(key),
                "stage": "init",
                "error": str(exc),
            })
    return reporters, errors


def _store_reports(
    reporters, config_df, results_df, scores_df, summary_scores_df,
    run_stats_df=None,
) -> list[dict[str, str]]:
    """Writes evaluation outputs to each configured reporter.

    Isolates failures per reporter and per table/stage so an error on one table
    (e.g. an unshrinkable row in EVALS) or one reporter does not prevent other
    tables or reporters from flushing their outputs.

    Returns:
      A list of {"reporter": <class_name>, "stage": <table_name>,
      "error": <message>} dicts for any failed writes.
    """
    writes = [
        ("configs", lambda r: r.store(config_df, report.STORETYPE.CONFIGS)),
        ("evals", lambda r: r.store(results_df, report.STORETYPE.EVALS)),
        ("scores", lambda r: r.store(scores_df, report.STORETYPE.SCORES)),
        ("summary", lambda r: r.store(summary_scores_df, report.STORETYPE.SUMMARY)),
    ]
    if run_stats_df is not None:
        writes.append(("run_stats", lambda r: r.store_run_stats(run_stats_df)))

    errors: list[dict[str, str]] = []
    for reporter in reporters:
        name = type(reporter).__name__
        for stage, write_fn in writes:
            try:
                write_fn(reporter)
            except Exception as exc:
                logging.exception(
                    "Reporter %s failed while storing %s: %s",
                    name,
                    stage,
                    exc,
                )
                errors.append({
                    "reporter": name,
                    "stage": stage,
                    "error": str(exc),
                })
    return errors


def _process_results(
    reporters,
    job_id,
    run_time,
    results_tf,
    scores_tf,
    multi_trial_scores_tf,
    config,
    model_config,
    db_configs,
    expected_trials=None,
    fail_on_reporting_errors=True,
    can_start: Optional[Callable[[], bool]] = None,
):
    try:
        # Check after the executor queue, inside the try so cancellation
        # still removes the temporary files from evaluator.process().
        if can_start is not None and not can_start():
            raise asyncio.CancelledError()
        config_df = config_to_df(
            job_id,
            run_time,
            config,
            model_config,
            db_configs,
        )
        results = load_json(results_tf)
        results_df = report.get_dataframe(results)
        if results_df.empty:
            raise EmptyEvalResultError(
                "No matching evals were produced for this run. Check that the dataset, "
                "dialect filters, and database configuration line up."
            )
        report.quick_summary(results_df)
        scores = load_json(scores_tf)
        if multi_trial_scores_tf:
            multi_trial_scores = load_json(multi_trial_scores_tf)
            if multi_trial_scores:
                scores.extend(multi_trial_scores)
    finally:
        # k8s emptyDir /tmp does not auto cleanup, so always unlink temp files.
        for temp_path in (results_tf, scores_tf, multi_trial_scores_tf):
            if not temp_path:
                continue
            try:
                pathlib.Path(temp_path).unlink(missing_ok=True)
            except OSError as exc:
                logging.warning(
                    "Failed to unlink temp file %s: %s", temp_path, exc
                )

    num_prompts = len(set(r.get("prompt_id")
                      for r in results if r.get("prompt_id")))
    num_trials = config.get("num_trials", 1)
    scores_df, summary_scores_df = analyzer.analyze_result(
        scores, config, num_prompts=num_prompts, num_trials=num_trials
    )
    run_stats_df = runstats.compute_run_stats(
        scores_df, config, job_id, run_time, expected_trials)
    if run_stats_df is not None:
        summary_scores_df = runstats.add_suite_stats(
            summary_scores_df, scores_df, run_stats_df, config)
    summary_scores_df["job_id"] = job_id
    summary_scores_df["run_time"] = run_time

    if reporters is None:
        reporters, reporting_errors = _build_reporters(
            config.get("reporting"), job_id, run_time
        )
    else:
        reporting_errors = []

    # Store the reports in specified outputs, isolating per-reporter failures
    # so healthy reporters still flush even if another reporter fails.
    reporting_errors.extend(
        _store_reports(
            reporters,
            config_df,
            results_df,
            scores_df,
            summary_scores_df,
            run_stats_df,
        )
    )

    if fail_on_reporting_errors and reporting_errors:
        if all(err.get("stage") == "config" for err in reporting_errors):
            raise ReportingConfigError(
                f"Invalid reporting config for job {job_id}: {reporting_errors}"
            )
        raise ReportingError(
            f"Reporting failed for job {job_id}: {reporting_errors}"
        )

    # Build summary dict from summary_scores_df
    summary = {"total": 0, "scores": {}}
    for _, row in summary_scores_df.iterrows():
        name = row.get("metric_name", "")
        total = int(row.get("total_results_count", 0))
        summary["total"] = total
        summary["scores"][name] = _summary_count(
            row.get("correct_results_count", 0))

    # Add generation latency percentiles
    if "sql_generator_time" in results_df.columns:
        latencies = results_df["sql_generator_time"].dropna().astype(float)
        if not latencies.empty:
            summary["generation_latency"] = {
                "p50": round(latencies.quantile(0.5), 2),
                "p90": round(latencies.quantile(0.9), 2),
            }

    if reporting_errors:
        summary["reporting_errors"] = reporting_errors

    return summary
