"""The viewer must distinguish a pending AI result from a scored zero."""

from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

# The core unit test environment does not install Mesop.
sys.modules.setdefault("mesop", MagicMock())
sys.path.append(str(Path(__file__).resolve().parents[2] / "viewer"))

import main
import trends


class JobAiResultTest(unittest.TestCase):

    def setUp(self):
        self.results = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.job = self.results / "001"
        self.job.mkdir()
        self.cache = self.results / "trends_cache.csv"

    def test_sidecar_score_is_visible_before_publication_without_reading_history(self):
        summary = "General Score: 0\nNo goals met."
        (self.job / "ai_summary.txt").write_text(summary)
        self.cache.write_text("job_id,ai_score,ai_attempts\n001,,0\n")
        with patch.object(pd, "read_csv") as read:
            self.assertEqual((summary, 0.0), main._job_ai_result(self.results, "001"))
        read.assert_not_called()

    def test_pending_and_scored_jobs_keep_their_distinct_ids(self):
        self.cache.write_text("job_id,ai_score,ai_attempts\n001,,0\n1,0,1\n")
        self.assertEqual(("", None), main._job_ai_result(self.results, "001"))
        self.assertEqual(("", 0.0), main._job_ai_result(self.results, "1"))

    def test_legacy_zero_needs_confirmation_and_old_summaries_remain_readable(self):
        (self.job / "ai_summary.txt").write_text("Error: no results")
        (self.results / "d").mkdir()
        (self.results / "d" / "ai_summary.txt").write_text("Trimmed durable text")
        self.cache.write_text(
            "job_id,ai_score,ai_summary\n"
            "001,0,Error during summarization: unavailable\n"
            "na,0,N/A\n"
            "b,0,**General Score: 0**\n"
            "c,79,Older summary\n"
            "d,81,\n"
        )
        self.assertEqual(("", None), main._job_ai_result(self.results, "001"))
        self.assertEqual(("", None), main._job_ai_result(self.results, "na"))
        self.assertEqual(("**General Score: 0**", 0.0), main._job_ai_result(self.results, "b"))
        self.assertEqual(("Older summary", 79.0), main._job_ai_result(self.results, "c"))
        self.assertEqual(("Trimmed durable text", 81.0), main._job_ai_result(self.results, "d"))

    def test_non_numeric_cache_score_and_blank_attempts_do_not_produce_zero(self):
        self.cache.write_text("job_id,ai_score,ai_attempts\n001,bad,1\n002,0,\n")
        self.assertEqual(("", None), main._job_ai_result(self.results, "001"))
        self.assertEqual(("", None), main._job_ai_result(self.results, "002"))


class AiChartTest(unittest.TestCase):

    def test_only_the_ai_series_excludes_unavailable_scores(self):
        runs = pd.DataFrame({
            "job_id": ["pending", "zero", "legacy", "ambiguous", "str_zero", "over"],
            "ai_score": [None, 0, "78", 0, "0", 120],
            "ai_attempts": [0, 1, None, "", 0, 1],
        })
        scored = trends._scored_runs(runs)
        self.assertEqual(["zero", "legacy", "str_zero"], scored["job_id"].tolist())
        self.assertEqual([0.0, 78.0, 0.0], scored["ai_score"].tolist())
        self.assertEqual(6, len(runs))

    def test_unscored_cache_has_no_points(self):
        self.assertTrue(trends._scored_runs(pd.DataFrame({"ai_score": [None, 0]})).empty)
        self.assertTrue(trends._scored_runs(pd.DataFrame({"job_id": ["a"]})).empty)

    def test_trends_component_omits_only_empty_ai_chart(self):
        results = Path(self.enterContext(tempfile.TemporaryDirectory()))
        pd.DataFrame([{
            "run_time": "2026-12-22 04:00:00",
            "requester": "ci",
            "product": "spanner",
            "dataset": "daily.json",
            "model_config.generator": "gemini_cli",
            "latency": 1200.0,
            "tokens": 500.0,
            "trajectory": 80.0,
            "job_id": "001",
            "ai_score": None,
            "ai_attempts": 0,
        }]).to_csv(results / "trends_cache.csv", index=False)

        fake_state = MagicMock(
            trends_requester_filter="ci",
            trends_agent_tab="Gemini",
            trends_product_filter="",
            open_dropdown="",
        )
        fake_me = MagicMock()
        fake_me.state.return_value = fake_state
        with (
            patch.object(trends, "get_results_dir", return_value=str(results)),
            patch.object(trends, "me", fake_me),
        ):
            trends.trends_component()

        texts = [call.args[0] for call in fake_me.text.call_args_list if call.args]
        self.assertIn("No AI scores available for these runs.", texts)
        # Latency, Token Consumption, and Trajectory Score still render.
        self.assertEqual(3, fake_me.html.call_count)
