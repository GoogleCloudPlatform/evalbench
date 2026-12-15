"""Tests for supervisor_fatal_exit and k8s caller-policy Secret wiring."""

import configparser
import io
import os
import signal
import unittest
from unittest.mock import patch

import yaml

from util import supervisor_fatal_exit

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_SUPERVISORD_CONF = os.path.join(
    _REPO_ROOT, "evalbench_service", "supervisord_evalbench.conf"
)
_K8S_MANIFESTS = (
    os.path.join(_REPO_ROOT, "evalbench_service", "k8s", "evalbench.yaml"),
    os.path.join(
        _REPO_ROOT, "evalbench_service", "k8s", "evalbench-test.yaml"
    ),
)


def _make_event_stream(eventname: str, payload: bytes) -> io.BytesIO:
    header = (
        f"ver:3.0 server:supervisor serial:1 pool:exit_on_fatal "
        f"poolserial:1 eventname:{eventname} len:{len(payload)}\n"
    ).encode("utf-8")
    return io.BytesIO(header + payload)


class TestSupervisorFatalExit(unittest.TestCase):

    def test_fatal_event_acks_and_signals_parent_with_sigterm(self):
        payload = (
            b"processname:evalbench_server groupname:evalbench_server "
            b"from_state:BACKOFF"
        )
        stdin = _make_event_stream("PROCESS_STATE_FATAL", payload)
        stdout = io.BytesIO()
        stderr = io.BytesIO()

        with (
            patch.object(os, "getppid", return_value=42),
            patch.object(os, "kill") as kill_mock,
        ):
            keep_going = supervisor_fatal_exit.handle_one_event(
                stdin, stdout, stderr
            )

        self.assertFalse(keep_going)
        self.assertEqual(stdout.getvalue(), b"READY\nRESULT 2\nOK")
        kill_mock.assert_called_once_with(42, signal.SIGTERM)
        err_text = stderr.getvalue().decode("utf-8")
        self.assertIn("PROCESS_STATE_FATAL", err_text)
        self.assertIn("evalbench_server", err_text)
        self.assertIn("42", err_text)

    def test_non_fatal_event_acks_and_keeps_listening(self):
        payload = b"processname:evalbench_server from_state:RUNNING"
        stdin = _make_event_stream("PROCESS_STATE_EXITED", payload)
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        called = []

        keep_going = supervisor_fatal_exit.handle_one_event(
            stdin, stdout, stderr, on_fatal=lambda *args: called.append(args)
        )

        self.assertTrue(keep_going)
        self.assertEqual(stdout.getvalue(), b"READY\nRESULT 2\nOK")
        self.assertEqual(called, [])
        self.assertEqual(stderr.getvalue(), b"")

    def test_eof_stops_cleanly_without_signaling(self):
        stdin = io.BytesIO(b"")
        stdout = io.BytesIO()
        stderr = io.BytesIO()
        called = []

        keep_going = supervisor_fatal_exit.handle_one_event(
            stdin, stdout, stderr, on_fatal=lambda *args: called.append(args)
        )

        self.assertFalse(keep_going)
        self.assertEqual(stdout.getvalue(), b"READY\n")
        self.assertEqual(called, [])

    def test_malformed_length_does_not_crash(self):
        stdin = io.BytesIO(b"eventname:PROCESS_STATE_EXITED len:notanint\n")
        stdout = io.BytesIO()
        stderr = io.BytesIO()

        keep_going = supervisor_fatal_exit.handle_one_event(
            stdin, stdout, stderr
        )

        self.assertTrue(keep_going)
        self.assertEqual(stdout.getvalue(), b"READY\nRESULT 2\nOK")


class TestSupervisordEvalbenchConf(unittest.TestCase):

    def test_configures_exit_on_fatal_eventlistener(self):
        parser = configparser.ConfigParser()
        read_files = parser.read(_SUPERVISORD_CONF)
        self.assertEqual(read_files, [_SUPERVISORD_CONF])
        self.assertTrue(parser.has_section("program:evalbench_server"))
        server_section = parser["program:evalbench_server"]
        self.assertGreaterEqual(int(server_section["startsecs"]), 5)
        self.assertTrue(parser.has_section("eventlistener:exit_on_fatal"))
        section = parser["eventlistener:exit_on_fatal"]
        self.assertEqual(section["events"], "PROCESS_STATE_FATAL")
        self.assertEqual(section["directory"], "/evalbench")
        self.assertIn("evalbench/util/supervisor_fatal_exit.py", section["command"])
        # Eventlistener stdout carries the supervisor protocol, not logs.
        self.assertNotIn("stdout_logfile", section)
        script_path = os.path.join(
            _REPO_ROOT, "evalbench", "util", "supervisor_fatal_exit.py"
        )
        self.assertTrue(os.path.isfile(script_path))


class TestK8sCallerPolicySecretRef(unittest.TestCase):

    def test_deployments_reference_optional_caller_policy_secret(self):
        for manifest_path in _K8S_MANIFESTS:
            with self.subTest(manifest=os.path.basename(manifest_path)):
                with open(manifest_path, encoding="utf-8") as f:
                    doc = yaml.safe_load(f)
                containers = doc["spec"]["template"]["spec"]["containers"]
                self.assertEqual(len(containers), 1)
                container = containers[0]
                env_from = container.get("envFrom", [])
                secret_refs = [
                    entry["secretRef"]
                    for entry in env_from
                    if "secretRef" in entry
                ]
                self.assertIn(
                    {"name": "evalbench-caller-policy", "optional": True},
                    secret_refs,
                )
                env_names = {entry["name"] for entry in container.get("env", [])}
                self.assertNotIn("EVALBENCH_CALLER_CHECK", env_names)
                self.assertNotIn("EVALBENCH_ALLOWED_CALLERS", env_names)


if __name__ == "__main__":
    unittest.main()
