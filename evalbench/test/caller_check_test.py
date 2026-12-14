"""Tests for the caller check and the session owner check of the eval server."""

import time
import unittest
import uuid
from unittest.mock import patch

import grpc

import eval_service
from evalproto import eval_request_pb2, eval_service_pb2_grpc
from util import callerauth, get_SessionManager
from util.callerauth import CallerPolicy

_CALLER = "caller-a@example.iam.gserviceaccount.com"
_OTHER = "caller-b@example.iam.gserviceaccount.com"
_STRANGER = "stranger@example.iam.gserviceaccount.com"
_PERMITTED = frozenset({_CALLER, _OTHER})


class _Abort(Exception):
    """Stands in for the exception that context.abort raises."""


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
            eval_service.EvalServicer(), self.server)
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
            "create_ts": time.time(), "session_id": self.session_id}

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
        self.assertNotIn("ERROR", "\n".join(logs.output))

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

    async def test_warns_about_a_caller_on_the_session_of_another(self):
        self._call_as(_CALLER)
        await self._ping()
        self._call_as(_OTHER)
        with self.assertLogs("absl", level="WARNING") as logs:
            call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.OK)
        self.assertIn(self.session_id, "\n".join(logs.output))
        self.assertEqual(self._session()["owner"], _CALLER)

    async def test_permits_a_session_from_disk(self):
        self._restore_session_from_disk()
        self._call_as(_CALLER)
        call = await self._ping()
        self.assertEqual(await call.code(), grpc.StatusCode.OK)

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


if __name__ == "__main__":
    unittest.main()
