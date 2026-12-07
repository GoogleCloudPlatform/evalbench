"""Tests for uploading a containerized case's sandbox to GCS from the pod."""

import contextlib
import io
import logging
import os
import shutil
import tempfile
import unittest
import unittest.mock
import zipfile

from container import case_runner
from container.backend import RESULT_BEGIN, RESULT_END, extract_result_payload
from container.spec import EvalCaseSpec


class _FakeBlob:
    def __init__(self, bucket, name):
        self._bucket, self.name = bucket, name

    def upload_from_filename(self, path, timeout=None):
        self._bucket.timeouts.append(timeout)
        if self._bucket.fail:
            raise RuntimeError("gcs down")
        with open(path, "rb") as f:
            self._bucket.uploads[self.name] = f.read()


class _FakeBucket:
    def __init__(self, name="bkt", fail=False):
        self.name, self.fail, self.uploads, self.timeouts = name, fail, {}, []

    def blob(self, name):
        return _FakeBlob(self, name)


def _spec(case_id="cuj-01", job_id="job-1"):
    return EvalCaseSpec(
        case_id=case_id,
        job_id=job_id,
        run_time_iso="2026-09-10T12:00:00",
        scenario={"id": case_id, "starting_prompt": "hi"},
        config={},
    )


class _SandboxTestBase(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fake_home = os.path.join(self.tmp, "fake_home")
        os.makedirs(os.path.join(self.fake_home, "work"))
        with open(os.path.join(self.fake_home, "work", "out.sql"), "w") as f:
            f.write("select 1;")
        self.bucket = _FakeBucket()

    @staticmethod
    def _config(**gcs):
        return {"reporting": {"gcs_artifacts": {"bucket": "bkt", **gcs}}}


class TestPublishSandbox(_SandboxTestBase):
    def _publish(self, config, rows, *, case_id="cuj-01", fake_home=None,
                 bucket=None):
        target = bucket or self.bucket
        return case_runner._publish_sandbox(
            config,
            _spec(case_id=case_id),
            self.fake_home if fake_home is None else fake_home,
            rows,
            bucket_factory=lambda name: target,
        )

    def test_uploads_under_gcs_reporter_layout_with_bounded_timeout(self):
        sparse = os.path.join(self.fake_home, "huge.sparse")
        with open(sparse, "wb") as f:
            f.truncate(case_runner._MAX_SANDBOX_ARCHIVE_BYTES + 1024)
        rows = [{"eval_id": "cuj-01", "fake_home": self.fake_home}]
        uri = self._publish(self._config(), rows)
        self.assertEqual(uri, "gs://bkt/results/job-1/cuj-01.zip")
        self.assertIn("results/job-1/cuj-01.zip", self.bucket.uploads)
        with zipfile.ZipFile(
            io.BytesIO(self.bucket.uploads["results/job-1/cuj-01.zip"])
        ) as zf:
            self.assertEqual(zf.namelist(), ["work/out.sql"])
        self.assertEqual(rows[0]["artifact_uri"], uri)
        self.assertIsNone(rows[0]["fake_home"])
        self.assertEqual(
            self.bucket.timeouts, [case_runner._SANDBOX_UPLOAD_TIMEOUT_SECONDS]
        )

    def test_custom_prefix_and_multi_trial_case_id(self):
        uri = self._publish(
            self._config(path_prefix="/hillclimb/"), [],
            case_id="cuj-01_trial_2",
        )
        self.assertEqual(uri, "gs://bkt/hillclimb/job-1/cuj-01_trial_2.zip")

    def test_skips_when_disabled_delegated_or_missing_bucket(self):
        for cfg in (
            {},
            {"reporting": None},
            self._config(delegated=True),
            {"reporting": {"gcs_artifacts": {"bucket": "   "}}},
        ):
            rows = [{"eval_id": "cuj-01", "fake_home": self.fake_home}]
            self.assertIsNone(self._publish(cfg, rows))
            self.assertIsNone(rows[0]["fake_home"])
            self.assertNotIn("artifact_uri", rows[0])
        self.assertEqual(self.bucket.uploads, {})

    def test_skips_missing_or_symlinked_sandbox(self):
        factory_calls = []

        def spy_factory(name):
            factory_calls.append(name)
            return self.bucket

        link = os.path.join(self.tmp, "link_home")
        os.symlink(self.fake_home, link)
        for bad_path in (link, link + "/", link + "/."):
            self.assertIsNone(
                case_runner._publish_sandbox(
                    self._config(), _spec(), bad_path, [],
                    bucket_factory=spy_factory,
                )
            )
        shutil.rmtree(self.fake_home)
        self.assertIsNone(
            case_runner._publish_sandbox(
                self._config(), _spec(), self.fake_home, [],
                bucket_factory=spy_factory,
            )
        )
        self.assertEqual(factory_calls, [])
        self.assertEqual(self.bucket.uploads, {})

    def test_upload_or_client_failure_never_raises(self):
        rows = [{"eval_id": "cuj-01", "fake_home": self.fake_home}]
        self.assertIsNone(
            self._publish(self._config(), rows, bucket=_FakeBucket(fail=True))
        )
        self.assertIsNone(rows[0]["fake_home"])
        self.assertNotIn("artifact_uri", rows[0])

        def broken_client(name):
            raise RuntimeError("no credentials")

        self.assertIsNone(
            case_runner._publish_sandbox(
                self._config(), _spec(), self.fake_home, [],
                bucket_factory=broken_client,
            )
        )


class TestRunCaseSandboxUpload(_SandboxTestBase):
    """Real `run_case` + `EvalCaseSpec` plumbing with stubbed GCS client."""

    def _prepare(self, evaluate, case_id="cuj-01", generator_fake_home="default"):
        fake_home = (
            self.fake_home
            if generator_fake_home == "default"
            else generator_fake_home
        )

        class FakeEvaluator:
            def __init__(self, config):
                self.generator = unittest.mock.Mock(fake_home=fake_home)
                self.agent_version = "claude@2.1.0"

            def evaluate(self, items, job_id, run_time):
                return evaluate()

        spec = EvalCaseSpec.build(
            scenario={"id": case_id, "starting_prompt": "hi"},
            config=self._config(),
            job_id="job-1",
            run_time_iso="2026-09-10T12:00:00",
        )
        case_dir = spec.write_to_dir(os.path.join(self.tmp, f"case-{case_id}"))
        return FakeEvaluator, case_dir

    def _run_with(
        self, evaluate, *, case_id="cuj-01", generator_fake_home="default"
    ):
        fake_evaluator, case_dir = self._prepare(
            evaluate, case_id=case_id, generator_fake_home=generator_fake_home
        )
        with (
            unittest.mock.patch("evaluator.agentevaluator.AgentEvaluator", fake_evaluator),
            unittest.mock.patch("google.cloud.storage.Client") as client,
        ):
            client.return_value.bucket.return_value = self.bucket
            return case_runner.run_case(case_dir)

    def test_row_fake_home_fallback_uploads_when_generator_has_no_fake_home(self):
        payload = self._run_with(
            lambda: ([{"eval_id": "cuj-01", "fake_home": self.fake_home}], [{}]),
            generator_fake_home=None,
        )
        expected = "gs://bkt/results/job-1/cuj-01.zip"
        self.assertEqual(payload["artifact_uri"], expected)
        self.assertEqual(payload["agent_results"][0]["artifact_uri"], expected)
        self.assertIsNone(payload["agent_results"][0]["fake_home"])

    def test_scored_and_multi_trial_cases_carry_artifact_uri(self):
        payload = self._run_with(
            lambda: (
                [{"eval_id": "cuj-01_trial_1", "fake_home": self.fake_home}],
                [{"score": 1}],
            ),
            case_id="cuj-01_trial_1",
        )
        expected = "gs://bkt/results/job-1/cuj-01_trial_1.zip"
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["artifact_uri"], expected)
        self.assertEqual(payload["agent_results"][0]["artifact_uri"], expected)
        self.assertIsNone(payload["agent_results"][0]["fake_home"])
        self.assertEqual(payload["agent_version"], "claude@2.1.0")

    def test_zero_row_case_keeps_error_capture_and_ships_sandbox(self):
        def swallow_error():
            logging.error("scorer failed: missing rubric")
            return [], []

        payload = self._run_with(swallow_error)
        self.assertIn("produced no result row", payload["error"])
        self.assertIn("missing rubric", payload["error"])
        self.assertEqual(
            payload["artifact_uri"], "gs://bkt/results/job-1/cuj-01.zip"
        )
        self.assertEqual(payload["agent_version"], "claude@2.1.0")

    def test_crashed_case_ships_sandbox_and_keeps_agent_version(self):
        def explode():
            raise RuntimeError("agent blew up")

        payload = self._run_with(explode)
        self.assertIn("RuntimeError: agent blew up", payload["error"])
        self.assertEqual(
            payload["artifact_uri"], "gs://bkt/results/job-1/cuj-01.zip"
        )
        self.assertEqual(payload["agent_version"], "claude@2.1.0")

    def test_main_keeps_stdout_clean_during_sandbox_upload(self):
        fake_evaluator, case_dir = self._prepare(
            lambda: ([{"eval_id": "cuj-01", "fake_home": self.fake_home}], [{}]),
            case_id="cuj-01",
        )
        out, err = io.StringIO(), io.StringIO()
        root_logger = logging.getLogger()
        saved = (list(root_logger.handlers), root_logger.level)
        try:
            with (
                unittest.mock.patch.object(case_runner, "_install_sigterm_handler"),
                unittest.mock.patch("evaluator.agentevaluator.AgentEvaluator", fake_evaluator),
                unittest.mock.patch("google.cloud.storage.Client") as client,
                contextlib.redirect_stdout(out),
                contextlib.redirect_stderr(err),
            ):
                client.return_value.bucket.return_value = self.bucket
                rc = case_runner.main([f"--case_dir={case_dir}"])
        finally:
            root_logger.handlers[:] = saved[0]
            root_logger.setLevel(saved[1])

        self.assertEqual(rc, 0)
        stdout = out.getvalue().strip()
        self.assertTrue(stdout.startswith(RESULT_BEGIN))
        self.assertTrue(stdout.endswith(RESULT_END))
        self.assertEqual(
            extract_result_payload(stdout)["artifact_uri"],
            "gs://bkt/results/job-1/cuj-01.zip",
        )
        self.assertIn("Uploaded", err.getvalue())


if __name__ == "__main__":
    unittest.main()
