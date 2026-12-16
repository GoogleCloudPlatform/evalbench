"""Subprocess tests for eval_server.py ALTS caller-policy startup wiring."""

import json
import os
import subprocess
import sys
import types
import unittest
import unittest.mock

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")


def _probe_startup(localhost: bool) -> dict:
    """Runs eval_server._serve() with fake gRPC ports and records wiring."""
    import grpc

    captured = {
        "interceptor_called": False,
        "caller_policy": None,
        "health_started": False,
        "server_created": False,
        "ports": [],
        "error": None,
    }

    class _RecordingInterceptor:
        def __init__(self, tag: str, caller_policy=None) -> None:
            captured["interceptor_called"] = True
            if caller_policy is not None:
                captured["caller_policy"] = {
                    "enforce": caller_policy.enforce,
                    "allowed_callers": sorted(caller_policy.allowed_callers),
                }

    stub_eval_service = types.ModuleType("eval_service")
    stub_eval_service.EvalServicer = unittest.mock.MagicMock()
    stub_eval_service.SessionManagerInterceptor = _RecordingInterceptor
    sys.modules["eval_service"] = stub_eval_service

    import eval_server

    argv = ["eval_server.py", "--localhost"] if localhost else ["eval_server.py"]
    eval_server.flags.FLAGS(argv)

    fake_server = unittest.mock.MagicMock()
    fake_server.add_insecure_port.side_effect = (
        lambda addr: captured["ports"].append(["insecure", addr]) or 50051
    )
    fake_server.add_secure_port.side_effect = (
        lambda addr, creds: captured["ports"].append(["secure", addr]) or 50051
    )
    fake_server.start = unittest.mock.AsyncMock()
    fake_server.wait_for_termination = unittest.mock.AsyncMock()
    fake_server.stop = unittest.mock.AsyncMock()

    def _start_health(*args, **kwargs):
        captured["health_started"] = True
        return None

    def _create_server(*args, **kwargs):
        captured["server_created"] = True
        return fake_server

    try:
        with (
            unittest.mock.patch.object(
                eval_server.health, "start_health_server", side_effect=_start_health
            ),
            unittest.mock.patch.object(
                eval_server.eval_service_pb2_grpc,
                "add_EvalServiceServicer_to_server",
            ),
            unittest.mock.patch.object(
                grpc.aio, "server", side_effect=_create_server
            ),
            unittest.mock.patch.object(
                grpc, "alts_server_credentials", return_value=object()
            ),
        ):
            eval_server.main(["eval_server.py"])
    except Exception as e:
        captured["error"] = f"{type(e).__name__}: {e}"

    return captured


def _probe_fail_fast_before_eval_service_import() -> dict:
    """Verifies bad CallerPolicy fails before importing eval_service."""
    captured = {
        "eval_service_import_attempted": False,
        "eval_service_loaded": False,
        "error": None,
    }

    class _BlockEvalServiceFinder:
        def find_spec(self, fullname, path, target=None):
            if fullname == "eval_service" or fullname.startswith(
                "eval_service."
            ):
                captured["eval_service_import_attempted"] = True
                raise AssertionError(
                    "eval_service imported before CallerPolicy validation"
                )
            return None

    sys.modules.pop("eval_service", None)
    sys.meta_path.insert(0, _BlockEvalServiceFinder())

    import eval_server

    eval_server.flags.FLAGS(["eval_server.py"])
    try:
        eval_server.main(["eval_server.py"])
    except Exception as e:
        captured["error"] = f"{type(e).__name__}: {e}"
    captured["eval_service_loaded"] = "eval_service" in sys.modules
    return captured


