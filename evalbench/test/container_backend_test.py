"""Tests for the container backend interface and its shared registry."""

import time
import unittest
import unittest.mock

from container.backend import (
    RESULT_BEGIN,
    RESULT_CHUNK,
    RESULT_END,
    CaseHandle,
    CaseResult,
    ContainerBackend,
    acquire_shared_backend,
    extract_result_payload,
    get_backend,
    release_shared_backend,
    reset_shared_backends,
    validate_result_payload,
)
from container.config import ContainerizationConfig, WorkerPool


class _ClosableBackend(ContainerBackend):
    """The smallest concrete backend: records whether it was closed."""

    def __init__(self, config):
        super().__init__(config)
        self.closed = False

    def submit(self, spec, pool, deadline_seconds):
        raise NotImplementedError

    def wait(self, handle, timeout_seconds=None, cancel_event=None):
        raise NotImplementedError

    def cleanup(self, handle, succeeded):
        raise NotImplementedError

    def close(self):
        self.closed = True


def _config(namespace="ns"):
    return ContainerizationConfig(
        enabled=True,
        image="img:latest",
        namespace=namespace,
        worker_pools=[WorkerPool(name="pool-a")],
    )


class TestCaseResult(unittest.TestCase):

    def test_from_payload_reads_every_field(self):
        result = CaseResult.from_payload("a", {
            "agent_results": [{"eval_id": "a"}],
            "scoring_results": [{"id": 1}],
            "agent_version": "claude@2.1.0",
            "artifact_uri": "gs://bkt/results/job-1/a.zip",
            "error": None,
        })
        self.assertTrue(result.ok)
        self.assertEqual(result.agent_results, [{"eval_id": "a"}])
        self.assertEqual(result.scoring_results, [{"id": 1}])
        self.assertEqual(result.agent_version, "claude@2.1.0")
        self.assertEqual(result.artifact_uri, "gs://bkt/results/job-1/a.zip")

    def test_from_payload_tolerates_missing_and_null_lists(self):
        result = CaseResult.from_payload("a", {"agent_results": None})
        self.assertEqual(result.agent_results, [])
        self.assertEqual(result.scoring_results, [])
        self.assertIsNone(result.agent_version)

    def test_a_reported_error_makes_the_result_not_ok(self):
        result = CaseResult.from_payload("a", {"error": "boom"})
        self.assertFalse(result.ok)
        self.assertEqual(result.error, "boom")


class TestCaseHandle(unittest.TestCase):

    def test_records_when_it_was_submitted_and_starts_not_abandoned(self):
        before = time.monotonic()
        handle = CaseHandle(case_id="a", pool="p", name="job-a")
        self.assertGreaterEqual(handle.submitted_at, before)
        self.assertFalse(handle.abandoned)
        self.assertIsNone(handle.config)

    def test_the_runs_config_is_not_in_its_repr(self):
        # A config is large; it must not flood log lines that print handles.
        handle = CaseHandle(case_id="a", pool="p", name="job-a", config=_config())
        self.assertNotIn("worker_pools", repr(handle))


class TestGetBackend(unittest.TestCase):

    def test_an_unknown_backend_is_a_clear_error(self):
        cfg = _config()
        cfg.backend = "nomad"
        with self.assertRaisesRegex(ValueError, "Supported: gke"):
            get_backend(cfg)


class TestBackendContextManager(unittest.TestCase):

    def test_closes_on_exit(self):
        with _ClosableBackend(_config()) as backend:
            self.assertFalse(backend.closed)
        self.assertTrue(backend.closed)


