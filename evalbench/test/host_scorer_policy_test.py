"""Tests for host-executed scorer opt-in gating on EvalServicer."""

import logging
import os
import tempfile
import unittest
from unittest.mock import patch

import grpc
import yaml

import eval_service
from evalproto import eval_config_pb2
from scorers import score
from util import callerauth
from util import config as config_util
from util import sessionmgr
from util.context import rpc_id_var

_CALLER = "caller-a@example.iam.gserviceaccount.com"
_OTHER = "caller-b@example.iam.gserviceaccount.com"
_SID = "host_scorer_session_0123456789"


class _Aborted(Exception):
    def __init__(self, code, details):
        super().__init__(details)
        self.code = code


class _FakeContext:
    def __init__(self, caller=_CALLER):
        self._caller = caller
        self.code = None
        self.details = None

    def auth_context(self):
        if self._caller is None:
            return {"transport_security_type": [b"insecure"]}
        return {
            "transport_security_type": [b"alts"],
            "service_account": [self._caller.encode()],
        }

    def set_code(self, code):
        self.code = code

    def set_details(self, details):
        self.details = details

    async def abort(self, code, details):
        self.code = code
        self.details = details
        raise _Aborted(code, details)


async def _empty_stream():
    if False:
        yield None


class ConfiguredHostScorersTest(unittest.TestCase):

    def test_host_executed_scorers_are_registered(self):
        self.assertTrue(
            callerauth.HOST_EXECUTED_SCORERS.issubset(score.DEFAULT_SCORERS)
        )

    def test_detects_direct_named_nested_and_skips_safe_or_delegated(self):
        cases = [
            ({"dataform_compile": {}}, ["dataform_compile"]),
            ({"dataform_run": None}, ["dataform_run"]),
            ({"dbt_compile": True}, ["dbt_compile"]),
            ({"dbt_run": False}, ["dbt_run"]),
            (
                {"anti_cheat": {"type": "python_scorer", "script_path": "a.py"}},
                ["python_scorer"],
            ),
            ({"custom_df": {"dataform_compile": {}}}, ["dataform_compile"]),
            ({123: {"type": "python_scorer", "script_path": "a.py"}}, ["python_scorer"]),
            ({"dataform_compile": {"delegated": True}}, []),
            ({"anti_cheat": {"type": "python_scorer", "delegated": True}}, []),
            ({"exact_match": {"type": "python_scorer"}}, []),
            ({"custom": {"type": "exact_match", "python_scorer": {}}}, []),
            ({"bad": {"type": ["python_scorer"]}}, []),
            ({"dataform_cloud_compile": {}, "dataform_cloud_run": {}}, []),
        ]
        for scorers_cfg, expected in cases:
            with self.subTest(scorers_cfg=scorers_cfg):
                self.assertEqual(
                    score.configured_host_scorers({"scorers": scorers_cfg}),
                    expected,
                )


