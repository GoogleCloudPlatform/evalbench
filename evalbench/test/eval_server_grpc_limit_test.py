"""Tests eval_server's 32 MiB gRPC receive message size limit."""

import os
import subprocess
import sys
import types
import unittest
import unittest.mock

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_EXPECTED_MAX_RECEIVE_BYTES = 32 * 1024 * 1024
_ACCEPTED_PAYLOAD_BYTES = 5 * 1024 * 1024
_REJECTED_PAYLOAD_BYTES = _EXPECTED_MAX_RECEIVE_BYTES + 1024


def _install_stub_eval_service() -> None:
    """Stubs eval_service so importing eval_server skips heavy ML/DB deps."""
    import grpc
    from evalproto import eval_response_pb2
    from evalproto import eval_service_pb2_grpc

    class _PassThroughInterceptor(grpc.aio.ServerInterceptor):
        def __init__(self, tag: str) -> None:
            del tag

        async def intercept_service(self, continuation, handler_call_details):
            return await continuation(handler_call_details)

    class _AckEvalServicer(eval_service_pb2_grpc.EvalServiceServicer):
        async def EvalConfig(self, request, context):
            del context
            received = sum(len(r.content) for r in request.resources)
            return eval_response_pb2.EvalResponse(
                response="ack", session_id=str(received)
            )

    stub_module = types.ModuleType("eval_service")
    stub_module.EvalServicer = _AckEvalServicer
    stub_module.SessionManagerInterceptor = _PassThroughInterceptor
    sys.modules["eval_service"] = stub_module


async def _send_eval_config_requests(port: int) -> None:
    import grpc
    from evalproto import eval_config_pb2
    from evalproto import eval_service_pb2_grpc

    def _make_request(payload_bytes: int):
        return eval_config_pb2.EvalConfigRequest(
            yaml_config=b"experiment_name: grpc_limit_test\n",
            resources=[
                eval_config_pb2.Google3Resources(
                    address="skills/payload.bin",
                    content=b"a" * payload_bytes,
                )
            ],
        )

    async with grpc.aio.insecure_channel(f"127.0.0.1:{port}") as channel:
        stub = eval_service_pb2_grpc.EvalServiceStub(channel)
        response = await stub.EvalConfig(
            _make_request(_ACCEPTED_PAYLOAD_BYTES),
            metadata=[("client-rpc-id", "grpc_limit_5mib")],
        )
        if (
            response.response != "ack"
            or response.session_id != str(_ACCEPTED_PAYLOAD_BYTES)
        ):
            raise AssertionError(f"Unexpected EvalConfig response: {response}")

        try:
            await stub.EvalConfig(
                _make_request(_REJECTED_PAYLOAD_BYTES),
                metadata=[("client-rpc-id", "grpc_limit_over_32mib")],
            )
        except grpc.aio.AioRpcError as err:
            if err.code() != grpc.StatusCode.RESOURCE_EXHAUSTED:
                raise AssertionError(
                    f"Expected RESOURCE_EXHAUSTED, got {err.code()}: "
                    f"{err.details()}"
                ) from err
        else:
            raise AssertionError(
                "Expected EvalConfig above 32 MiB to fail with "
                "RESOURCE_EXHAUSTED"
            )


def _run_eval_server_check() -> None:
    """Runs eval_server.main() in an isolated child to verify receive limits."""
    _install_stub_eval_service()

    import eval_server
    import grpc
    import util

    eval_server.flags.FLAGS(["eval_server.py", "--localhost"])
    real_grpc_server = grpc.aio.server
    exercised = False

    def _spy_grpc_server(*args, **kwargs):
        actual_limit = dict(kwargs.get("options") or ()).get(
            "grpc.max_receive_message_length"
        )
        if actual_limit != _EXPECTED_MAX_RECEIVE_BYTES:
            raise AssertionError(
                f"Expected grpc.max_receive_message_length="
                f"{_EXPECTED_MAX_RECEIVE_BYTES}, got {kwargs.get('options')!r}"
            )
        server = real_grpc_server(*args, **kwargs)
        real_add_port = server.add_insecure_port
        bound_port = 0

        def _add_insecure_port(address):
            nonlocal bound_port
            bound_port = real_add_port(address)
            return bound_port

        async def _wait_for_termination():
            nonlocal exercised
            await _send_eval_config_requests(bound_port)
            exercised = True

        server.add_insecure_port = _add_insecure_port
        server.wait_for_termination = _wait_for_termination
        return server

    with (
        unittest.mock.patch.object(
            eval_server.health,
            "start_health_server",
            return_value=None,
            autospec=True,
        ),
        unittest.mock.patch.object(
            grpc.aio,
            "server",
            side_effect=_spy_grpc_server,
            autospec=True,
        ),
    ):
        try:
            eval_server.main(["eval_server.py"])
        finally:
            util.get_SessionManager().shutdown()
    if not exercised:
        raise AssertionError("eval_server._serve() did not run server check")


class EvalServerGrpcLimitTest(unittest.TestCase):

    def test_eval_server_enforces_32mib_receive_limit(self):
        # Run in a subprocess so eval_server's module-level absl logging/flag
        # setup does not leak into the shared pytest process.
        env = os.environ.copy()
        proto_dir = os.path.join(_EVALBENCH_DIR, "evalproto")
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_EVALBENCH_DIR, proto_dir, env.get("PYTHONPATH")) if p
        )
        env["PORT"] = "0"
        env.pop("CLOUD_RUN", None)
        env.pop("EVALBENCH_HOST", None)

        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__), "--run-server-check"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        self.assertEqual(
            result.returncode,
            0,
            "eval_server check failed:\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--run-server-check":
        _run_eval_server_check()
    else:
        unittest.main()
