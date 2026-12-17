"""Tests for the caller check and the session owner check of the eval server."""

import logging
import os
import shutil
import tempfile
import time
import unittest
import uuid
from unittest.mock import call as mock_call, patch

import grpc
import yaml

import eval_service
from evalproto import eval_config_pb2, eval_request_pb2, eval_service_pb2_grpc
from util import callerauth, config as config_util, get_SessionManager, sessionmgr
from util.callerauth import CallerPolicy

_CALLER = "caller-a@example.iam.gserviceaccount.com"
_OTHER = "caller-b@example.iam.gserviceaccount.com"
_STRANGER = "stranger@example.iam.gserviceaccount.com"
_PERMITTED = frozenset({_CALLER, _OTHER})


class _Abort(Exception):
    """Stands in for the exception that context.abort raises."""


class _FakeOrchestrator:
    """Minimal orchestrator stand-in so Eval completes and runs teardown."""

    def evaluate(self, dataset):
        pass

    def process(self):
        return ("job-1", 0.1, None, None, None)


def _has_error_log(logs) -> bool:
    return any(record.levelno >= logging.ERROR for record in logs.records)


class TestGuardedHandler(unittest.IsolatedAsyncioTestCase):

    def setUp(self):
        self.events = []

    async def _guard(self, context):
        self.events.append("guard")

    async def _unary(self, request, context):
        self.events.append("method")
        return "response"

    async def _stream(self, request, context):
        self.events.append("method")
        try:
            yield "response 1"
            yield "response 2"
        finally:
            self.events.append("closed")

    def _handlers(self):
        return {
            "unary_unary": grpc.unary_unary_rpc_method_handler(self._unary),
            "stream_unary": grpc.stream_unary_rpc_method_handler(self._unary),
            "unary_stream": grpc.unary_stream_rpc_method_handler(self._stream),
            "stream_stream": grpc.stream_stream_rpc_method_handler(
                self._stream),
        }

    async def _call(self, handler, kind):
        method = getattr(handler, kind)
        if handler.response_streaming:
            return [response async for response in method("request", None)]
        return await method("request", None)

    async def test_runs_the_guard_before_each_kind_of_method(self):
        for kind, handler in self._handlers().items():
            with self.subTest(kind=kind):
                self.events.clear()
                guarded = eval_service._guarded_handler(handler, self._guard)
                self.assertEqual(
                    (guarded.request_streaming, guarded.response_streaming),
                    (handler.request_streaming, handler.response_streaming))
                result = await self._call(guarded, kind)
                if handler.response_streaming:
                    self.assertEqual(result, ["response 1", "response 2"])
                    self.assertEqual(
                        self.events, ["guard", "method", "closed"])
                else:
                    self.assertEqual(result, "response")
                    self.assertEqual(self.events, ["guard", "method"])

    async def test_a_guard_that_aborts_stops_each_kind_of_method(self):
        async def abort(context):
            raise _Abort()

        for kind, handler in self._handlers().items():
            with self.subTest(kind=kind):
                guarded = eval_service._guarded_handler(handler, abort)
                with self.assertRaises(_Abort):
                    await self._call(guarded, kind)
                self.assertEqual(self.events, [])

    async def test_closes_the_method_when_the_stream_is_closed(self):
        handler = self._handlers()["unary_stream"]
        guarded = eval_service._guarded_handler(handler, self._guard)
        responses = guarded.unary_stream("request", None)
        self.assertEqual(await anext(responses), "response 1")
        await responses.aclose()
        self.assertEqual(self.events, ["guard", "method", "closed"])

    def test_keeps_the_serializers_and_a_missing_handler(self):
        def deserializer(data):
            return data

        def serializer(message):
            return message

        handler = grpc.unary_unary_rpc_method_handler(
            self._unary, request_deserializer=deserializer,
            response_serializer=serializer)
        guarded = eval_service._guarded_handler(handler, self._guard)
        self.assertIs(guarded.request_deserializer, deserializer)
        self.assertIs(guarded.response_serializer, serializer)
        self.assertIsNone(eval_service._guarded_handler(None, self._guard))


class TestSessionOwner(unittest.TestCase):

    def test_a_session_keeps_its_first_owner(self):
        manager = get_SessionManager()
        session_id = uuid.uuid4().hex
        self.addCleanup(manager.delete_session, session_id)
        session = manager.create_session(session_id, owner=_CALLER)
        self.assertEqual(session["owner"], _CALLER)
        self.assertIs(manager.create_session(session_id, owner=_OTHER), session)
        self.assertEqual(session["owner"], _CALLER)