class HostScorerPolicyRpcTest(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self._patches = [
            patch.object(
                eval_service, "SESSION_RESOURCES_PATH", self._tmp.name
            ),
            patch.object(
                sessionmgr, "SESSION_RESOURCES_PATH", self._tmp.name
            ),
            patch.object(
                config_util, "SESSION_RESOURCES_PATH", self._tmp.name
            ),
        ]
        for p in self._patches:
            p.start()
        self._mgr = eval_service.SESSIONMANAGER
        self._mgr.sessions.pop(_SID, None)
        self._token = rpc_id_var.set(_SID)

    def tearDown(self):
        rpc_id_var.reset(self._token)
        self._mgr.sessions.pop(_SID, None)
        for p in reversed(self._patches):
            p.stop()
        self._tmp.cleanup()

    def _req(self, config, resources=None):
        return eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.safe_dump(config).encode("utf-8"),
            resources=list(resources or []),
        )

    def _seed(self, config, *, streaming_eval=False):
        self._mgr.sessions[_SID] = {
            "owner": _CALLER,
            "config": dict(config),
            "streaming_eval": streaming_eval,
            "bidirectional_stream": True,
        }

    async def test_enforce_empty_defaults_deny_all_four_rpcs(self):
        policy = callerauth.CallerPolicy(
            enforce=True, allowed_callers=frozenset({_CALLER})
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        cfg = {
            "scorers": {
                "anti_cheat": {"type": "python_scorer", "script_path": "a.py"}
            }
        }

        self._mgr.sessions[_SID] = {"owner": _CALLER}
        with self.assertRaises(_Aborted) as err:
            await servicer.EvalConfig(self._req(cfg), _FakeContext(_CALLER))
        self.assertEqual(err.exception.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertNotIn("config", self._mgr.sessions[_SID])

        for rpc_name in ("Eval", "Interact", "AgentInteract"):
            self._seed(cfg)
            ctx = _FakeContext(_CALLER)
            if rpc_name == "Eval":
                with patch.object(eval_service, "get_orchestrator") as orch:
                    await servicer.Eval(_empty_stream(), ctx)
                    orch.assert_not_called()
            else:
                out = [x async for x in getattr(servicer, rpc_name)(
                    _empty_stream(), ctx
                )]
                self.assertEqual(out, [])
            self.assertEqual(
                ctx.code, grpc.StatusCode.PERMISSION_DENIED, rpc_name
            )

    async def test_enforce_allows_listed_caller_and_scorer_only(self):
        policy = callerauth.CallerPolicy(
            enforce=True,
            allowed_callers=frozenset({_CALLER, _OTHER}),
            allowed_host_scorers=frozenset({"python_scorer"}),
            host_scorer_allowed_callers=frozenset({_CALLER}),
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        py_cfg = {"scorers": {"python_scorer": {"script_path": "a.py"}}}
        dbt_cfg = {"scorers": {"dbt_run": {}}}

        self._mgr.sessions[_SID] = {"owner": _CALLER}
        resp = await servicer.EvalConfig(
            self._req(py_cfg), _FakeContext(_CALLER)
        )
        self.assertEqual(resp.response, "ack")

        for caller, cfg in ((_CALLER, dbt_cfg), (_OTHER, py_cfg)):
            self._mgr.sessions[_SID] = {"owner": caller}
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(self._req(cfg), _FakeContext(caller))
            self.assertEqual(
                err.exception.code, grpc.StatusCode.PERMISSION_DENIED
            )

    async def test_log_mode_warns_without_rejecting(self):
        policy = callerauth.CallerPolicy(
            enforce=False, allowed_callers=frozenset({_CALLER})
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        self._mgr.sessions[_SID] = {"owner": _CALLER}
        with self.assertLogs(level=logging.WARNING) as logs:
            resp = await servicer.EvalConfig(
                self._req({"scorers": {"dataform_compile": {}}}),
                _FakeContext(_CALLER),
            )
        self.assertEqual(resp.response, "ack")
        self.assertTrue(any("dataform_compile" in m for m in logs.output))
        self.assertFalse(
            any(rec.levelno >= logging.ERROR for rec in logs.records)
        )

    async def test_containerized_pod_scorers_allowed_python_scorer_blocked(self):
        policy = callerauth.CallerPolicy(
            enforce=True, allowed_callers=frozenset({_CALLER})
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        df_cfg = {
            "orchestrator": "agent",
            "containerization": True,
            "scorers": {"dataform_compile": {}, "dbt_run": {}},
        }
        py_cfg = {
            "orchestrator": "agent",
            "containerization": True,
            "scorers": {"python_scorer": {"script_path": "a.py"}},
        }

        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EVALBENCH_CONTAINERIZATION_ENABLED", None)
            self._mgr.sessions[_SID] = {"owner": _CALLER}
            resp = await servicer.EvalConfig(
                self._req(df_cfg), _FakeContext(_CALLER)
            )
            self.assertEqual(resp.response, "ack")

            self._mgr.sessions[_SID] = {"owner": _CALLER}
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(
                    self._req(py_cfg), _FakeContext(_CALLER)
                )
            self.assertEqual(
                err.exception.code, grpc.StatusCode.PERMISSION_DENIED
            )

        with patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"}
        ):
            self._mgr.sessions[_SID] = {"owner": _CALLER}
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(
                    self._req(df_cfg), _FakeContext(_CALLER)
                )
            self.assertEqual(
                err.exception.code, grpc.StatusCode.PERMISSION_DENIED
            )

    async def test_delegated_and_localhost_are_allowed(self):
        policy = callerauth.CallerPolicy(
            enforce=True, allowed_callers=frozenset({_CALLER})
        )
        alts = eval_service.EvalServicer(caller_policy=policy)
        local = eval_service.EvalServicer(caller_policy=None)

        self._mgr.sessions[_SID] = {"owner": _CALLER}
        resp = await alts.EvalConfig(
            self._req({"scorers": {"dataform_compile": {"delegated": True}}}),
            _FakeContext(_CALLER),
        )
        self.assertEqual(resp.response, "ack")

        self._mgr.sessions[_SID] = {"owner": None}
        resp = await local.EvalConfig(
            self._req({"scorers": {"python_scorer": {"script_path": "a.py"}}}),
            _FakeContext(None),
        )
        self.assertEqual(resp.response, "ack")

    async def test_rejected_eval_config_preserves_existing_config_and_resources(
        self,
    ):
        policy = callerauth.CallerPolicy(
            enforce=True, allowed_callers=frozenset({_CALLER})
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        existing_cfg = {"scorers": {"exact_match": {}}}
        self._seed(existing_cfg)
        uploaded = eval_config_pb2.Google3Resources(
            address="injected.txt", content=b"should-not-be-written"
        )
        with self.assertLogs(level=logging.WARNING) as logs:
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(
                    self._req(
                        {"scorers": {"python_scorer": {"script_path": "a.py"}}},
                        resources=[uploaded],
                    ),
                    _FakeContext(_CALLER),
                )
        self.assertEqual(err.exception.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertEqual(self._mgr.sessions[_SID]["config"], existing_cfg)
        self.assertFalse(
            os.path.exists(os.path.join(self._tmp.name, _SID, "injected.txt"))
        )
        self.assertFalse(
            any(rec.levelno >= logging.ERROR for rec in logs.records)
        )

    async def test_mixed_scorers_error_lists_only_disallowed_for_allowed_caller(
        self,
    ):
        policy = callerauth.CallerPolicy(
            enforce=True,
            allowed_callers=frozenset({_CALLER}),
            allowed_host_scorers=frozenset({"python_scorer"}),
            host_scorer_allowed_callers=frozenset({_CALLER}),
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        self._mgr.sessions[_SID] = {"owner": _CALLER}
        cfg = {
            "scorers": {
                "python_scorer": {"script_path": "a.py"},
                "dbt_run": {},
            }
        }
        with self.assertLogs(level=logging.WARNING) as logs:
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(self._req(cfg), _FakeContext(_CALLER))
        self.assertEqual(err.exception.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("dbt_run", str(err.exception))
        self.assertNotIn("python_scorer", str(err.exception))
        self.assertFalse(
            any(rec.levelno >= logging.ERROR for rec in logs.records)
        )

    async def test_dual_nested_python_and_dataform_stays_gated(self):
        policy = callerauth.CallerPolicy(
            enforce=True, allowed_callers=frozenset({_CALLER})
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        dual_cfg = {
            "orchestrator": "agent",
            "containerization": True,
            "scorers": {
                "dual": {
                    "python_scorer": {"script_path": "a.py"},
                    "dataform_compile": {},
                }
            },
        }
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EVALBENCH_CONTAINERIZATION_ENABLED", None)
            self._mgr.sessions[_SID] = {"owner": _CALLER}
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(
                    self._req(dual_cfg), _FakeContext(_CALLER)
                )
        self.assertEqual(err.exception.code, grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn("python_scorer", str(err.exception))

    async def test_eval_containerization_transitions_and_script_skip(self):
        policy = callerauth.CallerPolicy(
            enforce=True,
            allowed_callers=frozenset({_CALLER}),
            script_allowed_callers=frozenset({_CALLER}),
        )
        servicer = eval_service.EvalServicer(caller_policy=policy)
        df_cfg = {
            "orchestrator": "agent",
            "containerization": True,
            "set_up_script": "../escape.sh",
            "scorers": {"dataform_compile": {}},
        }

        # Invalid kill switch fails with INTERNAL on both EvalConfig and Eval.
        with patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "maybe"}
        ):
            self._mgr.sessions[_SID] = {"owner": _CALLER}
            with self.assertRaises(_Aborted) as err:
                await servicer.EvalConfig(
                    self._req({"orchestrator": "agent", "containerization": True,
                               "scorers": {"dataform_compile": {}}}),
                    _FakeContext(_CALLER),
                )
            self.assertEqual(err.exception.code, grpc.StatusCode.INTERNAL)

            self._seed(df_cfg)
            ctx = _FakeContext(_CALLER)
            with patch.object(eval_service, "_run_script_off_loop") as run_scr:
                await servicer.Eval(_empty_stream(), ctx)
                run_scr.assert_not_called()
            self.assertEqual(ctx.code, grpc.StatusCode.INTERNAL)

        # Kill switch false denies on Eval before script path validation / exec.
        with patch.dict(
            os.environ, {"EVALBENCH_CONTAINERIZATION_ENABLED": "false"}
        ):
            self._seed(df_cfg)
            ctx = _FakeContext(_CALLER)
            with (
                self.assertLogs(level=logging.WARNING) as logs,
                patch.object(eval_service, "_run_script_off_loop") as run_scr,
            ):
                await servicer.Eval(_empty_stream(), ctx)
                run_scr.assert_not_called()
            self.assertEqual(ctx.code, grpc.StatusCode.PERMISSION_DENIED)
            self.assertFalse(
                any(rec.levelno >= logging.ERROR for rec in logs.records)
            )

        # streaming_eval=True and orchestrator="oneshot" cannot containerize.
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("EVALBENCH_CONTAINERIZATION_ENABLED", None)
            self._seed(df_cfg, streaming_eval=True)
            ctx = _FakeContext(_CALLER)
            with patch.object(eval_service, "_run_script_off_loop") as run_scr:
                await servicer.Eval(_empty_stream(), ctx)
                run_scr.assert_not_called()
            self.assertEqual(ctx.code, grpc.StatusCode.PERMISSION_DENIED)

            oneshot_cfg = {
                "orchestrator": "oneshot",
                "containerization": True,
                "scorers": {"dataform_compile": {}},
            }
            self._seed(oneshot_cfg)
            ctx = _FakeContext(_CALLER)
            await servicer.Eval(_empty_stream(), ctx)
            self.assertEqual(ctx.code, grpc.StatusCode.PERMISSION_DENIED)


if __name__ == "__main__":
    unittest.main()