class TestExtractResultPayload(unittest.TestCase):

    def test_extracts_payload_between_sentinels(self):
        logs = (
            "some harness noise\n"
            f"{RESULT_BEGIN}\n"
            '{"case_id": "a", "agent_results": [1]}\n'
            f"{RESULT_END}\n"
            "trailing noise\n"
        )
        self.assertEqual(
            extract_result_payload(logs),
            {"case_id": "a", "agent_results": [1]},
        )

    def test_returns_none_without_markers(self):
        self.assertIsNone(extract_result_payload("just logs"))

    def test_returns_none_on_truncated_output(self):
        self.assertIsNone(extract_result_payload(f"{RESULT_BEGIN}\n{{\"a\": 1}}"))

    def test_returns_none_on_invalid_json(self):
        self.assertIsNone(
            extract_result_payload(f"{RESULT_BEGIN}\nnot json\n{RESULT_END}"))

    def test_returns_none_for_json_that_is_not_an_object(self):
        # A result is always an object; anything else is not one.
        for body in ("[]", '"x"', "1", "null"):
            self.assertIsNone(
                extract_result_payload(f"{RESULT_BEGIN}\n{body}\n{RESULT_END}"),
                body)

    def test_uses_the_last_payload_when_the_marker_repeats(self):
        logs = (
            f"{RESULT_BEGIN}\n{{\"case_id\": \"first\"}}\n{RESULT_END}\n"
            f"{RESULT_BEGIN}\n{{\"case_id\": \"second\"}}\n{RESULT_END}\n"
        )
        self.assertEqual(extract_result_payload(logs)["case_id"], "second")

    def test_rejects_markers_embedded_inline_within_other_log_text(self):
        inline = f"agent printed {RESULT_BEGIN}{{\"case_id\": \"a\"}}{RESULT_END}"
        self.assertIsNone(extract_result_payload(inline))
        mixed = (
            f"prefix {RESULT_BEGIN}\n"
            '{"case_id": "a", "agent_results": []}\n'
            f"{RESULT_END}\n"
        )
        self.assertIsNone(extract_result_payload(mixed))

    def test_handles_crlf_and_ignores_earlier_unclosed_begin_marker(self):
        logs = (
            f"{RESULT_BEGIN}\r\n"
            "corrupted earlier output\r\n"
            f"{RESULT_BEGIN}\r\n"
            '{"case_id": "real", "agent_results": []}\r\n'
            f"{RESULT_END}\r\n"
        )
        self.assertEqual(
            extract_result_payload(logs),
            {"case_id": "real", "agent_results": []},
        )

    def test_extracts_chunked_payload_with_interleaved_stderr_lines(self):
        # Reproduces Kubernetes CRI stdout/stderr merging when a stderr
        # traceback drains right as `_emit()` writes the result to stdout.
        logs = (
            "google.api_core.exceptions.Forbidden: 403 POST ...\n"
            f"{RESULT_BEGIN}\n"
            "    ]\n"
            "  }\n"
            "}\n"
            ": ('Request failed with status code', 403)\n"
            f'{RESULT_CHUNK}{{"case_id": "a", '
            "\n"
            "WARNING late stderr line between chunks\n"
            f'{RESULT_CHUNK}"agent_results": [{{"eval_id": "a"}}], '
            "\n"
            f'stderr mentioning {RESULT_CHUNK}inline should be ignored\n'
            f'{RESULT_CHUNK}"error": null}}\n'
            "trailing stderr before end marker\n"
            f"{RESULT_END}\n"
        )
        self.assertEqual(
            extract_result_payload(logs),
            {
                "case_id": "a",
                "agent_results": [{"eval_id": "a"}],
                "error": None,
            },
        )

    def test_legacy_unchunked_payload_survives_interleaved_stderr_lines(self):
        logs = (
            f"{RESULT_BEGIN}\n"
            "    ]\n"
            "  }\n"
            "}\n"
            ": ('Request failed with status code', 403)\n"
            '{"case_id": "legacy", "agent_results": [], "error": null}\n'
            '{"code": 403, "status": "PERMISSION_DENIED"}\n'
            f"{RESULT_END}\n"
        )
        self.assertEqual(
            extract_result_payload(logs),
            {"case_id": "legacy", "agent_results": [], "error": None},
        )

    def test_chunked_invalid_or_non_object_json_returns_none(self):
        for body in ('{"truncated":', "[]", '"str"', "42", "null"):
            logs = f"{RESULT_BEGIN}\n{RESULT_CHUNK}{body}\n{RESULT_END}\n"
            self.assertIsNone(extract_result_payload(logs), body)

    def test_validate_result_payload_rejects_empty_or_mismatched_payloads(self):
        self.assertIsNotNone(validate_result_payload({}, "a"))
        self.assertIsNotNone(
            validate_result_payload(
                {"case_id": "other", "agent_results": []}, "a"))
        self.assertIsNotNone(
            validate_result_payload({"agent_results": "bad"}, "a"))
        self.assertIsNotNone(
            validate_result_payload(
                {"agent_results": [], "scoring_results": {}}, "a"))
        self.assertIsNotNone(
            validate_result_payload({"error": 123}, "a"))
        for bad_uri in (
            123,
            "",
            "   ",
            "javascript:alert(1)",
            "http://evil.example/x.zip",
            "file:///etc/passwd",
            "gs://bkt/",
            "gs://./x.zip",
            "gs://../x.zip",
            "gs://bkt/a/../b.zip",
            "gs://bkt/a b.zip",
        ):
            self.assertIsNotNone(
                validate_result_payload(
                    {"agent_results": [], "artifact_uri": bad_uri}, "a"),
                bad_uri,
            )
            self.assertIsNotNone(
                validate_result_payload(
                    {"agent_results": [{"eval_id": "a", "artifact_uri": bad_uri}]},
                    "a",
                ),
                bad_uri,
            )
        self.assertIsNone(
            validate_result_payload(
                {
                    "case_id": "a",
                    "agent_results": [
                        {"eval_id": "a", "artifact_uri": "gs://bkt/results/j/a.zip"}
                    ],
                    "artifact_uri": "gs://bkt/results/j/a.zip",
                },
                "a",
            )
        )
        self.assertIsNone(validate_result_payload({"error": "boom"}, "a"))