class _ServerTestCase(unittest.IsolatedAsyncioTestCase):
    """Starts an eval server with `policy`. The server does not use ALTS."""

    policy = None

    async def asyncSetUp(self):
        self.server = grpc.aio.server(interceptors=[
            eval_service.SessionManagerInterceptor(
                "SessionManagerInterceptor", caller_policy=self.policy)])
        eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
            eval_service.EvalServicer(caller_policy=self.policy), self.server)
        port = self.server.add_insecure_port("127.0.0.1:0")
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)
        self.session_id = self._new_session_id()

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)

    def _new_session_id(self) -> str:
        session_id = uuid.uuid4().hex
        self.addCleanup(get_SessionManager().delete_session, session_id)
        return session_id

    def _call_as(self, caller):
        """Makes the server see `caller` as the ALTS identity of each RPC."""
        patcher = patch.object(
            callerauth, "alts_identity", return_value=caller)
        patcher.start()
        self.addCleanup(patcher.stop)

    def _session(self, session_id=None):
        return get_SessionManager().get_session(session_id or self.session_id)

    def _restore_session_from_disk(self) -> None:
        # The session that load_sessions_from_disk makes after a restart.
        get_SessionManager().sessions[self.session_id] = {
            "create_ts": time.time(),
            "session_id": self.session_id,
            "tombstone": True,
        }

    async def _ping(self, session_id=None) -> grpc.aio.Call:
        call = self.stub.Ping(
            eval_request_pb2.PingRequest(),
            metadata=[("client-rpc-id", session_id or self.session_id)])
        await call.code()
        return call

    async def _codes_of_each_rpc_kind(self) -> dict:
        metadata = [("client-rpc-id", self.session_id)]
        calls = {
            "unary_unary": self.stub.Ping(
                eval_request_pb2.PingRequest(), metadata=metadata),
            "unary_stream": self.stub.ListEvalInputs(
                eval_request_pb2.EvalInputRequest(), metadata=metadata),
            "stream_unary": self.stub.Eval(metadata=metadata),
            "stream_stream": self.stub.AgentInteract(metadata=metadata),
        }
        return {kind: await call.code() for kind, call in calls.items()}


class TestEnforce(_ServerTestCase):

    policy = CallerPolicy(enforce=True, allowed_callers=_PERMITTED)

    async def test_permitted_caller_gets_a_session_that_it_owns(self):
        self._call_as(_CALLER)
        call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        self.assertEqual(self._session()["owner"], _CALLER)

    async def test_rejects_each_rpc_kind_of_a_caller_that_is_not_permitted(self):
        self._call_as(_STRANGER)
        with self.assertLogs("absl", level="WARNING") as logs:
            codes = await self._codes_of_each_rpc_kind()
        self.assertEqual(
            set(codes.values()), {grpc.StatusCode.PERMISSION_DENIED}, codes)
        self.assertIsNone(self._session())
        self.assertIn(_STRANGER, "\n".join(logs.output))
        self.assertFalse(_has_error_log(logs), logs.output)

    async def test_rejects_a_connection_without_alts(self):
        # No patch: the server reads the real context of the connection.
        call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIsNone(self._session())

    async def test_checks_the_caller_before_the_session_id(self):
        self._call_as(_STRANGER)
        call = await self._ping(session_id="../etc")
        self.assertEqual(await call.code(), grpc.StatusCode.PERMISSION_DENIED)

    async def test_permitted_caller_with_invalid_session_id_is_rejected(self):
        self._call_as(_CALLER)
        call = await self._ping(session_id="../etc")
        self.assertEqual(await call.code(), grpc.StatusCode.INVALID_ARGUMENT)

    async def test_rejects_a_permitted_caller_on_the_session_of_another(self):
        self._call_as(_CALLER)
        await self._ping()
        self._call_as(_OTHER)
        codes = await self._codes_of_each_rpc_kind()
        self.assertEqual(
            set(codes.values()), {grpc.StatusCode.PERMISSION_DENIED}, codes)
        self.assertEqual(self._session()["owner"], _CALLER)
        # The other caller can use its own session.
        call = await self._ping(session_id=self._new_session_id())
        self.assertEqual(await call.code(), grpc.StatusCode.OK)

    async def test_session_from_disk_asks_the_client_for_a_new_session(self):
        self._restore_session_from_disk()
        self._call_as(_CALLER)
        call = await self._ping()
        self.assertEqual(
            await call.code(), grpc.StatusCode.FAILED_PRECONDITION)
        # The same details as an RPC on a session without a config.
        self.assertEqual(await call.details(), "Session not configured")
        self.assertNotIn("owner", self._session())
        call = await self._ping(session_id=self._new_session_id())
        self.assertEqual(await call.code(), grpc.StatusCode.OK)


