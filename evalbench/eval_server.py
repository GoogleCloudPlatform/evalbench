import os
import sys
from absl import logging

import logging as py_logging
from util.context import enable_server_session_confinement, rpc_id_var


# --- Logging Initialization (MUST happen before other imports) ---


class UncloseableStream:
    def __init__(self, stream):
        self.stream = stream

    def write(self, data):
        self.stream.write(data)

    def flush(self):
        self.stream.flush()

    def close(self):
        pass  # Do not close the underlying stream


class SessionIdFilter(py_logging.Filter):
    def filter(self, record):
        record.session_id = rpc_id_var.get()
        return True


logging.use_absl_handler()
python_handler = logging.get_absl_handler().python_handler
python_handler.stream = UncloseableStream(sys.stdout)

formatter = py_logging.Formatter(
    '%(asctime)s [%(session_id)s] %(levelname)s '
    '%(filename)s:%(lineno)d: %(message)s'
)
python_handler.setFormatter(formatter)
python_handler.addFilter(SessionIdFilter())


# --- Remaining Imports ---
import asyncio
from collections.abc import Sequence

from absl import app
from absl import flags
import grpc
import util
from util import bindhost
from util import callerauth
from util import health
from util import secretauth
from util.config import disable_yaml_env_expansion
from util.dataform_workspace import enforce_dynamic_dataform_repositories
from util.netguard import restrict_mcp_tools
from evalproto import eval_service_pb2_grpc

_LOCALHOST = flags.DEFINE_bool(
    "localhost",
    False,
    "Serve without ALTS on the loopback interface. ALTS is only available on "
    "GCP, so this is useful for local testing. Set EVALBENCH_HOST to bind "
    "another interface.",
)
_ALLOW_LOCAL_DEA_ENV = flags.DEFINE_bool(
    "allow_local_dea_env",
    False,
    "Allow DataEngineeringAgentGenerator model_env='local' on this server. "
    "Disabled by default so client configs cannot target local ports on "
    "the eval server.",
)

PORT = os.getenv("PORT", 50051)
# Each inbound message on any EvalService RPC may be up to 32 MiB
# (gRPC default: 4 MiB) so EvalConfigRequest can bundle large resources.
# The send limit stays at gRPC's default (unlimited); clients enforce
# their own receive limit.
_MAX_GRPC_RECEIVE_MESSAGE_BYTES = 32 * 1024 * 1024
_cleanup_coroutines = []