class TestSharedBackend(unittest.TestCase):
    """One API client per (backend, namespace), not one per eval session."""

    def setUp(self):
        reset_shared_backends()
        self.addCleanup(reset_shared_backends)
        self.created = []

        def fake_get_backend(config):
            backend = _ClosableBackend(config)
            self.created.append(backend)
            return backend

        patcher = unittest.mock.patch(
            "container.backend.get_backend", side_effect=fake_get_backend)
        patcher.start()
        self.addCleanup(patcher.stop)

    def test_reuses_one_backend_across_sessions(self):
        cfg = _config()
        first = acquire_shared_backend(cfg)
        second = acquire_shared_backend(cfg)
        self.assertIs(first, second)
        self.assertEqual(len(self.created), 1)

    def test_separate_namespaces_get_separate_backends(self):
        first = acquire_shared_backend(_config("ns-1"))
        second = acquire_shared_backend(_config("ns-2"))
        self.assertIsNot(first, second)
        self.assertEqual(len(self.created), 2)

    def test_closes_only_after_the_last_release(self):
        cfg = _config()
        backend = acquire_shared_backend(cfg)
        acquire_shared_backend(cfg)

        release_shared_backend(backend)
        # A session finishing must not pull the client out from under the
        # sessions still polling their Jobs.
        self.assertFalse(backend.closed)

        release_shared_backend(backend)
        self.assertTrue(backend.closed)

    def test_reacquire_after_full_release_builds_a_new_backend(self):
        cfg = _config()
        first = acquire_shared_backend(cfg)
        release_shared_backend(first)
        second = acquire_shared_backend(cfg)
        self.assertIsNot(first, second)

    def test_releasing_an_unshared_backend_is_a_noop(self):
        # Injected test doubles never entered the registry; releasing one must
        # not close it or raise.
        standalone = _ClosableBackend(_config())
        release_shared_backend(standalone)
        self.assertFalse(standalone.closed)


if __name__ == "__main__":
    unittest.main()
