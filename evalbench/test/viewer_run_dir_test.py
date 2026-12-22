"""Tests for the run directory names that the viewer gets from the browser."""

import os
import sys
import tempfile
import unittest
from unittest.mock import patch

# Add viewer directory and root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../viewer")))
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

import ai_comparer
import run_index


class RunDirTestCase(unittest.TestCase):

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.results = os.path.join(temp_dir.name, "results")
        self.run_dir = os.path.join(self.results, "run-1")
        self.outside = os.path.join(temp_dir.name, "outside")
        os.makedirs(self.run_dir)
        os.makedirs(self.outside)


class RunCountTest(RunDirTestCase):

    def setUp(self):
        super().setUp()
        self.addCleanup(run_index.invalidate)
        self.enterContext(patch.object(run_index, "CACHE_TTL_SECONDS", 60))

    def test_cached_count_does_not_scan_on_a_miss_or_hit(self):
        with patch.object(os, "scandir", autospec=True, side_effect=os.scandir) as scan:
            cold = run_index.cached_run_count(self.results)
            listing = run_index.list_run_directories(self.results)
            listing.clear()
            warm = run_index.cached_run_count(self.results)
            other = run_index.cached_run_count(self.outside)
            run_index.invalidate()
            cleared = run_index.cached_run_count(self.results)

        scan.assert_called_once_with(self.results)
        self.assertIsNone(cold)
        self.assertEqual(1, warm)
        self.assertIsNone(other)
        self.assertIsNone(cleared)

    def test_refresh_replaces_the_listing_and_excludes_files_and_symlinks(self):
        run_index.list_run_directories(self.results)
        os.mkdir(os.path.join(self.results, "run-2"))
        os.symlink(self.outside, os.path.join(self.results, "link"))
        with open(os.path.join(self.results, "report.csv"), "w"):
            pass

        count = run_index.refresh_run_count(self.results)

        self.assertEqual(2, count)
        self.assertEqual(2, run_index.cached_run_count(self.results))
        self.assertCountEqual(
            ["run-1", "run-2"], run_index.list_run_directories(self.results)
        )

    def test_zero_is_a_valid_count_but_not_cached_when_ttl_is_disabled(self):
        with patch.object(run_index, "CACHE_TTL_SECONDS", 0):
            self.assertEqual(0, run_index.refresh_run_count(self.outside))
            self.assertIsNone(run_index.cached_run_count(self.outside))

    def test_failed_scan_does_not_present_an_expired_listing_as_current(self):
        run_index.list_run_directories(self.results)
        with patch.object(run_index, "CACHE_TTL_SECONDS", 0), self.assertLogs(
            level="ERROR"
        ), patch.object(os, "scandir", autospec=True, side_effect=OSError("unreadable")):
            count = run_index.refresh_run_count(self.results)
            cached = run_index.cached_run_count(self.results)
            fallback = run_index.list_run_directories(self.results)

        self.assertIsNone(count)
        self.assertIsNone(cached)
        self.assertEqual(["run-1"], fallback)

    def test_missing_directory_is_not_cached_as_empty(self):
        missing = os.path.join(self.results, "missing")
        with self.assertLogs(level="ERROR"):
            count = run_index.refresh_run_count(missing)

        self.assertIsNone(count)
        self.assertEqual([], run_index.list_run_directories(missing))
        self.assertIsNone(run_index.cached_run_count(missing))


class ResolveRunDirTest(RunDirTestCase):

    def test_direct_link_finds_a_run_created_after_the_listing_without_a_scan(self):
        self.addCleanup(run_index.invalidate)
        run_index.list_run_directories(self.results)
        os.mkdir(os.path.join(self.results, "new-run"))

        with patch.object(os, "scandir", autospec=True) as scan:
            found = run_index.is_run_directory(self.results, "new-run")

        self.assertTrue(found)
        scan.assert_not_called()

    def test_direct_link_requires_an_existing_directory_not_a_symlink(self):
        os.symlink(self.run_dir, os.path.join(self.results, "inside"))
        os.symlink(self.outside, os.path.join(self.results, "outside"))
        with open(os.path.join(self.results, "report.csv"), "w"):
            pass

        self.assertFalse(run_index.is_run_directory(self.results, "inside"))
        self.assertFalse(run_index.is_run_directory(self.results, "outside"))
        self.assertFalse(run_index.is_run_directory(self.results, "report.csv"))
        self.assertFalse(run_index.is_run_directory(self.results, "missing"))

    def test_accepts_a_run_directory(self):
        self.assertEqual(
            run_index.resolve_run_dir(self.results, "run-1"), self.run_dir)

    def test_rejects_names_that_are_not_one_path_component(self):
        names = [
            "", ".", "..", "../outside", "run-1/../../outside", "run-1/",
            "/", self.outside, "run-1\x00", None, 5, ["run-1"],
        ]
        for name in names:
            self.assertIsNone(
                run_index.resolve_run_dir(self.results, name), repr(name))
            self.assertFalse(run_index.is_run_directory(self.results, name), repr(name))

    def test_rejects_a_symlink_that_leaves_the_results_directory(self):
        os.symlink(self.outside, os.path.join(self.results, "link"))

        self.assertIsNone(run_index.resolve_run_dir(self.results, "link"))


class CompareEvalsRunIdTest(RunDirTestCase):

    def _compare(self, id1, id2):
        with patch.dict(os.environ, {"RESULTS_DIR": self.results}):
            with patch.object(
                ai_comparer.pd, "read_csv", side_effect=RuntimeError("stop")
            ) as read_csv:
                return ai_comparer.compare_evals(id1, id2), read_csv

    def test_rejects_a_directory_outside_the_results_directory(self):
        for bad_id in (self.outside, "../outside", ".."):
            for ids in ((bad_id, "run-1"), ("run-1", bad_id)):
                result, read_csv = self._compare(*ids)

                self.assertEqual(result, "Error: Invalid evaluation run ID.")
                read_csv.assert_not_called()

    def test_reads_a_run_directory(self):
        result, read_csv = self._compare("run-1", "run-1")

        self.assertIn("Error during comparison", result)
        read_csv.assert_called_once_with(
            os.path.join(self.run_dir, "evals.csv"))


if __name__ == "__main__":
    unittest.main()
