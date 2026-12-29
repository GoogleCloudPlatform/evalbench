"""Tests for the Status table and its worker-local cache."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

sys.path.append(str(Path(__file__).resolve().parents[2] / "viewer"))

import status_data


class StatusDataTest(unittest.TestCase):

    def setUp(self):
        self.results = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = self.results / "trends_cache.csv"
        self.addCleanup(status_data.invalidate)

    def _write(self, *runs):
        defaults = {
            "product": "tools", "dataset": "ds", "model_config.generator": "gemini_cli",
            "job_id": "001", "run_time": "2026-01-01", "trajectory": 75,
            "turn_count": 4, "executable": 80, "tokens": 30, "latency": 900,
        }
        pd.DataFrame([defaults | run for run in runs]).to_csv(self.path, index=False)

    def test_latest_non_null_metrics_per_dataset_ignore_malformed_rows(self):
        self._write(
            {"run_time": "2026-02-02", "trajectory": 82, "ai_score": 90},
            {"run_time": "2026-01-01", "trajectory": 75, "goal_completion": 60},
            {"run_time": "2026-03-03", "trajectory": 99, "job_id": " "},
            {"run_time": "bad date", "dataset": "invalid"},
            {"dataset": "other", "trajectory": 63},
            {"product": "unknown"},
        )

        rows = status_data.load_status(self.results)

        self.assertNotIn("unknown", rows["Product"].tolist())
        tools = rows[rows["Product"] == "tools"]
        self.assertEqual(["ds", "other"], tools["Dataset"].tolist())
        self.assertEqual([82, 63], tools["Trajectory Matcher"].tolist())
        self.assertEqual(60, tools.iloc[0]["Goal Completion"])
        self.assertEqual(90, tools.iloc[0]["AI Score"])

    def test_pending_ai_does_not_inherit_an_older_score(self):
        self._write(
            {"ai_score": 84, "goal_completion": 60},
            {"run_time": "2026-01-02", "ai_attempts": 0},
            {"dataset": "scored", "ai_attempts": 1, "ai_score": 0},
            {"dataset": "legacy", "ai_score": 77, "ai_attempts": 1},
            {"dataset": "legacy", "run_time": "2026-01-02"},
        )

        rows = status_data.load_status(self.results).set_index("Dataset")

        self.assertTrue(pd.isna(rows.loc["ds", "AI Score"]))
        self.assertEqual(60, rows.loc["ds", "Goal Completion"])
        self.assertEqual(0, rows.loc["scored", "AI Score"])
        self.assertEqual(77, rows.loc["legacy", "AI Score"])

    def test_legacy_columns_and_default_products(self):
        self.path.write_text(
            "product,run_time,trajectory,turn_count,executable,tokens,latency\n"
            "spanner,unknown,75,4,80,30,900\n"
        )

        rows = status_data.load_status(self.results).set_index("Product")

        self.assertEqual(
            ["alloydb", "bigtable", "datastream", "dms", "memorystore", "spanner"],
            rows.index.tolist(),
        )
        self.assertEqual("N/A", rows.loc["spanner", "Dataset"])
        self.assertEqual("unknown", rows.loc["spanner", "model_config.generator"])
        self.assertEqual(75, rows.loc["spanner", "Trajectory Matcher"])
        self.assertTrue(pd.isna(rows.loc["alloydb", "Trajectory Matcher"]))
        self.assertTrue(pd.isna(rows.loc["spanner", "Goal Completion"]))

    def test_agent_tabs_share_one_read_but_not_mutable_results(self):
        self._write(
            {"model_config.generator": "gemini_cli", "trajectory": 10},
            {"model_config.generator": "claude_code", "trajectory": 20},
            {"model_config.generator": "codex_cli", "trajectory": 30},
            {"model_config.generator": "agy_cli", "trajectory": 40},
            {"model_config.generator": "codex_cli", "product": "dms", "trajectory": 50},
        )

        with patch.object(pd, "read_csv", wraps=pd.read_csv) as read:
            first = status_data.load_status(self.results)
            first["Trajectory Matcher"] = 0
            for agent, expected in (
                ("Gemini", [50, 10]), ("Claude", [20]), ("Codex", [50, 30]),
                ("Antigravity", [40]),
            ):
                with self.subTest(agent=agent):
                    groups = status_data.load_status(self.results)
                    rows = status_data.for_agent(groups, agent)
                    self.assertEqual(expected, rows["Trajectory Matcher"].dropna().tolist())
        read.assert_called_once()

    def test_mtime_and_size_changes_reload_the_csv(self):
        self._write({"trajectory": 10})
        os.utime(self.path, (100, 100))
        status_data.load_status(self.results)

        self._write({"trajectory": 20})
        os.utime(self.path, (101, 101))
        rewritten = status_data.load_status(self.results)
        self._write({"trajectory": 20}, {"dataset": "other", "trajectory": 30})
        os.utime(self.path, (101, 101))
        appended = status_data.load_status(self.results)

        self.assertEqual([20], rewritten["Trajectory Matcher"].dropna().tolist())
        self.assertEqual([20, 30], appended["Trajectory Matcher"].dropna().tolist())

    def test_equal_metadata_in_different_results_directories_does_not_share_data(self):
        self._write({"trajectory": 10})
        other = self.results / "other"
        other.mkdir()
        first_path = other / self.path.name
        self.path.rename(first_path)
        self._write({"trajectory": 20})
        os.utime(first_path, (100, 100))
        os.utime(self.path, (100, 100))

        first = status_data.load_status(other)
        second = status_data.load_status(self.results)

        self.assertEqual([10], first["Trajectory Matcher"].dropna().tolist())
        self.assertEqual([20], second["Trajectory Matcher"].dropna().tolist())

    def test_other_worker_refresh_reloads_equal_metadata_once(self):
        self._write({"trajectory": 10})
        os.utime(self.path, (100, 100))
        with patch("status_data.time.time", return_value=1000.0):
            status_data.load_status(self.results)

        # The browser clicked Refresh on a different worker. This worker
        # still holds the old summary under the same path, size and mtime.
        self._write({"trajectory": 20})
        os.utime(self.path, (100, 100))
        with patch.object(pd, "read_csv", wraps=pd.read_csv) as read:
            for refreshed_at in (1000.5, 0.0, 1000.5):
                rows = status_data.load_status(self.results, refreshed_at=refreshed_at)
                self.assertEqual([20], rows["Trajectory Matcher"].dropna().tolist())
        read.assert_called_once()

    def test_invalid_browser_refresh_times_do_not_force_repeated_reads(self):
        self._write({"trajectory": 10})
        with (
            patch("status_data.time.time", return_value=1000.0),
            patch.object(pd, "read_csv", wraps=pd.read_csv) as read,
        ):
            status_data.load_status(self.results)
            for stamp in (1001.0, float("inf"), float("-inf"), float("nan"), "bad", None):
                with self.subTest(stamp=stamp):
                    rows = status_data.load_status(self.results, refreshed_at=stamp)
                    self.assertEqual([10], rows["Trajectory Matcher"].dropna().tolist())
        read.assert_called_once()

    def test_transient_read_error_does_not_cache_placeholder_rows(self):
        self._write({})
        with self.assertLogs(level="ERROR"), patch.object(
            pd, "read_csv", side_effect=OSError("temporarily unreadable")
        ):
            failed = status_data.load_status(self.results)
        retried = status_data.load_status(self.results)

        self.assertIn("alloydb", failed["Product"].tolist())
        self.assertNotIn("tools", failed["Product"].tolist())
        self.assertIn("tools", retried["Product"].tolist())

    def test_deleted_csv_does_not_return_old_results(self):
        self._write({})
        status_data.load_status(self.results)
        self.path.unlink()

        with self.assertRaises(FileNotFoundError):
            status_data.load_status(self.results)


if __name__ == "__main__":
    unittest.main()
