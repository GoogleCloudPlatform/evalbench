"""Tests for the bind host and transport selection of the eval server."""

import json
import os
import subprocess
import sys
import types
import unittest
import unittest.mock

from util import bindhost

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")


def _probe_eval_server_transport(localhost: bool) -> dict:
    """Runs eval_server._serve() with fake gRPC ports and reports its choices."""
    import grpc

    stub_eval_service = types.ModuleType("eval_service")
    stub_eval_service.EvalServicer = unittest.mock.MagicMock()
    stub_eval_service.SessionManagerInterceptor = unittest.mock.MagicMock()
    sys.modules["eval_service"] = stub_eval_service

    import eval_server

    argv = ["eval_server.py", "--localhost"] if localhost else ["eval_server.py"]
    eval_server.flags.FLAGS(argv)

    calls = []
    fake_server = unittest.mock.MagicMock()
    fake_server.add_insecure_port.side_effect = (
        lambda addr: calls.append(("insecure", addr)) or 50051
    )
    fake_server.add_secure_port.side_effect = (
        lambda addr, creds: calls.append(("secure", addr)) or 50051
    )
    fake_server.start = unittest.mock.AsyncMock()
    fake_server.wait_for_termination = unittest.mock.AsyncMock()
    fake_server.stop = unittest.mock.AsyncMock()

    with (
        unittest.mock.patch.object(
            eval_server.health, "start_health_server", return_value=None
        ),
        unittest.mock.patch.object(
            eval_server.eval_service_pb2_grpc,
            "add_EvalServiceServicer_to_server",
        ),
        unittest.mock.patch.object(grpc.aio, "server", return_value=fake_server),
        unittest.mock.patch.object(
            grpc, "alts_server_credentials", return_value=object()
        ),
    ):
        eval_server.main(["eval_server.py"])

    return {"calls": calls}


class ResolveBindHostTest(unittest.TestCase):

    def test_localhost_flag_binds_the_loopback_interface(self):
        host = bindhost.resolve_bind_host(localhost=True, env_host=None)
        self.assertEqual(host, "127.0.0.1")
        self.assertTrue(bindhost.is_loopback(host))

    def test_alts_server_binds_all_interfaces(self):
        host = bindhost.resolve_bind_host(localhost=False, env_host=None)
        self.assertEqual(host, "[::]")

    def test_evalbench_host_has_priority(self):
        host = bindhost.resolve_bind_host(localhost=True, env_host="0.0.0.0")
        self.assertEqual(host, "0.0.0.0")

    def test_empty_evalbench_host_is_ignored(self):
        host = bindhost.resolve_bind_host(localhost=True, env_host="")
        self.assertEqual(host, "127.0.0.1")


class EvalServerCloudRunIgnoredTest(unittest.TestCase):
    """CLOUD_RUN=True must not disable ALTS or widen the --localhost bind."""

    def _run_probe(self, localhost: bool, extra_env: dict[str, str]) -> list:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_EVALBENCH_DIR, _PROTO_DIR, env.get("PYTHONPATH")) if p
        )
        for var in (
            "EVALBENCH_HOST",
            "EVALBENCH_CALLER_CHECK",
            "EVALBENCH_ALLOWED_CALLERS",
        ):
            env.pop(var, None)
        env["PORT"] = "50051"
        env.update(extra_env)
        flag = "--probe-localhost" if localhost else "--probe-default"
        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__), flag],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(
            result.returncode, 0,
            f"probe failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        payload = json.loads(result.stdout.strip().splitlines()[-1])
        return payload["calls"]

    def test_cloud_run_env_still_uses_alts(self):
        calls = self._run_probe(localhost=False, extra_env={"CLOUD_RUN": "True"})
        self.assertEqual(calls, [["secure", "[::]:50051"]])

    def test_cloud_run_env_with_localhost_still_binds_loopback(self):
        calls = self._run_probe(localhost=True, extra_env={"CLOUD_RUN": "True"})
        self.assertEqual(calls, [["insecure", "127.0.0.1:50051"]])


class IsLoopbackTest(unittest.TestCase):

    def test_loopback_hosts(self):
        for host in ("127.0.0.1", "127.0.0.2", "localhost", "LOCALHOST",
                     "::1", "[::1]"):
            self.assertTrue(bindhost.is_loopback(host), host)

    def test_other_hosts(self):
        for host in ("[::]", "::", "0.0.0.0", "10.0.0.5", "example.com", ""):
            self.assertFalse(bindhost.is_loopback(host), host)


if __name__ == "__main__":
    if "--probe-default" in sys.argv:
        print(json.dumps(_probe_eval_server_transport(localhost=False)))
    elif "--probe-localhost" in sys.argv:
        print(json.dumps(_probe_eval_server_transport(localhost=True)))
    else:
        unittest.main()
