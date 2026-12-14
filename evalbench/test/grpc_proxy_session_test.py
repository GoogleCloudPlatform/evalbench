"""Tests for the session queues of the gRPC proxy model."""

import contextvars
import os
import queue
import shutil
import tempfile
import threading
import unittest
from types import SimpleNamespace

from evaluator.cortadoevaluator import CortadoEvaluator
from generators.models import get_generator
from generators.models.grpc_proxy import PROXY_QUEUES, GrpcProxyModel
from util.context import rpc_id_var


class GrpcProxySessionTest(unittest.TestCase):

    def setUp(self):
        PROXY_QUEUES.clear()
        self.addCleanup(PROXY_QUEUES.clear)
        self._stop = threading.Event()
        self.addCleanup(self._stop.set)

    def _start_session(self, session_id):
        """Adds a session and a client thread that answers its requests."""
        inboxes, out_queue = {}, queue.Queue()
        PROXY_QUEUES[session_id] = (inboxes, out_queue)

        def client():
            while not self._stop.is_set():
                try:
                    request = out_queue.get(timeout=0.1)
                except queue.Empty:
                    continue
                inboxes[request.conversation_id].put(SimpleNamespace(
                    generated_sql=f"sql from {session_id}",
                    generated_nl_response="",
                ))

        threading.Thread(target=client, daemon=True).start()

    @staticmethod
    def _generate(model, conv_id="c1"):
        return model.generate({"id": conv_id, "nl_prompt": "q"})["generated_sql"]

    def test_model_uses_the_queues_of_its_session(self):
        self._start_session("a")
        self._start_session("b")

        for session_id in ("b", "a"):
            model = GrpcProxyModel({}, session_id=session_id)
            self.assertEqual(self._generate(model), f"sql from {session_id}")

    def test_model_without_a_session_id_uses_the_rpc_id(self):
        self._start_session("a")
        self._start_session("b")
        model = GrpcProxyModel({})

        def run():
            rpc_id_var.set("b")
            return self._generate(model)

        self.assertEqual(contextvars.copy_context().run(run), "sql from b")

    def test_model_without_identity_fails(self):
        # No fallback to the only session: it can be the session of another
        # client.
        self._start_session("a")

        with self.assertRaisesRegex(RuntimeError, "not active"):
            self._generate(GrpcProxyModel({}))

    def test_model_without_a_session_id_fails_after_its_session_ended(self):
        self._start_session("a")
        model = GrpcProxyModel({})

        def run():
            rpc_id_var.set("ended")
            return self._generate(model)

        with self.assertRaisesRegex(RuntimeError, "not active"):
            contextvars.copy_context().run(run)

    def test_model_fails_after_its_session_ended(self):
        self._start_session("a")

        with self.assertRaisesRegex(RuntimeError, "not active"):
            self._generate(GrpcProxyModel({}, session_id="ended"))

    def test_session_id_in_the_model_config_has_no_effect(self):
        # A client can upload the model config. It must not select the
        # session of another client.
        self._start_session("a")
        self._start_session("b")
        model = GrpcProxyModel({"session_id": "a"})

        def run():
            rpc_id_var.set("b")
            return self._generate(model)

        self.assertIsNone(model.session_id)
        self.assertEqual(contextvars.copy_context().run(run), "sql from b")
        with self.assertRaisesRegex(RuntimeError, "not active"):
            self._without_rpc_id(lambda: self._generate(model))

    def test_get_generator_ignores_session_id_in_the_model_yaml(self):
        self._start_session("a")
        self._start_session("b")
        model_yaml = self._write_model_yaml("session_id: a\n")

        def run():
            rpc_id_var.set("b")
            model = get_generator(
                {"lock": threading.Lock(), "registered_models": {}},
                model_yaml)
            return model.session_id, self._generate(model)

        self.assertEqual(
            contextvars.copy_context().run(run), ("b", "sql from b"))

    def test_caller_without_rpc_id_does_not_use_the_default_session(self):
        # "default" is the default of rpc_id_var. It is also a valid ID for
        # the session of a client.
        self._start_session("default")
        model_yaml = self._write_model_yaml("")
        model = self._without_rpc_id(lambda: get_generator(
            {"lock": threading.Lock(), "registered_models": {}}, model_yaml))

        with self.assertRaisesRegex(RuntimeError, "not active"):
            self._without_rpc_id(lambda: self._generate(model))

        def run():
            rpc_id_var.set("default")
            return self._generate(model)

        self.assertEqual(
            contextvars.copy_context().run(run), "sql from default")

    def test_cortado_evaluator_uses_session_id_of_the_run_config(self):
        model_yaml = self._write_model_yaml("session_id: a\n")

        evaluator = CortadoEvaluator(
            {"model_config": model_yaml, "session_id": "b"})
        self.assertEqual(evaluator.generator.session_id, "b")

        evaluator = CortadoEvaluator({"model_config": model_yaml})
        self.assertIsNone(evaluator.generator.session_id)

    @staticmethod
    def _without_rpc_id(fn):
        # A new context has no RPC ID, also if a different test set one.
        return contextvars.Context().run(fn)

    def _write_model_yaml(self, extra):
        tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, tmp)
        path = os.path.join(tmp, "model.yaml")
        with open(path, "w") as f:
            f.write("generator: grpc_proxy\n" + extra)
        return path


if __name__ == "__main__":
    unittest.main()
