"""Tests for session lifecycle, validation, active locking, and tombstones."""

import asyncio
import logging
import os
import secrets
import shutil
import tempfile
import threading
import time
import unittest
import uuid
from unittest.mock import patch

import grpc
import yaml

import eval_service
from client import eval_client
from evalproto import (
    eval_agent_pb2,
    eval_config_pb2,
    eval_connect_pb2,
    eval_request_pb2,
    eval_service_pb2_grpc,
)
from generators.models.agent_grpc_proxy import AGENT_GRPC_PROXY_QUEUES
from generators.models.grpc_proxy import PROXY_QUEUES
from util import callerauth, config as config_util, get_SessionManager, sessionmgr
from util.callerauth import CallerPolicy
from util.sessionmgr import SessionManager, validate_session_id

_CALLER = "caller-a@example.iam.gserviceaccount.com"
_OTHER = "caller-b@example.iam.gserviceaccount.com"


def _has_error_log(logs) -> bool:
    return any(record.levelno >= logging.ERROR for record in logs.records)


async def _empty_eval_stream():
    if False:
        yield eval_request_pb2.EvalInputRequest()


async def _empty_agent_stream():
    if False:
        yield eval_agent_pb2.AgentStreamMessage()


class _BlockingOrchestrator:
    """Blocks evaluate() until released so tests can send concurrent RPCs."""

    def __init__(self):
        self.started = threading.Event()
        self.release = threading.Event()

    def evaluate(self, dataset):
        self.started.set()
        if not self.release.wait(timeout=10.0):
            raise TimeoutError("Test did not release _BlockingOrchestrator")

    def process(self):
        return ("job-1", 0.1, None, None, None)


class _BlockingInteractOrchestrator(_BlockingOrchestrator):
    """Matches the 4-tuple process() contract expected by Interact()."""

    def process(self):
        return ("job-1", 0.1, None, None)


class TestSessionIdValidation(unittest.TestCase):

    def test_accepts_length_16_to_128(self):
        for sid in (
            "a" * 16,
            "a" * 128,
            secrets.token_hex(16),
            "Ab0_.-" * 3,
        ):
            with self.subTest(sid=sid):
                self.assertEqual(validate_session_id(sid), sid)

    def test_rejects_short_default_and_unsafe_ids(self):
        for sid in (
            None,
            "",
            "default",
            "a" * 15,
            "short-rpc-id14",
            "a" * 129,
            ".",
            "..",
            "../etc/passwd0000",
            "valid_chars_but space",
        ):
            with self.subTest(sid=sid):
                with self.assertRaises(ValueError):
                    validate_session_id(sid)


