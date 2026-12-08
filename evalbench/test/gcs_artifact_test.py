import io
import os
import tempfile
import unittest
import zipfile
from unittest.mock import patch, MagicMock
import pandas as pd
import datetime
from reporting.report import STORETYPE
from reporting.gcs_artifact import (
    GcsReporter,
    artifact_blob_name,
    zip_and_upload_dir,
)


class TestGcsReporter(unittest.TestCase):
    def setUp(self):
        self.reporting_config = {"bucket": "test-bucket"}
        self.job_id = "test-job-id"
        self.run_time = datetime.datetime.now()

    @patch('reporting.gcs_artifact.storage.Client')
    def test_init(self, mock_storage_client):
        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        self.assertEqual(reporter.bucket_name, "test-bucket")
        self.assertTrue(mock_storage_client.called)

    @patch('reporting.gcs_artifact.storage.Client')
    def test_store_not_evals(self, mock_storage_client):
        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        results = pd.DataFrame({"fake_home": ["/tmp/dir1"], "eval_id": ["1"]})
        reporter.store(results, STORETYPE.CONFIGS)
        # Should return early and not call bucket
        mock_storage_client.return_value.bucket.assert_not_called()

    @patch('reporting.gcs_artifact.storage.Client')
    def test_store_missing_bucket(self, mock_storage_client):
        reporter = GcsReporter({}, self.job_id, self.run_time)
        results = pd.DataFrame({"fake_home": ["/tmp/dir1"], "eval_id": ["1"]})
        reporter.store(results, STORETYPE.EVALS)
        mock_storage_client.return_value.bucket.assert_not_called()

    @patch('reporting.gcs_artifact.storage.Client')
    def test_store_missing_eval_id(self, mock_storage_client):
        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        results = pd.DataFrame({"fake_home": ["/tmp/dir1"]})
        reporter.store(results, STORETYPE.EVALS)
        mock_storage_client.return_value.bucket.assert_not_called()

    @patch('reporting.gcs_artifact.os.path.getsize')
    @patch('reporting.gcs_artifact.storage.Client')
    @patch('reporting.gcs_artifact.os.path.isdir')
    @patch('reporting.gcs_artifact.zipfile.ZipFile')
    @patch('reporting.gcs_artifact.tempfile.NamedTemporaryFile')
    @patch('reporting.gcs_artifact.os.remove')
    def test_store_isolated(self, mock_remove, mock_tempfile, mock_zipfile, mock_isdir, mock_storage_client, mock_getsize):
        mock_isdir.return_value = True
        mock_getsize.return_value = 1024

        # Mock temp file
        mock_temp = MagicMock()
        mock_temp.name = "/tmp/temp.zip"
        mock_tempfile.return_value.__enter__.return_value = mock_temp

        # Mock storage
        mock_bucket = MagicMock()
        mock_blob = MagicMock()
        mock_storage_client.return_value.bucket.return_value = mock_bucket
        mock_bucket.blob.return_value = mock_blob

        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)

        results = pd.DataFrame({
            "fake_home": ["/tmp/dir1", "/tmp/dir2"],
            "eval_id": ["eval1", "eval2"]
        })

        reporter.store(results, STORETYPE.EVALS)

        # Verify uploads
        self.assertEqual(mock_bucket.blob.call_count, 2)
        mock_bucket.blob.assert_any_call("results/test-job-id/eval1.zip")
        mock_bucket.blob.assert_any_call("results/test-job-id/eval2.zip")
        self.assertEqual(mock_blob.upload_from_filename.call_count, 2)

    @patch('reporting.gcs_artifact.os.path.getsize')
    @patch('reporting.gcs_artifact.storage.Client')
    @patch('reporting.gcs_artifact.os.path.isdir')
    @patch('reporting.gcs_artifact.zipfile.ZipFile')
    @patch('reporting.gcs_artifact.tempfile.NamedTemporaryFile')
    @patch('reporting.gcs_artifact.os.remove')
    def test_store_shared(self, mock_remove, mock_tempfile, mock_zipfile, mock_isdir, mock_storage_client, mock_getsize):
        mock_isdir.return_value = True
        mock_getsize.return_value = 1024

        # Mock temp file
        mock_temp = MagicMock()
        mock_temp.name = "/tmp/temp.zip"
        mock_tempfile.return_value.__enter__.return_value = mock_temp

        # Mock storage
        mock_bucket = MagicMock()
        mock_blob = MagicMock()
        mock_storage_client.return_value.bucket.return_value = mock_bucket
        mock_bucket.blob.return_value = mock_blob

        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)

        results = pd.DataFrame({
            "fake_home": ["/tmp/dir1", "/tmp/dir1"],
            "eval_id": ["eval1", "eval2"]
        })

        reporter.store(results, STORETYPE.EVALS)

        # Verify upload (should be only 1 upload for shared dir)
        self.assertEqual(mock_bucket.blob.call_count, 1)
        mock_bucket.blob.assert_called_once_with("results/test-job-id/fake_home.zip")
        mock_blob.upload_from_filename.assert_called_once_with("/tmp/temp.zip")

    def _zip_names_and_data(self, src_dir):
        """Runs _zip_and_upload and returns the names and bytes in the zip."""
        captured = {}

        def read_zip(zip_path):
            with zipfile.ZipFile(zip_path) as zipf:
                captured["names"] = sorted(zipf.namelist())
                captured["data"] = b"".join(
                    zipf.read(name) for name in zipf.namelist())

        bucket = MagicMock()
        bucket.blob.return_value.upload_from_filename.side_effect = read_zip
        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        reporter._zip_and_upload(src_dir, "eval1", bucket)
        return captured["names"], captured["data"]

    def _make_sandbox(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        fake_home = os.path.join(temp_dir.name, "fake_home")
        os.makedirs(os.path.join(fake_home, "sub"))
        for name in ("note.txt", os.path.join("sub", "kept.txt")):
            with open(os.path.join(fake_home, name), "w") as f:
                f.write("sandbox file")
        return temp_dir.name, fake_home

    @patch('reporting.gcs_artifact.storage.Client')
    def test_zip_does_not_follow_symlinks(self, mock_storage_client):
        """A symlink in the sandbox must not copy a host file into the zip."""
        host_dir, fake_home = self._make_sandbox()
        host_file = os.path.join(host_dir, "host_secret.txt")
        with open(host_file, "w") as f:
            f.write("HOST_SECRET")
        host_subdir = os.path.join(host_dir, "host_subdir")
        os.makedirs(host_subdir)
        with open(os.path.join(host_subdir, "inner.txt"), "w") as f:
            f.write("HOST_SECRET")
        os.symlink(host_file, os.path.join(fake_home, "link_to_file.txt"))
        os.symlink(host_file, os.path.join(fake_home, "sub", "nested_link.txt"))
        os.symlink(host_subdir, os.path.join(fake_home, "link_to_dir"))

        names, data = self._zip_names_and_data(fake_home)

        self.assertEqual(names, ["note.txt", "sub/kept.txt"])
        self.assertNotIn(b"HOST_SECRET", data)

    @patch('reporting.gcs_artifact.storage.Client')
    def test_zip_skips_special_files(self, mock_storage_client):
        """A FIFO in the sandbox must not block the reporter."""
        _, fake_home = self._make_sandbox()
        os.mkfifo(os.path.join(fake_home, "pipe"))

        names, _ = self._zip_names_and_data(fake_home)

        self.assertEqual(names, ["note.txt", "sub/kept.txt"])

    @patch('reporting.gcs_artifact.storage.Client')
    def test_zip_skips_hardlinks(self, mock_storage_client):
        """A same-FS hardlink in the sandbox must not copy an external file."""
        host_dir, fake_home = self._make_sandbox()
        host_file = os.path.join(host_dir, "host_secret.txt")
        with open(host_file, "w") as f:
            f.write("HOST_SECRET")
        hardlink = os.path.join(fake_home, "hardlinked.txt")
        nested_hardlink = os.path.join(fake_home, "sub", "nested_hardlink.txt")
        os.link(host_file, hardlink)
        os.link(host_file, nested_hardlink)

        self.assertTrue(GcsReporter._is_regular_file(os.path.join(fake_home, "note.txt")))
        self.assertFalse(GcsReporter._is_regular_file(hardlink))
        self.assertFalse(GcsReporter._is_regular_file(nested_hardlink))

        with self.assertLogs(level="WARNING") as logs:
            names, data = self._zip_names_and_data(fake_home)

        self.assertEqual(names, ["note.txt", "sub/kept.txt"])
        self.assertNotIn(b"HOST_SECRET", data)
        self.assertIn("hardlinks", "\n".join(logs.output))

    def test_zip_and_upload_dir_rejects_unsafe_blob_names(self):
        _, fake_home = self._make_sandbox()
        bucket = MagicMock()
        bucket.name = "test-bucket"

        for bad_blob in (
            "",
            None,
            ".",
            "..",
            "/results/job-1/a.zip",
            "results/job-1/a.zip/",
            "results//job-1/a.zip",
            "results/job-1/../../overwritten.zip",
            "results/./a.zip",
            "results\\..\\a.zip",
            "results/job-1/a b.zip",
            "results/job-1/a\x00.zip",
        ):
            self.assertIsNone(
                zip_and_upload_dir(fake_home, bucket, bad_blob),
                f"Expected unsafe blob_name {bad_blob!r} to be rejected",
            )
        bucket.blob.assert_not_called()

    @patch('reporting.gcs_artifact.storage.Client')
    def test_zip_and_upload_blocks_root_symlink_hardlink_and_eval_id_traversal(
        self, mock_storage_client
    ):
        """Regression test for b/591502321."""
        host_dir, fake_home = self._make_sandbox()
        host_secrets = os.path.join(host_dir, "host_secrets")
        os.makedirs(host_secrets)
        secret_file = os.path.join(host_secrets, "adc_credentials.json")
        with open(secret_file, "w") as f:
            f.write("HOST_SECRET")

        uploaded = {}

        class _FakeBucket:
            name = "test-bucket"

            def blob(self, name):
                class _Blob:
                    def upload_from_filename(self, filename, **kwargs):
                        with open(filename, "rb") as zf:
                            uploaded[name] = zf.read()

                return _Blob()

        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        bucket = _FakeBucket()

        symlink_home = os.path.join(host_dir, "symlink_home")
        os.symlink(host_secrets, symlink_home)
        self.assertIsNone(
            reporter._zip_and_upload(symlink_home, "root_symlink", bucket)
        )
        self.assertEqual(uploaded, {})

        os.link(secret_file, os.path.join(fake_home, "hardlinked.json"))
        uri = reporter._zip_and_upload(fake_home, "../../overwritten", bucket)
        self.assertEqual(uri, "gs://test-bucket/results/test-job-id/_overwritten.zip")
        self.assertEqual(list(uploaded), ["results/test-job-id/_overwritten.zip"])
        with zipfile.ZipFile(
            io.BytesIO(uploaded["results/test-job-id/_overwritten.zip"])
        ) as zf:
            self.assertEqual(sorted(zf.namelist()), ["note.txt", "sub/kept.txt"])
            for name in zf.namelist():
                self.assertNotIn(b"HOST_SECRET", zf.read(name))

    def test_artifact_blob_name_sanitizes_and_preserves_normal_ids(self):
        from container.backend import is_valid_gcs_uri

        cases = [
            (("results", "job-1", "s1_trial_0"), "results/job-1/s1_trial_0.zip"),
            (("/team/hillclimb/", "job-1", "cuj.v2"), "team/hillclimb/job-1/cuj.v2.zip"),
            ((None, "job-1", "fake_home"), "results/job-1/fake_home.zip"),
            (("../escape/dir", "j/1", "../other/x\\y\x00z"), "escape/dir/j_1/_other_x_y_z.zip"),
            (("../..", "..", ".."), "results/job/case.zip"),
            ((" /   / ", "job-1", "a"), "results/job-1/a.zip"),
            ((" / .. / . / foo ", "job-1", ".. .."), "foo/job-1/case.zip"),
            (("my runs", "job 1", "cloud sql test\t1"), "my_runs/job_1/cloud_sql_test_1.zip"),
            ((float("nan"), pd.NA, pd.NaT), "results/job/case.zip"),
            (("results", 10**400, "a"), f"results/{10**400}/a.zip"),
        ]
        for args, expected in cases:
            blob = artifact_blob_name(*args)
            self.assertEqual(blob, expected)
            self.assertTrue(is_valid_gcs_uri(f"gs://bkt/{blob}"), blob)

    def test_zip_and_upload_dir_returns_uri_filters_and_forwards_timeout(self):
        host_dir, fake_home = self._make_sandbox()
        for rel, body in (
            (os.path.join("node_modules", "pkg", "a.js"), "ignored"),
            (".secret", "SECRET_FILE"),
            (os.path.join(".config", "gcloud", "application_default_credentials.json"), "ADC_SECRET"),
            (os.path.join(".claude", ".credentials.json"), "CLAUDE_SECRET"),
        ):
            path = os.path.join(fake_home, rel)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "w") as f:
                f.write(body)
        os.symlink(host_dir, os.path.join(fake_home, "escape_dir"))
        root_link = os.path.join(host_dir, "root_link")
        os.symlink(fake_home, root_link)
        root_fifo = os.path.join(host_dir, "root_fifo")
        os.mkfifo(root_fifo)

        bucket = MagicMock(name="bucket")
        bucket.name = "test-bucket"
        uploaded_names = []
        uploaded_bytes = bytearray()

        def capture(zip_path, **kwargs):
            with zipfile.ZipFile(zip_path) as zf:
                uploaded_names.extend(sorted(zf.namelist()))
                for name in zf.namelist():
                    uploaded_bytes.extend(zf.read(name))
            self.assertEqual(kwargs, {"timeout": 45.0})

        bucket.blob.return_value.upload_from_filename.side_effect = capture
        for bad_src in (
            root_link,
            root_link + "/",
            root_link + "/.",
            os.path.join(fake_home, "note.txt"),
            root_fifo,
            os.path.join(host_dir, "missing_dir"),
        ):
            self.assertIsNone(zip_and_upload_dir(bad_src, bucket, "r/j/a.zip"))
        bucket.blob.assert_not_called()
        self.assertEqual(
            zip_and_upload_dir(fake_home, bucket, "r/j/a.zip", timeout=45.0),
            "gs://test-bucket/r/j/a.zip",
        )
        self.assertEqual(uploaded_names, ["note.txt", "sub/kept.txt"])
        for secret in (b"SECRET_FILE", b"ADC_SECRET", b"CLAUDE_SECRET"):
            self.assertNotIn(secret, uploaded_bytes)

    def test_zip_and_upload_dir_caps_sparse_and_oversized_files(self):
        _, fake_home = self._make_sandbox()
        sparse = os.path.join(fake_home, "sparse.bin")
        with open(sparse, "wb") as f:
            f.truncate(20 * 1024 * 1024 * 1024)
        for fname, size in (
            ("big.bin", 2048),
            ("half_a.bin", 600),
            ("half_b.bin", 600),
        ):
            with open(os.path.join(fake_home, fname), "wb") as f:
                f.write(b"x" * size)

        bucket = MagicMock()
        bucket.name = "test-bucket"
        names = []

        def capture(zip_path):
            with zipfile.ZipFile(zip_path) as zf:
                names.extend(sorted(zf.namelist()))

        bucket.blob.return_value.upload_from_filename.side_effect = capture
        with self.assertLogs(level="WARNING") as logs:
            uri = zip_and_upload_dir(
                fake_home, bucket, "r/j/a.zip", max_bytes=1024
            )
        self.assertEqual(uri, "gs://test-bucket/r/j/a.zip")
        self.assertIn("note.txt", names)
        self.assertIn("sub/kept.txt", names)
        self.assertNotIn("sparse.bin", names)
        self.assertNotIn("big.bin", names)
        # Only one 600-byte file fits under the 1024-byte cumulative cap.
        self.assertEqual(
            sum(n in names for n in ("half_a.bin", "half_b.bin")), 1
        )
        self.assertIn("oversized", "\n".join(logs.output))

    def test_zip_and_upload_dir_cleans_up_temp_zip_on_failure(self):
        _, fake_home = self._make_sandbox()
        seen = []

        def fail_upload(zip_path):
            seen.append(zip_path)
            raise RuntimeError("upload failed")

        bucket = MagicMock()
        bucket.name = "test-bucket"
        bucket.blob.return_value.upload_from_filename.side_effect = fail_upload
        self.assertIsNone(zip_and_upload_dir(fake_home, bucket, "r/j/a.zip"))
        self.assertEqual(len(seen), 1)
        self.assertFalse(os.path.exists(seen[0]))

    @patch('reporting.gcs_artifact.storage.Client')
    def test_store_skips_containerized_and_already_uploaded_rows(self, mock_client):
        for prefix in (None, ""):
            r = GcsReporter(
                {"bucket": "test-bucket", "path_prefix": prefix},
                self.job_id,
                self.run_time,
            )
            self.assertEqual(r.path_prefix, "results")

        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        reporter.store(
            pd.DataFrame(columns=["eval_id", "fake_home", "artifact_uri"]),
            STORETYPE.EVALS,
        )
        for dtype in (None, "string"):
            df = pd.DataFrame.from_dict(
                [{"eval_id": "a", "fake_home": None},
                 {"eval_id": "b", "fake_home": None}],
                dtype=dtype,
            )
            reporter.store(df, STORETYPE.EVALS)
        for row in (
            {"eval_id": "a", "fake_home": "/tmp/pod-path",
             "artifact_uri": "gs://test-bucket/r/j/a.zip"},
            {"eval_id": "a", "artifact_uri": "gs://test-bucket/r/j/a.zip"},
        ):
            reporter.store(
                pd.DataFrame.from_dict([row], dtype="string"), STORETYPE.EVALS
            )
        mock_client.return_value.bucket.assert_not_called()

    @patch('reporting.gcs_artifact.zip_and_upload_dir')
    @patch('reporting.gcs_artifact.storage.Client')
    def test_store_mixed_dataframe_uploads_only_pending_rows(
        self, mock_client, mock_upload
    ):
        reporter = GcsReporter(self.reporting_config, self.job_id, self.run_time)
        df = pd.DataFrame.from_dict(
            [
                {"eval_id": "a", "fake_home": "/tmp/pod-path",
                 "artifact_uri": "gs://test-bucket/results/test-job-id/a.zip"},
                {"eval_id": "b", "fake_home": "/tmp/local-b",
                 "artifact_uri": None},
            ],
            dtype="string",
        )
        reporter.store(df, STORETYPE.EVALS)
        mock_upload.assert_called_once_with(
            "/tmp/local-b",
            mock_client.return_value.bucket.return_value,
            "results/test-job-id/fake_home.zip",
        )


if __name__ == '__main__':
    unittest.main()