class EvalServerCallerPolicyStartupTest(unittest.TestCase):
    """Covers eval_server._serve() policy loading, fail-fast, and wiring."""

    def _run_probe(
        self,
        localhost: bool = False,
        extra_env: dict[str, str] | None = None,
        flag: str | None = None,
    ) -> dict:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_EVALBENCH_DIR, _PROTO_DIR, env.get("PYTHONPATH")) if p
        )
        for var in (
            "CLOUD_RUN",
            "EVALBENCH_HOST",
            "EVALBENCH_CALLER_CHECK",
            "EVALBENCH_ALLOWED_CALLERS",
        ):
            env.pop(var, None)
        env["PORT"] = "50051"
        if extra_env:
            env.update(extra_env)

        probe_flag = flag or (
            "--probe-localhost" if localhost else "--probe-default"
        )
        result = subprocess.run(
            [sys.executable, os.path.abspath(__file__), probe_flag],
            env=env, capture_output=True, text=True, timeout=60, check=False,
        )
        self.assertEqual(
            result.returncode, 0,
            f"probe failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_alts_default_wires_log_policy_to_interceptor(self):
        out = self._run_probe()
        self.assertIsNone(out["error"])
        self.assertTrue(out["interceptor_called"])
        self.assertEqual(
            out["caller_policy"], {"enforce": False, "allowed_callers": []}
        )
        self.assertEqual(out["ports"], [["secure", "[::]:50051"]])

    def test_alts_enforce_wires_allowed_callers_to_interceptor(self):
        out = self._run_probe(extra_env={
            "EVALBENCH_CALLER_CHECK": "enforce",
            "EVALBENCH_ALLOWED_CALLERS": "b@example.com, a@example.com",
        })
        self.assertIsNone(out["error"])
        self.assertEqual(
            out["caller_policy"],
            {"enforce": True, "allowed_callers": ["a@example.com", "b@example.com"]},
        )
        self.assertEqual(out["ports"], [["secure", "[::]:50051"]])

    def test_alts_enforce_without_allowed_callers_fails_before_binding(self):
        out = self._run_probe(extra_env={
            "EVALBENCH_CALLER_CHECK": "enforce",
            "EVALBENCH_ALLOWED_CALLERS": "",
        })
        self.assertIsNotNone(out["error"])
        self.assertTrue(out["error"].startswith("ValueError:"), out["error"])
        self.assertFalse(out["health_started"])
        self.assertFalse(out["server_created"])
        self.assertEqual(out["ports"], [])

    def test_alts_invalid_mode_fails_before_binding(self):
        out = self._run_probe(extra_env={
            "EVALBENCH_CALLER_CHECK": "invalid",
            "EVALBENCH_ALLOWED_CALLERS": "a@example.com",
        })
        self.assertIsNotNone(out["error"])
        self.assertTrue(out["error"].startswith("ValueError:"), out["error"])
        self.assertFalse(out["health_started"])
        self.assertFalse(out["server_created"])
        self.assertEqual(out["ports"], [])

    def test_localhost_skips_caller_policy(self):
        out = self._run_probe(localhost=True, extra_env={
            "EVALBENCH_CALLER_CHECK": "enforce",
            "EVALBENCH_ALLOWED_CALLERS": "",
        })
        self.assertIsNone(out["error"])
        self.assertTrue(out["interceptor_called"])
        self.assertIsNone(out["caller_policy"])
        self.assertEqual(out["ports"], [["insecure", "127.0.0.1:50051"]])

    def test_alts_invalid_policy_fails_before_importing_eval_service(self):
        out = self._run_probe(
            extra_env={
                "EVALBENCH_CALLER_CHECK": "enforce",
                "EVALBENCH_ALLOWED_CALLERS": "",
            },
            flag="--probe-no-eval-service-import",
        )
        self.assertIsNotNone(out["error"])
        self.assertTrue(out["error"].startswith("ValueError:"), out["error"])
        self.assertFalse(out["eval_service_import_attempted"])
        self.assertFalse(out["eval_service_loaded"])

    def test_cloud_run_still_uses_alts_and_caller_policy(self):
        out = self._run_probe(extra_env={
            "CLOUD_RUN": "True",
            "EVALBENCH_CALLER_CHECK": "enforce",
            "EVALBENCH_ALLOWED_CALLERS": "a@example.com",
        })
        self.assertIsNone(out["error"])
        self.assertTrue(out["interceptor_called"])
        self.assertEqual(
            out["caller_policy"],
            {"enforce": True, "allowed_callers": ["a@example.com"]},
        )
        self.assertEqual(out["ports"], [["secure", "[::]:50051"]])


if __name__ == "__main__":
    if "--probe-default" in sys.argv:
        print(json.dumps(_probe_startup(localhost=False)))
    elif "--probe-localhost" in sys.argv:
        print(json.dumps(_probe_startup(localhost=True)))
    elif "--probe-no-eval-service-import" in sys.argv:
        print(json.dumps(_probe_fail_fast_before_eval_service_import()))
    else:
        unittest.main()