class TestLog(_ServerTestCase):

    policy = CallerPolicy(enforce=False, allowed_callers=_PERMITTED)

    async def test_warns_about_a_caller_that_is_not_permitted(self):
        self._call_as(_STRANGER)
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        self.assertIn(_STRANGER, "\n".join(logs.output))

    async def test_rejects_a_caller_on_the_session_of_another_in_log_mode(self):
        self._call_as(_CALLER)
        await self._ping()
        self._call_as(_OTHER)
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertIn(self.session_id, "\n".join(logs.output))
        self.assertFalse(_has_error_log(logs), logs.output)
        self.assertEqual(self._session()["owner"], _CALLER)

    async def test_rejects_a_session_from_disk_in_log_mode(self):
        self._restore_session_from_disk()
        self._call_as(_CALLER)
        call = await self._ping()
        self.assertEqual(
            await call.code(), grpc.StatusCode.FAILED_PRECONDITION)
        self.assertEqual(await call.details(), "Session not configured")

    async def test_permitted_caller_causes_no_warning(self):
        self._call_as(_CALLER)
        with self.assertNoLogs("absl", level="WARNING"):
            await self._ping()


class TestLogWithoutPermittedCallers(_ServerTestCase):

    policy = CallerPolicy(enforce=False, allowed_callers=frozenset())

    async def test_records_the_caller_without_a_warning(self):
        self._call_as(_STRANGER)
        with self.assertLogs("absl", level="INFO") as logs:
            call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        self.assertIn(_STRANGER, "\n".join(logs.output))
        self.assertNotIn("WARNING", "\n".join(logs.output))


class TestWithoutPolicy(_ServerTestCase):

    async def test_does_not_read_the_identity_of_the_caller(self):
        with patch.object(callerauth, "alts_identity") as alts_identity:
            call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        alts_identity.assert_not_called()
        self.assertIsNone(self._session()["owner"])


class _ScriptServerTestCase(_ServerTestCase):
    """Server test case with an isolated temporary session directory root."""

    async def asyncSetUp(self):
        self.tmp_sessions = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp_sessions, ignore_errors=True)
        for target in (
            (eval_service, "SESSION_RESOURCES_PATH"),
            (sessionmgr, "SESSION_RESOURCES_PATH"),
            (config_util, "SESSION_RESOURCES_PATH"),
        ):
            patcher = patch.object(target[0], target[1], self.tmp_sessions)
            patcher.start()
            self.addCleanup(patcher.stop)
        await super().asyncSetUp()

    async def _eval_config(self, cfg, resources=(), session_id=None):
        req = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.safe_dump(cfg).encode("utf-8"),
            resources=[
                eval_config_pb2.Google3Resources(address=addr, content=data)
                for addr, data in resources
            ],
        )
        call = self.stub.EvalConfig(
            req,
            metadata=[("client-rpc-id", session_id or self.session_id)],
        )
        await call.code()
        return call

    async def _eval(self, session_id=None):
        async def _empty_stream():
            if False:
                yield eval_request_pb2.EvalInputRequest()

        call = self.stub.Eval(
            _empty_stream(),
            metadata=[("client-rpc-id", session_id or self.session_id)],
        )
        await call.code()
        return call