class TestDiskTombstones(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = patch.object(sessionmgr, "SESSION_RESOURCES_PATH", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _new_manager(self):
        mgr = object.__new__(SessionManager)
        mgr.sessions = {}
        mgr.ttl = 1
        mgr.lock = sessionmgr.RWLock()
        return mgr

    def test_load_sessions_marks_tombstones_and_preserves_top_level_files(self):
        valid_sid = secrets.token_hex(16)
        os.makedirs(os.path.join(self.tmp, valid_sid))
        os.makedirs(os.path.join(self.tmp, "lost+found"))

        adc_path = os.path.join(self.tmp, "impersonated_adc.json")
        with open(adc_path, "w", encoding="utf-8") as f:
            f.write('{"type": "external_account"}')
        short_file = os.path.join(self.tmp, "adc.json")
        with open(short_file, "w", encoding="utf-8") as f:
            f.write("{}")

        mgr = self._new_manager()
        with self.assertLogs(level="WARNING") as logs:
            mgr.load_sessions_from_disk()

        self.assertEqual(set(mgr.sessions), {valid_sid})
        self.assertTrue(mgr.sessions[valid_sid].get("tombstone"))
        self.assertNotIn("owner", mgr.sessions[valid_sid])
        self.assertTrue(os.path.isfile(adc_path))
        self.assertTrue(os.path.isfile(short_file))
        joined = "\n".join(logs.output)
        self.assertNotIn("impersonated_adc.json", joined)
        self.assertNotIn("adc.json", joined)

    def test_reap_expired_prunes_tombstone_and_keeps_top_level_adc(self):
        expired_sid = secrets.token_hex(16)
        expired_dir = os.path.join(self.tmp, expired_sid)
        os.makedirs(expired_dir)
        old_time = time.time() - 3600
        os.utime(expired_dir, (old_time, old_time))

        adc_path = os.path.join(self.tmp, "impersonated_adc.json")
        with open(adc_path, "w", encoding="utf-8") as f:
            f.write('{"type": "external_account"}')

        mgr = self._new_manager()
        mgr.load_sessions_from_disk()
        self.assertEqual(mgr.reap_expired(), [expired_sid])
        self.assertFalse(os.path.exists(expired_dir))
        self.assertTrue(os.path.isfile(adc_path))


class TestActiveSessionReaping(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        patcher = patch.object(sessionmgr, "SESSION_RESOURCES_PATH", self.tmp)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _new_manager(self):
        mgr = object.__new__(SessionManager)
        mgr.sessions = {}
        mgr.ttl = 10
        mgr.lock = sessionmgr.RWLock()
        return mgr

    def _make_expired_session(self, mgr):
        sid = secrets.token_hex(16)
        session_dir = os.path.join(self.tmp, sid)
        os.makedirs(session_dir)
        mgr.create_session(sid)
        mgr.sessions[sid]["create_ts"] = time.time() - 3600
        return sid, session_dir

    def test_reap_expired_skips_active_and_configuring_sessions(self):
        mgr = self._new_manager()
        exec_sid, exec_dir = self._make_expired_session(mgr)
        cfg_sid, cfg_dir = self._make_expired_session(mgr)

        self.assertIsNotNone(mgr.acquire_execution_lock(exec_sid))
        self.assertIsNotNone(mgr.acquire_config_lock(cfg_sid))

        self.assertEqual(mgr.reap_expired(), [])
        self.assertTrue(os.path.isdir(exec_dir))
        self.assertTrue(os.path.isdir(cfg_dir))
        self.assertFalse(mgr.get_session(exec_sid).get("tombstone"))
        self.assertFalse(mgr.get_session(cfg_sid).get("tombstone"))

        # Releasing locks resets the idle TTL so the next pass keeps them.
        mgr.release_execution_lock(exec_sid)
        mgr.release_config_lock(cfg_sid)
        self.assertEqual(mgr.reap_expired(), [])
        self.assertTrue(os.path.isdir(exec_dir))
        self.assertTrue(os.path.isdir(cfg_dir))

        # Once the idle window passes after release, the reaper prunes them.
        old_ts = time.time() - 3600
        mgr.sessions[exec_sid]["last_active_ts"] = old_ts
        mgr.sessions[cfg_sid]["last_active_ts"] = old_ts
        self.assertEqual(set(mgr.reap_expired()), {exec_sid, cfg_sid})
        self.assertFalse(os.path.exists(exec_dir))
        self.assertFalse(os.path.exists(cfg_dir))
        self.assertEqual(mgr.sessions, {})

    def test_deferred_unlock_does_not_release_a_reused_session_id(self):
        mgr = self._new_manager()
        sid, _ = self._make_expired_session(mgr)
        original = mgr.acquire_execution_lock(sid)
        original["lock_ts"] = time.time() - mgr.max_active_ttl - 1
        self.assertEqual(mgr.reap_expired(), [sid])
        mgr.create_session(sid)
        replacement = mgr.acquire_execution_lock(sid)
        mgr.release_execution_lock(sid, expected=original)
        self.assertTrue(replacement["active"])
        mgr.release_execution_lock(sid, expected=replacement)
        self.assertFalse(replacement["active"])

    def test_reap_expired_blocks_lock_acquisition_during_prune(self):
        mgr = self._new_manager()
        sid, session_dir = self._make_expired_session(mgr)
        real_prune = mgr.prune_resource_files
        observed = {}

        def checked_prune(target_sid):
            observed["exec"] = mgr.acquire_execution_lock(target_sid)
            observed["cfg"] = mgr.acquire_config_lock(target_sid)
            observed["nested_reap"] = mgr.reap_expired()
            return real_prune(target_sid)

        mgr.prune_resource_files = checked_prune
        self.assertEqual(mgr.reap_expired(), [sid])
        self.assertEqual(
            observed, {"exec": None, "cfg": None, "nested_reap": []}
        )
        self.assertFalse(os.path.exists(session_dir))
        self.assertEqual(mgr.sessions, {})

    def test_reap_expired_keeps_tombstone_and_retries_after_prune_error(self):
        mgr = self._new_manager()
        sid, session_dir = self._make_expired_session(mgr)
        real_prune = mgr.prune_resource_files
        should_fail = [True]

        def flaky_prune(target_sid):
            if should_fail[0]:
                raise OSError("busy")
            return real_prune(target_sid)

        mgr.prune_resource_files = flaky_prune
        with self.assertLogs(level="WARNING"):
            self.assertEqual(mgr.reap_expired(), [])

        session = mgr.get_session(sid)
        self.assertIsNotNone(session)
        self.assertTrue(session.get("tombstone"))
        self.assertNotIn("reaping", session)
        self.assertIsNone(mgr.acquire_execution_lock(sid))
        self.assertIsNone(mgr.acquire_config_lock(sid))

        should_fail[0] = False
        self.assertEqual(mgr.reap_expired(), [sid])
        self.assertFalse(os.path.exists(session_dir))
        self.assertEqual(mgr.sessions, {})

    def test_reap_expired_force_reaps_stuck_locked_session_after_cap(self):
        mgr = self._new_manager()
        self.assertEqual(mgr.max_active_ttl, 28800)

        exec_sid, exec_dir = self._make_expired_session(mgr)
        cfg_sid, cfg_dir = self._make_expired_session(mgr)
        self.assertIsNotNone(mgr.acquire_execution_lock(exec_sid))
        self.assertIsNotNone(mgr.acquire_config_lock(cfg_sid))

        # Still under the 8-hour active cap even if created much earlier.
        now = time.time()
        for sid in (exec_sid, cfg_sid):
            mgr.sessions[sid]["create_ts"] = now - 40000
            mgr.sessions[sid]["lock_ts"] = now - (mgr.max_active_ttl - 60)
        self.assertEqual(mgr.reap_expired(), [])

        # Past the 8-hour active cap, both are force-reaped with a warning.
        for sid in (exec_sid, cfg_sid):
            mgr.sessions[sid]["lock_ts"] = now - (mgr.max_active_ttl + 1)
        with self.assertLogs(level="WARNING") as logs:
            pruned = mgr.reap_expired()

        self.assertEqual(set(pruned), {exec_sid, cfg_sid})
        self.assertFalse(os.path.exists(exec_dir))
        self.assertFalse(os.path.exists(cfg_dir))
        self.assertEqual(mgr.sessions, {})
        self.assertIn("Force-reaping locked session", "\n".join(logs.output))
        self.assertFalse(_has_error_log(logs), logs.output)

        # Late release calls after forced cleanup stay safe no-ops.
        mgr.release_execution_lock(exec_sid)
        mgr.release_config_lock(cfg_sid)
        self.assertEqual(mgr.sessions, {})

    def test_reap_expired_retries_force_reaped_session_after_unlock(self):
        mgr = self._new_manager()
        # Use an idle TTL larger than max_active_ttl to verify retry ignores TTL.
        mgr.ttl = mgr.max_active_ttl + 3600
        exec_sid, exec_dir = self._make_expired_session(mgr)
        cfg_sid, cfg_dir = self._make_expired_session(mgr)
        self.assertIsNotNone(mgr.acquire_execution_lock(exec_sid))
        self.assertIsNotNone(mgr.acquire_config_lock(cfg_sid))

        expired_lock_ts = time.time() - (mgr.max_active_ttl + 1)
        mgr.sessions[exec_sid]["lock_ts"] = expired_lock_ts
        mgr.sessions[cfg_sid]["lock_ts"] = expired_lock_ts

        real_prune = mgr.prune_resource_files
        should_fail = [True]

        def flaky_prune(target_sid):
            if should_fail[0]:
                raise OSError("busy")
            return real_prune(target_sid)

        mgr.prune_resource_files = flaky_prune
        with self.assertLogs(level="WARNING") as first_logs:
            self.assertEqual(mgr.reap_expired(), [])
        self.assertIn(
            "Force-reaping locked session", "\n".join(first_logs.output)
        )
        self.assertFalse(_has_error_log(first_logs), first_logs.output)

        # Unlocking a force-reaped tombstone must not reset last_active_ts.
        mgr.release_execution_lock(exec_sid)
        mgr.release_config_lock(cfg_sid)
        for sid in (exec_sid, cfg_sid):
            session = mgr.get_session(sid)
            self.assertTrue(session.get("tombstone"))
            self.assertTrue(session.get("expired"))
            self.assertNotIn("reaping", session)
            self.assertNotIn("last_active_ts", session)
            self.assertNotIn("lock_ts", session)

        # Next pass retries immediately without repeating the force-reap warn.
        should_fail[0] = False
        with self.assertLogs(level="INFO") as retry_logs:
            pruned = mgr.reap_expired()
        self.assertEqual(set(pruned), {exec_sid, cfg_sid})
        self.assertFalse(os.path.exists(exec_dir))
        self.assertFalse(os.path.exists(cfg_dir))
        self.assertEqual(mgr.sessions, {})
        self.assertNotIn(
            "Force-reaping locked session", "\n".join(retry_logs.output)
        )


class TestOssClientEntropy(unittest.TestCase):

    def test_eval_client_uses_secrets_token_hex(self):
        fake_id = "0123456789abcdef0123456789abcdef"
        with (
            patch.dict(os.environ, {"EVALBENCH_INSECURE": "true"}),
            patch.object(eval_client.grpc.aio, "insecure_channel"),
            patch.object(
                eval_client.secrets, "token_hex", return_value=fake_id
            ) as mock_token_hex,
        ):
            client = eval_client.EvalbenchClient("local")
        mock_token_hex.assert_called_once_with(16)
        rpc_id = dict(client.metadata)["client-rpc-id"]
        self.assertEqual(rpc_id, fake_id)
        self.assertEqual(validate_session_id(rpc_id), fake_id)


class _LifecycleServerTestCase(unittest.IsolatedAsyncioTestCase):

    policy = None

    async def asyncSetUp(self):
        self.tmp_sessions = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp_sessions, ignore_errors=True)
        for mod in (eval_service, sessionmgr, config_util):
            patcher = patch.object(
                mod, "SESSION_RESOURCES_PATH", self.tmp_sessions
            )
            patcher.start()
            self.addCleanup(patcher.stop)

        self.server = grpc.aio.server(interceptors=[
            eval_service.SessionManagerInterceptor(
                "SessionManagerInterceptor", caller_policy=self.policy
            )
        ])
        eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
            eval_service.EvalServicer(caller_policy=self.policy), self.server
        )
        port = self.server.add_insecure_port("127.0.0.1:0")
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)
        self.session_id = self._new_session_id()

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)

    def _new_session_id(self) -> str:
        sid = uuid.uuid4().hex
        self.addCleanup(get_SessionManager().delete_session, sid)
        return sid

    def _call_as(self, caller):
        patcher = patch.object(
            callerauth, "alts_identity", return_value=caller
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _metadata(self, sid=None):
        return [("client-rpc-id", sid or self.session_id)]

    async def _eval_config(self, cfg, resources=(), sid=None):
        req = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.safe_dump(cfg).encode("utf-8"),
            resources=[
                eval_config_pb2.Google3Resources(address=addr, content=data)
                for addr, data in resources
            ],
        )
        call = self.stub.EvalConfig(req, metadata=self._metadata(sid))
        await call.code()
        return call

    def _add_disk_tombstone(self, sid=None):
        sid = sid or self.session_id
        os.makedirs(os.path.join(self.tmp_sessions, sid), exist_ok=True)
        get_SessionManager().sessions[sid] = {
            "create_ts": time.time(),
            "session_id": sid,
            "tombstone": True,
        }
        return sid


