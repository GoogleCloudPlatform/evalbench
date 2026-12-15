"""Tests for .ci/release/wait_for_ready.py against the real health server."""

import importlib.util
import os
import socket
import threading
import unittest
from unittest.mock import patch

from util import health

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_SCRIPT = os.path.join(_REPO_ROOT, ".ci", "release", "wait_for_ready.py")


def _load_script():
    spec = importlib.util.spec_from_file_location("wait_for_ready", _SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


wait_for_ready = _load_script()

_READY = b"HTTP/1.0 200 OK\r\nContent-Length: 12\r\n\r\nok: serving\n"
# Answers that stop before their end.
_BROKEN = {
    "bad status line": b"garbage\r\n\r\n",
    "short 200 body": b"HTTP/1.0 200 OK\r\nContent-Length: 100\r\n\r\nok",
    "short 503 body": (b"HTTP/1.0 503 Service Unavailable\r\n"
                       b"Content-Length: 100\r\n\r\nunhealthy"),
}


def _serve_raw(test, answers):
    """Answers each connection with the next raw answer. The last one repeats.

    Sets EVALBENCH_HEALTH_PORT to the port of the server.
    """
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    # accept() must return at intervals, so the thread can stop.
    listener.settimeout(0.1)
    stop = threading.Event()
    answers = list(answers)

    def loop():
        while not stop.is_set():
            try:
                connection, _ = listener.accept()
            except TimeoutError:
                continue
            with connection:
                connection.recv(4096)
                answer = answers.pop(0) if len(answers) > 1 else answers[0]
                connection.sendall(answer)

    thread = threading.Thread(target=loop, daemon=True)
    thread.start()
    test.addCleanup(listener.close)
    test.addCleanup(thread.join)
    test.addCleanup(stop.set)
    port = str(listener.getsockname()[1])
    patcher = patch.dict(os.environ, {"EVALBENCH_HEALTH_PORT": port})
    patcher.start()
    test.addCleanup(patcher.stop)


class TestWaitForReady(unittest.TestCase):

    def setUp(self):
        self.state = health.HealthState()
        self.server = health.start_health_server(self.state, port=0)
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        port = str(self.server.server_address[1])
        patcher = patch.dict(os.environ, {"EVALBENCH_HEALTH_PORT": port})
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_ready(self):
        self.state.beat()
        self.state.set_serving(True)

    def test_returns_0_for_a_ready_server(self):
        self._make_ready()
        self.assertEqual(wait_for_ready.wait(timeout=5, interval=0.2), 0)

    def test_returns_1_while_the_grpc_server_does_not_serve(self):
        self.state.beat()
        self.assertEqual(wait_for_ready.wait(timeout=0.5, interval=0.1), 1)

    def test_waits_until_the_server_becomes_ready(self):
        timer = threading.Timer(0.3, self._make_ready)
        timer.start()
        self.addCleanup(timer.cancel)
        self.assertEqual(wait_for_ready.wait(timeout=5, interval=0.1), 0)

    def test_returns_1_if_no_server_listens(self):
        self.server.shutdown()
        self.server.server_close()
        self.assertEqual(wait_for_ready.wait(timeout=0.5, interval=0.1), 1)

    def test_does_not_use_a_proxy(self):
        self._make_ready()
        proxy = {"http_proxy": "http://127.0.0.1:1", "no_proxy": ""}
        with patch.dict(os.environ, proxy):
            self.assertEqual(wait_for_ready.wait(timeout=2, interval=0.2), 0)


class TestBrokenAnswers(unittest.TestCase):
    """A server that starts or restarts can send an answer that stops early."""

    def test_keeps_waiting_after_a_broken_answer(self):
        for name, answer in _BROKEN.items():
            with self.subTest(name):
                _serve_raw(self, [answer])
                self.assertEqual(
                    wait_for_ready.wait(timeout=0.5, interval=0.1), 1)

    def test_returns_0_if_the_server_becomes_ready_after_a_broken_answer(self):
        for name, answer in _BROKEN.items():
            with self.subTest(name):
                _serve_raw(self, [answer, _READY])
                self.assertEqual(
                    wait_for_ready.wait(timeout=5, interval=0.1), 0)


if __name__ == "__main__":
    unittest.main()