class TestScriptAllowlistEnforce(_ScriptServerTestCase):

    policy = CallerPolicy(
        enforce=True,
        allowed_callers=_PERMITTED,
        script_allowed_callers=frozenset({_CALLER}),
    )

    async def test_rejects_unapproved_script_caller_on_eval_config(self):
        self._call_as(_OTHER)
        for key in ("set_up_script", "tear_down_script"):
            with self.subTest(key=key):
                sid = self._new_session_id()
                with self.assertLogs("absl", level="WARNING") as logs:
                    call = await self._eval_config(
                        {key: "script.sh"},
                        resources=[("script.sh", b"#!/bin/bash\n")],
                        session_id=sid,
                    )
                self.assertEqual(
                    await call.code(), grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertTrue(await call.details())
                self.assertIn(_OTHER, "\n".join(logs.output))
                self.assertFalse(_has_error_log(logs), logs.output)
                # Rejected EvalConfig writes no files and sets no session config.
                self.assertFalse(
                    os.path.exists(os.path.join(self.tmp_sessions, sid))
                )
                self.assertNotIn("config", self._session(sid))

    async def test_unapproved_script_caller_can_still_configure_without_scripts(
        self,
    ):
        self._call_as(_OTHER)
        call = await self._eval_config({"experiment_name": "no-scripts"})
        self.assertEqual(await call.code(), grpc.StatusCode.OK)

    async def test_empty_and_falsy_script_values(self):
        # None and "" mean no script is configured and succeed for unapproved
        # callers in both EvalConfig and Eval.
        self._call_as(_OTHER)
        for key in ("set_up_script", "tear_down_script"):
            for empty_val in (None, ""):
                with self.subTest(key=key, empty_val=empty_val):
                    sid = self._new_session_id()
                    with self.assertNoLogs("absl", level="WARNING"):
                        cfg_call = await self._eval_config(
                            {"experiment_name": "empty", key: empty_val},
                            session_id=sid,
                        )
                    self.assertEqual(await cfg_call.code(), grpc.StatusCode.OK)
                    with (
                        patch.object(
                            eval_service, "run_script"
                        ) as run_script_mock,
                        patch.object(
                            eval_service,
                            "get_orchestrator",
                            return_value=_FakeOrchestrator(),
                        ),
                        patch.object(
                            eval_service, "_process_results", return_value={}
                        ),
                        self.assertNoLogs("absl", level="WARNING"),
                    ):
                        eval_call = await self._eval(session_id=sid)
                    self.assertEqual(await eval_call.code(), grpc.StatusCode.OK)
                    run_script_mock.assert_not_called()

        # Whitespace and falsy non-strings are treated as configured scripts:
        # unapproved callers get PERMISSION_DENIED, approved get INVALID_ARGUMENT.
        falsy_values = ("   ", False, 0, [], {})
        for caller, expected_code in (
            (_OTHER, grpc.StatusCode.PERMISSION_DENIED),
            (_CALLER, grpc.StatusCode.INVALID_ARGUMENT),
        ):
            self._call_as(caller)
            for key in ("set_up_script", "tear_down_script"):
                for bad_val in falsy_values:
                    with self.subTest(
                        caller=caller, key=key, bad_val=bad_val
                    ):
                        sid = self._new_session_id()
                        with self.assertLogs("absl", level="WARNING") as logs:
                            cfg_call = await self._eval_config(
                                {key: bad_val},
                                resources=[("ok.txt", b"data")],
                                session_id=sid,
                            )
                        self.assertEqual(await cfg_call.code(), expected_code)
                        self.assertTrue(await cfg_call.details())
                        self.assertFalse(_has_error_log(logs), logs.output)
                        self.assertFalse(
                            os.path.exists(os.path.join(self.tmp_sessions, sid))
                        )
                        self.assertNotIn("config", self._session(sid))

                        # Same rejection on Eval if injected into session config.
                        eval_sid = self._new_session_id()
                        await self._ping(session_id=eval_sid)
                        self._session(eval_sid)["config"] = {key: bad_val}
                        with (
                            patch.object(
                                eval_service, "run_script"
                            ) as run_script_mock,
                            self.assertLogs("absl", level="WARNING") as elogs,
                        ):
                            eval_call = await self._eval(session_id=eval_sid)
                        self.assertEqual(await eval_call.code(), expected_code)
                        self.assertTrue(await eval_call.details())
                        self.assertFalse(_has_error_log(elogs), elogs.output)
                        run_script_mock.assert_not_called()

    async def test_rejects_unapproved_script_caller_on_eval_even_without_eval_config(
        self,
    ):
        self._call_as(_OTHER)
        for key in ("set_up_script", "tear_down_script"):
            with self.subTest(key=key):
                sid = self._new_session_id()
                session_dir = os.path.join(self.tmp_sessions, sid)
                os.makedirs(session_dir, exist_ok=True)
                script_path = os.path.join(session_dir, "script.sh")
                with open(script_path, "w", encoding="utf-8") as f:
                    f.write("#!/bin/bash\n")
                await self._ping(session_id=sid)
                self._session(sid)["config"] = {key: script_path}

                with (
                    patch.object(eval_service, "run_script") as run_script_mock,
                    self.assertLogs("absl", level="WARNING") as logs,
                ):
                    call = await self._eval(session_id=sid)
                self.assertEqual(
                    await call.code(), grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertTrue(await call.details())
                run_script_mock.assert_not_called()
                self.assertIn(_OTHER, "\n".join(logs.output))
                self.assertFalse(_has_error_log(logs), logs.output)

    async def test_rejects_unapproved_caller_before_script_path_check(self):
        self._call_as(_OTHER)
        sid = self._new_session_id()
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._eval_config(
                {"set_up_script": "/etc/passwd"},
                resources=[("ok.txt", b"data")],
                session_id=sid,
            )
        self.assertEqual(await call.code(), grpc.StatusCode.PERMISSION_DENIED)
        self.assertTrue(await call.details())
        self.assertIn(_OTHER, "\n".join(logs.output))
        self.assertFalse(_has_error_log(logs), logs.output)
        self.assertFalse(os.path.exists(os.path.join(self.tmp_sessions, sid)))
        self.assertNotIn("config", self._session(sid))

        # Eval also enforces PERMISSION_DENIED before INVALID_ARGUMENT.
        for key in ("set_up_script", "tear_down_script"):
            with self.subTest(key=key):
                eval_sid = self._new_session_id()
                await self._ping(session_id=eval_sid)
                self._session(eval_sid)["config"] = {key: "/etc/passwd"}
                with (
                    patch.object(eval_service, "run_script") as run_script_mock,
                    self.assertLogs("absl", level="WARNING") as elogs,
                ):
                    eval_call = await self._eval(session_id=eval_sid)
                self.assertEqual(
                    await eval_call.code(), grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertTrue(await eval_call.details())
                self.assertIn(_OTHER, "\n".join(elogs.output))
                self.assertFalse(_has_error_log(elogs), elogs.output)
                run_script_mock.assert_not_called()

    async def test_approved_script_caller_can_configure_valid_scripts(self):
        self._call_as(_CALLER)
        call = await self._eval_config(
            {
                "set_up_script": "scripts/setup.sh",
                "tear_down_script": "scripts/teardown.sh",
            },
            resources=[
                ("scripts/setup.sh", b"#!/bin/bash\n"),
                ("scripts/teardown.sh", b"#!/bin/bash\n"),
            ],
        )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)

    async def test_approved_script_caller_runs_setup_and_teardown_scripts_in_eval(
        self,
    ):
        self._call_as(_CALLER)
        call = await self._eval_config(
            {
                "set_up_script": "scripts/setup.sh",
                "tear_down_script": "scripts/teardown.sh",
            },
            resources=[
                ("scripts/setup.sh", b"#!/bin/bash\n"),
                ("scripts/teardown.sh", b"#!/bin/bash\n"),
            ],
        )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        session_dir = os.path.join(self.tmp_sessions, self.session_id)
        expected_setup = os.path.realpath(
            os.path.join(session_dir, "scripts", "setup.sh")
        )
        expected_teardown = os.path.realpath(
            os.path.join(session_dir, "scripts", "teardown.sh")
        )
        with (
            patch.object(
                eval_service, "run_script", return_value=0
            ) as run_script_mock,
            patch.object(
                eval_service,
                "get_orchestrator",
                return_value=_FakeOrchestrator(),
            ),
            patch.object(eval_service, "_process_results", return_value={}),
        ):
            eval_call = await self._eval()
        self.assertEqual(await eval_call.code(), grpc.StatusCode.OK)
        self.assertEqual(
            run_script_mock.call_args_list,
            [
                mock_call(
                    expected_setup, session_dir, "setup",
                    timeout_seconds=eval_service.DEFAULT_SCRIPT_TIMEOUT_SECONDS,
                    allowed_env_names=eval_service.server_script_env_names()),
                mock_call(
                    expected_teardown, session_dir, "teardown",
                    timeout_seconds=eval_service.DEFAULT_SCRIPT_TIMEOUT_SECONDS,
                    allowed_env_names=eval_service.server_script_env_names()),
            ],
        )


class TestScriptAllowlistEnforceEmpty(_ScriptServerTestCase):

    policy = CallerPolicy(
        enforce=True,
        allowed_callers=_PERMITTED,
        script_allowed_callers=frozenset(),
    )

    async def test_empty_script_allowlist_rejects_scripts_and_allows_scriptless(
        self,
    ):
        self._call_as(_CALLER)
        for key in ("set_up_script", "tear_down_script"):
            with self.subTest(key=key):
                sid = self._new_session_id()
                with self.assertLogs("absl", level="WARNING") as logs:
                    call = await self._eval_config(
                        {key: "script.sh"},
                        resources=[("script.sh", b"#!/bin/bash\n")],
                        session_id=sid,
                    )
                self.assertEqual(
                    await call.code(), grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertTrue(await call.details())
                self.assertIn(_CALLER, "\n".join(logs.output))
                self.assertFalse(_has_error_log(logs), logs.output)
                self.assertFalse(
                    os.path.exists(os.path.join(self.tmp_sessions, sid))
                )
                self.assertNotIn("config", self._session(sid))

        ok_sid = self._new_session_id()
        ok_call = await self._eval_config(
            {"experiment_name": "no-scripts"}, session_id=ok_sid
        )
        self.assertEqual(await ok_call.code(), grpc.StatusCode.OK)


class TestScriptAllowlistLogEmpty(_ScriptServerTestCase):

    policy = CallerPolicy(
        enforce=False,
        allowed_callers=_PERMITTED,
        script_allowed_callers=frozenset(),
    )

    async def test_warns_on_script_when_script_allowlist_is_empty(self):
        self._call_as(_CALLER)
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._eval_config(
                {"tear_down_script": "teardown.sh"},
                resources=[("teardown.sh", b"#!/bin/bash\n")],
            )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        self.assertIn(_CALLER, "\n".join(logs.output))
        self.assertFalse(_has_error_log(logs), logs.output)

        expected_path = os.path.realpath(
            os.path.join(self.tmp_sessions, self.session_id, "teardown.sh")
        )
        with (
            patch.object(
                eval_service, "run_script", return_value=0
            ) as run_script_mock,
            patch.object(
                eval_service,
                "get_orchestrator",
                return_value=_FakeOrchestrator(),
            ),
            patch.object(eval_service, "_process_results", return_value={}),
            self.assertLogs("absl", level="WARNING") as eval_logs,
        ):
            eval_call = await self._eval()
        self.assertEqual(await eval_call.code(), grpc.StatusCode.OK)
        self.assertIn(_CALLER, "\n".join(eval_logs.output))
        self.assertFalse(_has_error_log(eval_logs), eval_logs.output)
        run_script_mock.assert_called_once_with(
            expected_path,
            os.path.join(self.tmp_sessions, self.session_id),
            "teardown",
            timeout_seconds=eval_service.DEFAULT_SCRIPT_TIMEOUT_SECONDS,
            allowed_env_names=eval_service.server_script_env_names(),
        )


class TestScriptAllowlistLog(_ScriptServerTestCase):

    policy = CallerPolicy(
        enforce=False,
        allowed_callers=_PERMITTED,
        script_allowed_callers=frozenset({_CALLER}),
    )

    async def test_warns_and_allows_unapproved_script_caller_in_log_mode(self):
        self._call_as(_OTHER)
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._eval_config(
                {"set_up_script": "setup.sh"},
                resources=[("setup.sh", b"#!/bin/bash\n")],
            )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        self.assertIn(_OTHER, "\n".join(logs.output))
        self.assertFalse(_has_error_log(logs), logs.output)

        expected_path = os.path.realpath(
            os.path.join(self.tmp_sessions, self.session_id, "setup.sh")
        )
        with (
            patch.object(
                eval_service, "run_script", return_value=0
            ) as run_script_mock,
            patch.object(
                eval_service,
                "get_orchestrator",
                return_value=_FakeOrchestrator(),
            ),
            patch.object(eval_service, "_process_results", return_value={}),
            self.assertLogs("absl", level="WARNING") as eval_logs,
        ):
            eval_call = await self._eval()
        self.assertEqual(await eval_call.code(), grpc.StatusCode.OK)
        self.assertIn(_OTHER, "\n".join(eval_logs.output))
        self.assertFalse(_has_error_log(eval_logs), eval_logs.output)
        run_script_mock.assert_called_once_with(
            expected_path,
            os.path.join(self.tmp_sessions, self.session_id),
            "setup",
            timeout_seconds=eval_service.DEFAULT_SCRIPT_TIMEOUT_SECONDS,
            allowed_env_names=eval_service.server_script_env_names(),
        )

    async def test_approved_script_caller_emits_no_warning(self):
        self._call_as(_CALLER)
        with self.assertNoLogs("absl", level="WARNING"):
            call = await self._eval_config(
                {"set_up_script": "setup.sh"},
                resources=[("setup.sh", b"#!/bin/bash\n")],
            )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)

        expected_path = os.path.realpath(
            os.path.join(self.tmp_sessions, self.session_id, "setup.sh")
        )
        with (
            patch.object(
                eval_service, "run_script", return_value=0
            ) as run_script_mock,
            patch.object(
                eval_service,
                "get_orchestrator",
                return_value=_FakeOrchestrator(),
            ),
            patch.object(eval_service, "_process_results", return_value={}),
            self.assertNoLogs("absl", level="WARNING"),
        ):
            eval_call = await self._eval()
        self.assertEqual(await eval_call.code(), grpc.StatusCode.OK)
        run_script_mock.assert_called_once_with(
            expected_path,
            os.path.join(self.tmp_sessions, self.session_id),
            "setup",
            timeout_seconds=eval_service.DEFAULT_SCRIPT_TIMEOUT_SECONDS,
            allowed_env_names=eval_service.server_script_env_names(),
        )


class TestScriptAllowlistLogUnlistedCaller(_ScriptServerTestCase):

    policy = CallerPolicy(
        enforce=False,
        allowed_callers=frozenset({_CALLER}),
        script_allowed_callers=frozenset({_OTHER}),
    )

    async def test_warns_when_script_caller_is_not_in_allowed_callers(self):
        self._call_as(_OTHER)
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._eval_config(
                {"set_up_script": "setup.sh"},
                resources=[("setup.sh", b"#!/bin/bash\n")],
            )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        log_output = "\n".join(logs.output)
        self.assertIn(callerauth.ALLOWED_CALLERS_SETTING, log_output)
        self.assertNotIn(callerauth.SCRIPT_ALLOWED_CALLERS_SETTING, log_output)
        self.assertIn("requested set_up_script", log_output)
        self.assertFalse(_has_error_log(logs), logs.output)


class TestScriptPathConfinement(_ScriptServerTestCase):

    # policy=None mirrors --localhost mode: path confinement still applies.
    policy = None

    async def test_eval_config_allows_valid_scripts_without_policy(self):
        with patch.object(callerauth, "alts_identity") as alts_identity:
            call = await self._eval_config(
                {"set_up_script": "setup.sh"},
                resources=[("setup.sh", b"#!/bin/bash\n")],
            )
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        alts_identity.assert_not_called()

    async def test_eval_config_rejects_paths_outside_session_dir(self):
        for key in ("set_up_script", "tear_down_script"):
            for bad_path in (
                "/etc/passwd",
                "not_uploaded.sh",
                "google3/../../etc/passwd",
                "../escape.sh",
                "   ",
                False,
                0,
                [],
                {},
                123,
            ):
                with self.subTest(key=key, bad_path=bad_path):
                    sid = self._new_session_id()
                    with self.assertLogs("absl", level="WARNING") as logs:
                        call = await self._eval_config(
                            {key: bad_path},
                            resources=[("ok.txt", b"data")],
                            session_id=sid,
                        )
                    self.assertEqual(
                        await call.code(), grpc.StatusCode.INVALID_ARGUMENT
                    )
                    self.assertTrue(await call.details())
                    self.assertFalse(_has_error_log(logs), logs.output)
                    self.assertFalse(
                        os.path.exists(os.path.join(self.tmp_sessions, sid))
                    )
                    self.assertNotIn("config", self._session(sid))

    async def test_eval_config_rejects_symlink_in_session_dir(self):
        outside = os.path.join(self.tmp_sessions, "outside.sh")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n")

        for kind in ("external_file", "internal_file", "internal_dir"):
            with self.subTest(kind=kind):
                sid = self._new_session_id()
                session_dir = os.path.join(self.tmp_sessions, sid)
                os.makedirs(session_dir, exist_ok=True)
                inside = os.path.join(session_dir, "real.sh")
                with open(inside, "w", encoding="utf-8") as f:
                    f.write("#!/bin/bash\n")
                real_sub = os.path.join(session_dir, "sub")
                os.makedirs(real_sub, exist_ok=True)

                if kind == "external_file":
                    script_path = os.path.join(session_dir, "ext.sh")
                    os.symlink(outside, script_path)
                elif kind == "internal_file":
                    script_path = os.path.join(session_dir, "int.sh")
                    os.symlink(inside, script_path)
                else:
                    link_dir = os.path.join(session_dir, "dir_link")
                    os.symlink(real_sub, link_dir)
                    script_path = os.path.join(link_dir, "setup.sh")

                with self.assertLogs("absl", level="WARNING") as logs:
                    call = await self._eval_config(
                        {"set_up_script": script_path},
                        resources=[("ok.txt", b"data")],
                        session_id=sid,
                    )
                self.assertEqual(
                    await call.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self.assertTrue(await call.details())
                self.assertFalse(_has_error_log(logs), logs.output)
                self.assertFalse(
                    os.path.exists(os.path.join(session_dir, "ok.txt"))
                )
                self.assertNotIn("config", self._session(sid))

    async def test_eval_rejects_symlink_swapped_after_eval_config(self):
        outside = os.path.join(self.tmp_sessions, "outside.sh")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n")

        for target_key in ("set_up_script", "tear_down_script"):
            for swap_kind in ("external_file", "internal_file", "internal_dir"):
                with self.subTest(target_key=target_key, swap_kind=swap_kind):
                    sid = self._new_session_id()
                    cfg_call = await self._eval_config(
                        {
                            "set_up_script": "scripts/setup.sh",
                            "tear_down_script": "scripts/teardown.sh",
                        },
                        resources=[
                            ("scripts/setup.sh", b"#!/bin/bash\n"),
                            ("scripts/teardown.sh", b"#!/bin/bash\n"),
                            ("other/real.sh", b"#!/bin/bash\n"),
                        ],
                        session_id=sid,
                    )
                    self.assertEqual(await cfg_call.code(), grpc.StatusCode.OK)

                    session_dir = os.path.join(self.tmp_sessions, sid)
                    filename = (
                        "setup.sh"
                        if target_key == "set_up_script"
                        else "teardown.sh"
                    )
                    scripts_dir = os.path.join(session_dir, "scripts")
                    script_path = os.path.join(scripts_dir, filename)
                    if swap_kind == "external_file":
                        os.remove(script_path)
                        os.symlink(outside, script_path)
                    elif swap_kind == "internal_file":
                        os.remove(script_path)
                        os.symlink(
                            os.path.join(session_dir, "other", "real.sh"),
                            script_path,
                        )
                    else:
                        shutil.rmtree(scripts_dir)
                        os.symlink(
                            os.path.join(session_dir, "other"), scripts_dir
                        )

                    with (
                        patch.object(
                            eval_service, "run_script"
                        ) as run_script_mock,
                        self.assertLogs("absl", level="WARNING") as logs,
                    ):
                        eval_call = await self._eval(session_id=sid)
                    self.assertEqual(
                        await eval_call.code(), grpc.StatusCode.INVALID_ARGUMENT
                    )
                    self.assertTrue(await eval_call.details())
                    self.assertFalse(_has_error_log(logs), logs.output)
                    # Neither set_up_script nor tear_down_script runs.
                    run_script_mock.assert_not_called()

    async def test_eval_rejects_tear_down_script_outside_session_dir(self):
        sid = self._new_session_id()
        session_dir = os.path.join(self.tmp_sessions, sid)
        os.makedirs(session_dir, exist_ok=True)
        setup_path = os.path.join(session_dir, "setup.sh")
        with open(setup_path, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n")
        await self._ping(session_id=sid)
        self._session(sid)["config"] = {
            "set_up_script": setup_path,
            "tear_down_script": "/etc/passwd",
        }

        with (
            patch.object(eval_service, "run_script") as run_script_mock,
            self.assertLogs("absl", level="WARNING") as logs,
        ):
            eval_call = await self._eval(session_id=sid)
        self.assertEqual(
            await eval_call.code(), grpc.StatusCode.INVALID_ARGUMENT
        )
        self.assertTrue(await eval_call.details())
        self.assertFalse(_has_error_log(logs), logs.output)
        # Rejected before set_up_script runs.
        run_script_mock.assert_not_called()


class TestRunTearDownScript(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.session_dir = os.path.join(self.tmp, "sid")
        os.makedirs(self.session_dir)

    def test_refuses_symlink_swap_and_non_regular_files(self):
        outside = os.path.join(self.tmp, "outside.sh")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n")
        inside = os.path.join(self.session_dir, "real.sh")
        with open(inside, "w", encoding="utf-8") as f:
            f.write("#!/bin/bash\n")

        ext_link = os.path.join(self.session_dir, "ext_teardown.sh")
        os.symlink(outside, ext_link)
        int_link = os.path.join(self.session_dir, "int_teardown.sh")
        os.symlink(inside, int_link)

        bad_targets = [ext_link, int_link, False, 0, [], {}]
        if hasattr(os, "mkfifo"):
            fifo = os.path.join(self.session_dir, "fifo_teardown.sh")
            os.mkfifo(fifo)
            bad_targets.append(fifo)

        for target in bad_targets:
            with self.subTest(target=target):
                with (
                    patch.object(eval_service, "run_script") as run_script_mock,
                    self.assertLogs("absl", level="WARNING") as logs,
                ):
                    eval_service._run_tear_down_script(
                        {"tear_down_script": target}, self.session_dir
                    )
                run_script_mock.assert_not_called()
                self.assertIn(
                    "Refusing to run tear_down_script", "\n".join(logs.output)
                )
                self.assertFalse(_has_error_log(logs), logs.output)

    def test_ignores_empty_or_none_tear_down_script(self):
        for empty_val in (None, ""):
            with self.subTest(empty_val=empty_val):
                with (
                    patch.object(eval_service, "run_script") as run_script_mock,
                    self.assertNoLogs("absl", level="WARNING"),
                ):
                    eval_service._run_tear_down_script(
                        {"tear_down_script": empty_val}, self.session_dir
                    )
                run_script_mock.assert_not_called()


if __name__ == "__main__":
    unittest.main()
