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

        rows = status_data.load_status(self.results, "Gemini")

        self.assertNotIn("unknown", rows["Product"].tolist())
        tools = rows[rows["Product"] == "tools"]
        self.assertEqual(["ds", "other"], tools["Dataset"].tolist())
        self.assertEqual([82, 63], tools["Trajectory Matcher"].tolist())
        self.assertEqual(60, tools.iloc[0]["Goal Completion"])
        self.assertEqual(90, tools.iloc[0]["AI Score"])

    def test_legacy_columns_and_default_products(self):
        self.path.write_text(
            "product,run_time,trajectory,turn_count,executable,tokens,latency\n"
            "spanner,unknown,75,4,80,30,900\n"
        )

        rows = status_data.load_status(self.results, "Claude").set_index("Product")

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

        with patch.object(pd, "read_csv", autospec=True, side_effect=pd.read_csv) as read:
            gemini = status_data.load_status(self.results, "Gemini")
            claude = status_data.load_status(self.results, "Claude")
            codex = status_data.load_status(self.results, "Codex")
            codex["Trajectory Matcher"] = 0
            agy = status_data.load_status(self.results, "Antigravity")
            codex = status_data.load_status(self.results, "Codex")

        read.assert_called_once()
        self.assertEqual([50, 10], gemini["Trajectory Matcher"].dropna().tolist())
        self.assertEqual([20], claude["Trajectory Matcher"].dropna().tolist())
        self.assertEqual([50, 30], codex["Trajectory Matcher"].tolist())
        self.assertEqual([40], agy["Trajectory Matcher"].tolist())

    def test_mtime_and_size_changes_reload_the_csv(self):
        self._write({"trajectory": 10})
        os.utime(self.path, (100, 100))
        status_data.load_status(self.results, "Gemini")

        self._write({"trajectory": 20})
        os.utime(self.path, (101, 101))
        rewritten = status_data.load_status(self.results, "Gemini")
        self._write({"trajectory": 20}, {"dataset": "other", "trajectory": 30})
        os.utime(self.path, (101, 101))
        appended = status_data.load_status(self.results, "Gemini")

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

        first = status_data.load_status(other, "Gemini")
        second = status_data.load_status(self.results, "Gemini")

        self.assertEqual([10], first["Trajectory Matcher"].dropna().tolist())
        self.assertEqual([20], second["Trajectory Matcher"].dropna().tolist())

    def test_refresh_forces_a_read_even_with_unchanged_metadata(self):
        self._write({})
        status_data.load_status(self.results, "Gemini")

        with patch.object(pd, "read_csv", autospec=True, side_effect=pd.read_csv) as read:
            status_data.invalidate()
            status_data.load_status(self.results, "Gemini")

        read.assert_called_once()

    def test_transient_read_error_does_not_cache_placeholder_rows(self):
        self._write({})
        with self.assertLogs(level="ERROR"), patch.object(
            pd, "read_csv", autospec=True, side_effect=OSError("temporarily unreadable")
        ):
            failed = status_data.load_status(self.results, "Gemini")
        retried = status_data.load_status(self.results, "Gemini")

        self.assertIn("alloydb", failed["Product"].tolist())
        self.assertNotIn("tools", failed["Product"].tolist())
        self.assertIn("tools", retried["Product"].tolist())

    def test_deleted_csv_does_not_return_old_results(self):
        self._write({})
        status_data.load_status(self.results, "Gemini")
        self.path.unlink()

        with self.assertRaises(FileNotFoundError):
            status_data.load_status(self.results, "Gemini")


if __name__ == "__main__":
    unittest.main()
