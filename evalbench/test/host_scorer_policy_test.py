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
        self._base_patch = patch.object(
            eval_service, "SESSION_RESOURCES_PATH", self._tmp.name
        )
        self._base_patch.start()
        self._mgr = eval_service.SESSIONMANAGER
        self._mgr.sessions.pop(_SID, None)
        self._token = rpc_id_var.set(_SID)

    def tearDown(self):
        rpc_id_var.reset(self._token)
        self._mgr.sessions.pop(_SID, None)
        self._base_patch.stop()
        self._tmp.cleanup()

    def _req(self, config):
        return eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.safe_dump(config).encode("utf-8"),
        )

    def _seed(self, config):
        self._mgr.sessions[_SID] = {
            "owner": _CALLER,
            "config": dict(config),
            "streaming_eval": False,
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


if __name__ == "__main__":
    unittest.main()