class TestAltsLogModeEnforcement(_LifecycleServerTestCase):

    policy = CallerPolicy(enforce=False, allowed_callers=frozenset())

    async def test_owner_mismatch_rejected_on_all_rpcs_in_log_mode(self):
        self._call_as(_CALLER)
        cfg_call = await self._eval_config({"experiment_name": "owned"})
        self.assertEqual(await cfg_call.code(), grpc.StatusCode.OK)

        self._call_as(_OTHER)
        metadata = self._metadata()
        with self.assertLogs("absl", level="WARNING") as logs:
            calls = {
                "Ping": self.stub.Ping(
                    eval_request_pb2.PingRequest(), metadata=metadata
                ),
                "Connect": self.stub.Connect(
                    eval_connect_pb2.EvalConnectRequest(), metadata=metadata
                ),
                "EvalConfig": self.stub.EvalConfig(
                    eval_config_pb2.EvalConfigRequest(yaml_config=b"{}\n"),
                    metadata=metadata,
                ),
                "ListEvalInputs": self.stub.ListEvalInputs(
                    eval_request_pb2.EvalInputRequest(), metadata=metadata
                ),
                "Eval": self.stub.Eval(_empty_eval_stream(), metadata=metadata),
                "Interact": self.stub.Interact(
                    _empty_eval_stream(), metadata=metadata
                ),
                "AgentInteract": self.stub.AgentInteract(
                    _empty_agent_stream(), metadata=metadata
                ),
            }
            codes = {name: await call.code() for name, call in calls.items()}

        self.assertEqual(
            set(codes.values()), {grpc.StatusCode.PERMISSION_DENIED}, codes
        )
        self.assertFalse(_has_error_log(logs), logs.output)

    async def test_missing_alts_identity_returns_unauthenticated_in_log_mode(
        self,
    ):
        with self.assertLogs("absl", level="WARNING") as logs:
            call = self.stub.Ping(
                eval_request_pb2.PingRequest(), metadata=self._metadata()
            )
            code = await call.code()
        self.assertEqual(code, grpc.StatusCode.UNAUTHENTICATED)
        self.assertIsNone(get_SessionManager().get_session(self.session_id))
        self.assertFalse(_has_error_log(logs), logs.output)

    async def test_disk_tombstone_rejected_in_log_mode(self):
        sid = self._add_disk_tombstone()
        self._call_as(_CALLER)
        call = await self._eval_config(
            {"experiment_name": "takeover"},
            resources=[("file.txt", b"new")],
            sid=sid,
        )
        self.assertEqual(await call.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(await call.details(), "Session not configured")
        self.assertFalse(
            os.path.exists(os.path.join(self.tmp_sessions, sid, "file.txt"))
        )


class TestSessionLifecycleLocalhost(_LifecycleServerTestCase):

    policy = None

    async def test_non_setup_rpcs_do_not_create_sessions(self):
        cases = [
            ("ListEvalInputs", lambda md: self.stub.ListEvalInputs(
                eval_request_pb2.EvalInputRequest(), metadata=md)),
            ("Eval", lambda md: self.stub.Eval(
                _empty_eval_stream(), metadata=md)),
            ("Interact", lambda md: self.stub.Interact(
                _empty_eval_stream(), metadata=md)),
            ("AgentInteract", lambda md: self.stub.AgentInteract(
                _empty_agent_stream(), metadata=md)),
        ]
        for name, invoke in cases:
            with self.subTest(rpc=name):
                sid = self._new_session_id()
                call = invoke(self._metadata(sid))
                self.assertEqual(
                    await call.code(), grpc.StatusCode.FAILED_PRECONDITION
                )
                self.assertEqual(await call.details(), "Session not configured")
                self.assertIsNone(get_SessionManager().get_session(sid))

    async def test_list_eval_inputs_on_unconfigured_session_returns_precondition(
        self,
    ):
        ping = self.stub.Ping(
            eval_request_pb2.PingRequest(), metadata=self._metadata()
        )
        self.assertEqual(await ping.code(), grpc.StatusCode.OK)

        list_call = self.stub.ListEvalInputs(
            eval_request_pb2.EvalInputRequest(), metadata=self._metadata()
        )
        self.assertEqual(
            await list_call.code(), grpc.StatusCode.FAILED_PRECONDITION
        )
        self.assertEqual(await list_call.details(), "Session not configured")

    async def test_grpc_rejects_short_and_default_client_rpc_id(self):
        for bad_sid in ("default", "a" * 15, "short-rpc-id14"):
            with self.subTest(bad_sid=bad_sid):
                call = self.stub.Ping(
                    eval_request_pb2.PingRequest(),
                    metadata=[("client-rpc-id", bad_sid)],
                )
                self.assertEqual(
                    await call.code(), grpc.StatusCode.INVALID_ARGUMENT
                )

        ok_sid = "a" * 16
        self.addCleanup(get_SessionManager().delete_session, ok_sid)
        call = self.stub.Ping(
            eval_request_pb2.PingRequest(),
            metadata=[("client-rpc-id", ok_sid)],
        )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)

    async def test_disk_tombstone_rejected_under_localhost(self):
        sid = self._add_disk_tombstone()
        ping = self.stub.Ping(
            eval_request_pb2.PingRequest(), metadata=self._metadata(sid)
        )
        self.assertEqual(await ping.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(await ping.details(), "Session not configured")

        cfg = await self._eval_config(
            {"experiment_name": "overwrite"},
            resources=[("x.txt", b"data")],
            sid=sid,
        )
        self.assertEqual(await cfg.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(await cfg.details(), "Session not configured")
        self.assertFalse(
            os.path.exists(os.path.join(self.tmp_sessions, sid, "x.txt"))
        )

    async def test_direct_eval_config_and_pre_eval_retry_succeed(self):
        first = await self._eval_config({"experiment_name": "attempt-1"})
        self.assertEqual(await first.code(), grpc.StatusCode.OK)
        second = await self._eval_config({"experiment_name": "attempt-2"})
        self.assertEqual(await second.code(), grpc.StatusCode.OK)
        session = get_SessionManager().get_session(self.session_id)
        self.assertEqual(session["config"]["experiment_name"], "attempt-2")

    async def test_active_eval_blocks_concurrent_eval_and_config_overwrite(
        self,
    ):
        cfg = await self._eval_config({"experiment_name": "v1"})
        self.assertEqual(await cfg.code(), grpc.StatusCode.OK)

        orch = _BlockingOrchestrator()
        with (
            patch.object(eval_service, "get_orchestrator", return_value=orch),
            patch.object(eval_service, "_process_results", return_value={}),
        ):
            first_eval = self.stub.Eval(
                _empty_eval_stream(), metadata=self._metadata()
            )
            await asyncio.to_thread(orch.started.wait, 5.0)
            self.assertTrue(orch.started.is_set())

            try:
                concurrent_eval = self.stub.Eval(
                    _empty_eval_stream(),
                    metadata=self._metadata(),
                    timeout=3.0,
                )
                self.assertEqual(
                    await concurrent_eval.code(),
                    grpc.StatusCode.FAILED_PRECONDITION,
                )
                self.assertNotIn(
                    "Session not configured", await concurrent_eval.details()
                )

                concurrent_cfg = await self._eval_config(
                    {"experiment_name": "v2"},
                    resources=[("injected.txt", b"bad")],
                )
                self.assertEqual(
                    await concurrent_cfg.code(),
                    grpc.StatusCode.FAILED_PRECONDITION,
                )
                self.assertFalse(
                    os.path.exists(
                        os.path.join(
                            self.tmp_sessions, self.session_id, "injected.txt"
                        )
                    )
                )

                concurrent_connect = self.stub.Connect(
                    eval_connect_pb2.EvalConnectRequest(streaming_eval=True),
                    metadata=self._metadata(),
                )
                self.assertEqual(
                    await concurrent_connect.code(),
                    grpc.StatusCode.FAILED_PRECONDITION,
                )
            finally:
                orch.release.set()

            self.assertEqual(await first_eval.code(), grpc.StatusCode.OK)

        # Lock is released once Eval finishes.
        after_cfg = await self._eval_config({"experiment_name": "v3"})
        self.assertEqual(await after_cfg.code(), grpc.StatusCode.OK)

    async def test_reap_expired_skips_active_eval_rpc(self):
        cfg = await self._eval_config(
            {"experiment_name": "long-run"},
            resources=[("model.yaml", b"generator: noop\n")],
        )
        self.assertEqual(await cfg.code(), grpc.StatusCode.OK)
        resource_path = os.path.join(
            self.tmp_sessions, self.session_id, "model.yaml"
        )
        self.assertTrue(os.path.isfile(resource_path))

        mgr = get_SessionManager()
        orch = _BlockingOrchestrator()
        with (
            patch.object(eval_service, "get_orchestrator", return_value=orch),
            patch.object(eval_service, "_process_results", return_value={}),
        ):
            eval_call = self.stub.Eval(
                _empty_eval_stream(), metadata=self._metadata()
            )
            await asyncio.to_thread(orch.started.wait, 5.0)
            self.assertTrue(orch.started.is_set())

            try:
                mgr.sessions[self.session_id]["create_ts"] = 0.0
                mgr.sessions[self.session_id].pop("last_active_ts", None)
                self.assertNotIn(self.session_id, mgr.reap_expired())
                self.assertTrue(os.path.isfile(resource_path))
            finally:
                orch.release.set()

            self.assertEqual(await eval_call.code(), grpc.StatusCode.OK)

        # Idle TTL resets when Eval releases its lock.
        self.assertNotIn(self.session_id, mgr.reap_expired())
        self.assertTrue(os.path.isfile(resource_path))

    async def test_active_interact_blocks_concurrent_stream_and_config(self):
        conn = self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
            metadata=self._metadata(),
        )
        self.assertEqual(await conn.code(), grpc.StatusCode.OK)

        model_yaml = b"generator: grpc_proxy\n"
        cfg = await self._eval_config(
            {"model_config": "model.yaml"},
            resources=[("model.yaml", model_yaml)],
        )
        self.assertEqual(await cfg.code(), grpc.StatusCode.OK)

        orch = _BlockingInteractOrchestrator()
        with (
            patch.object(
                eval_service, "_load_client_dataset", return_value={}
            ),
            patch.object(eval_service, "get_orchestrator", return_value=orch),
            patch.object(eval_service, "_process_results", return_value={}),
        ):
            stream1 = self.stub.Interact(
                _empty_eval_stream(), metadata=self._metadata()
            )
            drain = asyncio.create_task(
                self._drain_stream(stream1)
            )
            await asyncio.to_thread(orch.started.wait, 5.0)
            self.assertTrue(orch.started.is_set())

            try:
                stream2 = self.stub.Interact(
                    _empty_eval_stream(),
                    metadata=self._metadata(),
                    timeout=3.0,
                )
                self.assertEqual(
                    await stream2.code(), grpc.StatusCode.FAILED_PRECONDITION
                )
                cfg2 = await self._eval_config({"experiment_name": "overwrite"})
                self.assertEqual(
                    await cfg2.code(), grpc.StatusCode.FAILED_PRECONDITION
                )
            finally:
                orch.release.set()

            await drain
            self.assertEqual(await stream1.code(), grpc.StatusCode.OK)

        self.assertNotIn(self.session_id, PROXY_QUEUES)

    async def test_active_agent_interact_blocks_concurrent_stream_and_cleans_up(
        self,
    ):
        conn = self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
            metadata=self._metadata(),
        )
        self.assertEqual(await conn.code(), grpc.StatusCode.OK)

        cfg = await self._eval_config(
            {"model_config": "model.yaml"},
            resources=[("model.yaml", b"generator: agent_grpc_proxy\n")],
        )
        self.assertEqual(await cfg.code(), grpc.StatusCode.OK)

        orch = _BlockingOrchestrator()
        with (
            patch.object(
                eval_service, "_load_client_dataset", return_value={}
            ),
            patch.object(eval_service, "get_orchestrator", return_value=orch),
            patch.object(eval_service, "_process_results", return_value={}),
        ):
            stream1 = self.stub.AgentInteract(
                _empty_agent_stream(), metadata=self._metadata()
            )
            drain = asyncio.create_task(self._drain_stream(stream1))
            await asyncio.to_thread(orch.started.wait, 5.0)
            self.assertTrue(orch.started.is_set())

            try:
                stream2 = self.stub.AgentInteract(
                    _empty_agent_stream(),
                    metadata=self._metadata(),
                    timeout=3.0,
                )
                self.assertEqual(
                    await stream2.code(), grpc.StatusCode.FAILED_PRECONDITION
                )
                cfg2 = await self._eval_config({"experiment_name": "overwrite"})
                self.assertEqual(
                    await cfg2.code(), grpc.StatusCode.FAILED_PRECONDITION
                )
            finally:
                orch.release.set()

            await drain
            self.assertEqual(await stream1.code(), grpc.StatusCode.OK)

        self.assertNotIn(self.session_id, AGENT_GRPC_PROXY_QUEUES)

    async def test_agent_interact_setup_error_does_not_leak_queue_or_lock(self):
        conn = self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
            metadata=self._metadata(),
        )
        self.assertEqual(await conn.code(), grpc.StatusCode.OK)
        cfg = await self._eval_config(
            {"model_config": "model.yaml"},
            resources=[("model.yaml", b"generator: agent_grpc_proxy\n")],
        )
        self.assertEqual(await cfg.code(), grpc.StatusCode.OK)

        with (
            patch.object(
                eval_service, "_load_client_dataset", return_value={}
            ),
            patch.object(
                eval_service,
                "get_orchestrator",
                side_effect=RuntimeError("boom"),
            ),
        ):
            stream = self.stub.AgentInteract(
                _empty_agent_stream(), metadata=self._metadata()
            )
            self.assertEqual(await stream.code(), grpc.StatusCode.UNKNOWN)

        self.assertNotIn(self.session_id, AGENT_GRPC_PROXY_QUEUES)
        # Execution lock was released despite the exception.
        retry_cfg = await self._eval_config({"experiment_name": "retry-ok"})
        self.assertEqual(await retry_cfg.code(), grpc.StatusCode.OK)

    @staticmethod
    async def _drain_stream(stream):
        async for _ in stream:
            pass


if __name__ == "__main__":
    unittest.main()