async def _serve():
    """Starts the server."""
    logging.info("Starting server")
    disable_yaml_env_expansion()
    restrict_mcp_tools()
    enable_server_session_confinement()
    enforce_dynamic_dataform_repositories()

    # Only ALTS gives the identity of a caller, so only the ALTS server has a
    # caller policy. Settings that give no usable policy stop the start here.
    use_alts = not _LOCALHOST.value
    caller_policy = callerauth.CallerPolicy.from_env() if use_alts else None
    host = bindhost.resolve_bind_host(
        localhost=_LOCALHOST.value,
        env_host=os.getenv("EVALBENCH_HOST"),
    )
    restrict_secrets = (
        use_alts
        or not bindhost.is_loopback(host)
        or bool(os.getenv(secretauth.SECRET_CHECK_SETTING, "").strip())
    )
    secret_policy = (
        secretauth.SecretPolicy.from_env() if restrict_secrets else None
    )
    if restrict_secrets:
        secretauth.restrict_secret_access()

    # Import eval_service after caller and secret policy validation so invalid
    # settings exit before loading heavy dependencies and reach supervisord
    # FATAL.
    from eval_service import EvalServicer
    from eval_service import SessionManagerInterceptor

    health_state = health.HealthState()
    health_server = health.start_health_server(health_state)
    heartbeat = asyncio.create_task(health.run_heartbeat(health_state))

    interceptors = [
        SessionManagerInterceptor(
            "SessionManagerInterceptor", caller_policy=caller_policy),
    ]

    server = grpc.aio.server(
        interceptors=interceptors,
        options=[
            ("grpc.max_receive_message_length", _MAX_GRPC_RECEIVE_MESSAGE_BYTES),
        ],
    )
    servicer = (
        EvalServicer(caller_policy=caller_policy, allow_local_dea_env=True)
        if _ALLOW_LOCAL_DEA_ENV.value
        else EvalServicer(caller_policy=caller_policy)
    )
    eval_service_pb2_grpc.add_EvalServiceServicer_to_server(servicer, server)
    if secret_policy is not None:
        logging.info(
            "Secret check: %s. Permitted DB secrets: %s. "
            "Permitted model secrets: %s",
            secretauth.ENFORCE if secret_policy.enforce else secretauth.LOG,
            ", ".join(sorted(secret_policy.allowed_db_secrets)) or "none",
            ", ".join(sorted(secret_policy.allowed_model_secrets)) or "none",
        )
    if not use_alts:
        logging.info("Using localhost server insecure credentials per flag")
        if not bindhost.is_loopback(host):
            logging.warning(
                "EVALBENCH_HOST=%s: the server accepts connections without "
                "authentication from other machines.", host,
            )
        bound_port = server.add_insecure_port(f"{host}:{PORT}")
    else:
        logging.info("Using ALTS server credentials")
        logging.info(
            "Caller check: %s. Permitted callers: %s. "
            "Permitted script callers: %s. "
            "Permitted host scorers: %s. "
            "Permitted host scorer callers: %s",
            callerauth.ENFORCE if caller_policy.enforce else callerauth.LOG,
            ", ".join(sorted(caller_policy.allowed_callers)) or "none",
            ", ".join(sorted(caller_policy.script_allowed_callers)) or "none",
            ", ".join(sorted(caller_policy.allowed_host_scorers)) or "none",
            ", ".join(sorted(caller_policy.host_scorer_allowed_callers))
            or "none",
        )
        if caller_policy.allowed_callers:
            unlisted_script_callers = sorted(
                caller_policy.script_allowed_callers
                - caller_policy.allowed_callers
            )
            if unlisted_script_callers:
                logging.warning(
                    "%s includes callers not in %s: %s",
                    callerauth.SCRIPT_ALLOWED_CALLERS_SETTING,
                    callerauth.ALLOWED_CALLERS_SETTING,
                    ", ".join(unlisted_script_callers),
                )
            unlisted_host_scorer_callers = sorted(
                caller_policy.host_scorer_allowed_callers
                - caller_policy.allowed_callers
            )
            if unlisted_host_scorer_callers:
                logging.warning(
                    "%s includes callers not in %s: %s",
                    callerauth.HOST_SCORER_ALLOWED_CALLERS_SETTING,
                    callerauth.ALLOWED_CALLERS_SETTING,
                    ", ".join(unlisted_host_scorer_callers),
                )
        if bool(caller_policy.allowed_host_scorers) != bool(
            caller_policy.host_scorer_allowed_callers
        ):
            logging.warning(
                "Host-executed scorers require both %s and %s to be non-empty.",
                callerauth.ALLOWED_HOST_SCORERS_SETTING,
                callerauth.HOST_SCORER_ALLOWED_CALLERS_SETTING,
            )
        creds = grpc.alts_server_credentials()
        bound_port = server.add_secure_port(f"{host}:{PORT}", creds)

    if bound_port == 0:
        raise RuntimeError(f"Failed to bind to port {PORT} on host {host}!")
    await server.start()
    health_state.set_serving(True)
    logging.info("Server started")

    async def server_graceful_shutdown():
        logging.info("Starting graceful shutdown...")
        health_state.set_serving(False)
        await server.stop(5)
        heartbeat.cancel()
        if health_server is not None:
            health_server.shutdown()

    _cleanup_coroutines.append(server_graceful_shutdown())
    await server.wait_for_termination()


def main(argv: Sequence[str]) -> None:
    if len(argv) > 1:
        raise app.UsageError("Too many command-line arguments.")

    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    try:
        loop.run_until_complete(_serve())
    except KeyboardInterrupt:
        util.get_SessionManager().shutdown()
    finally:
        loop.run_until_complete(asyncio.gather(*_cleanup_coroutines))
        loop.close()


if __name__ == "__main__":
    app.run(main)
