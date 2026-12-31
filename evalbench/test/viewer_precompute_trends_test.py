"""Tests for the viewer's trends precompute.

The precompute runs against a results directory that grew past 20k run
directories in production, where a pass that held everything in memory and only
wrote at the end was killed before it ever finished. These tests pin the
properties that keep that from recurring: work happens in bounded batches, each
batch is durably checkpointed, and a kill part way through loses only the batch
in flight.
"""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import pandas as pd

# Add viewer directory and root to sys.path
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../../viewer")))
sys.path.append(os.path.abspath(os.path.join(os.path.dirname(__file__), "../..")))

from viewer import precompute_trends


def _row(job_id, product="prod", requester="req", dataset="ds.json"):
    """A process_directory return value, with the fields precompute reads."""
    return {
        "run_time": "2026-08-05 00:00:00",
        "requester": requester,
        "product": product,
        "dataset": dataset,
        "model_config.generator": "gen",
        "latency": 1.0,
        "tokens": 2.0,
        "trajectory": 3.0,
        "executable": 4.0,
        "turn_count": 5.0,
        "exact_match": 6.0,
        "llmrater": 7.0,
        "goal_completion": 8.0,
        "job_id": job_id,
        "ai_score": 9.0,
        "ai_summary": "summary",
    }


class PrecomputeTrendsTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.results_dir = self.temp_dir.name

        self.enterContext(patch('precompute_lease.GUARD_SECONDS', 0))
        patcher = patch.object(
            precompute_trends, "get_results_dir", return_value=self.results_dir
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_runs(self, count, prefix="run"):
        job_ids = [f"{prefix}-{i}" for i in range(count)]
        for job_id in job_ids:
            os.makedirs(os.path.join(self.results_dir, job_id))
        return job_ids

    def _path(self, name):
        return os.path.join(self.results_dir, name)

    def _cache(self):
        return pd.read_csv(self._path("trends_cache.csv"))

    def _processed(self):
        with open(self._path("processed_dirs.json")) as f:
            return json.load(f)

    def _filters(self):
        with open(self._path("filters_cache.json")) as f:
            return json.load(f)

    def test_all_runs_land_in_the_cache_across_batches(self):
        job_ids = self._make_runs(7)
        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ):
            precompute_trends.precompute()

        self.assertCountEqual(job_ids, self._cache()["job_id"].tolist())
        self.assertCountEqual(job_ids, self._processed())

    def test_each_batch_is_checkpointed_before_the_next_one_starts(self):
        """A pass killed mid-way must leave the completed batches on disk."""
        self._make_runs(6)
        seen_at_batch_boundary = []

        def record_then_process(directory, _):
            # Sampled on entry to each unit of work, so it reflects what a kill
            # arriving at that moment would have left behind.
            if os.path.exists(self._path("processed_dirs.json")):
                seen_at_batch_boundary.append(len(self._processed()))
            else:
                seen_at_batch_boundary.append(0)
            return _row(directory)

        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "process_directory", side_effect=record_then_process
        ):
            precompute_trends.precompute()

        # Nothing checkpointed during batch 1, then 2 and 4 rows before the
        # second and third batches: progress is durable as it goes.
        self.assertEqual([0, 0, 2, 2, 4, 4], seen_at_batch_boundary)

    def test_a_killed_pass_resumes_from_the_last_checkpoint(self):
        self._make_runs(6)
        boom = RuntimeError("SIGKILL stand-in")

        calls = []

        def fail_in_third_batch(directory, _):
            calls.append(directory)
            if len(calls) > 4:
                raise boom
            return _row(directory)

        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "process_directory", side_effect=fail_in_third_batch
        ):
            # process_directory raising is caught per directory, so the pass
            # itself completes; the two failed runs stay unprocessed.
            precompute_trends.precompute()

        self.assertEqual(4, len(self._cache()))
        self.assertEqual(4, len(self._processed()))

        # The next pass picks up exactly what was left.
        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ):
            precompute_trends.precompute()

        self.assertEqual(6, len(self._cache()))
        self.assertEqual(6, len(self._processed()))
        self.assertEqual(6, self._cache()["job_id"].nunique())

    def test_appending_never_reads_the_existing_rows_back(self):
        """The cache is 57MB in production; loading it per batch is what this avoids."""
        self._make_runs(4)
        full_reads = []
        real_read_csv = pd.read_csv

        def spy(path, *args, **kwargs):
            if str(path).endswith("trends_cache.csv"):
                # nrows=0 reads the header only; usecols reads one column.
                if kwargs.get("nrows") != 0 and "usecols" not in kwargs:
                    full_reads.append(path)
            return real_read_csv(path, *args, **kwargs)

        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ), patch.object(precompute_trends.pd, "read_csv", side_effect=spy):
            precompute_trends.precompute()

        self.assertEqual([], full_reads)

    def test_a_run_still_in_flight_is_left_for_a_later_pass(self):
        self._make_runs(2, prefix="done")
        self._make_runs(1, prefix="running")

        def skip_running(directory, _):
            return None if directory.startswith("running") else _row(directory)

        with patch.object(
            precompute_trends, "process_directory", side_effect=skip_running
        ):
            precompute_trends.precompute()

        self.assertCountEqual(["done-0", "done-1"], self._processed())
        self.assertNotIn("running-0", self._processed())

    def test_one_unreadable_run_does_not_cost_the_rest_of_its_batch(self):
        self._make_runs(4)

        def fail_on_one(directory, _):
            if directory == "run-2":
                raise OSError("transient FUSE error")
            return _row(directory)

        with patch.object(precompute_trends, "BATCH_SIZE", 4), patch.object(
            precompute_trends, "process_directory", side_effect=fail_on_one
        ):
            precompute_trends.precompute()

        self.assertCountEqual(
            ["run-0", "run-1", "run-3"], self._cache()["job_id"].tolist()
        )
        self.assertNotIn("run-2", self._processed())

    def test_filter_values_accumulate_across_passes(self):
        self._make_runs(1, prefix="first")
        with patch.object(
            precompute_trends,
            "process_directory",
            side_effect=lambda d, _: _row(d, product="A", requester="ann", dataset="a.json"),
        ):
            precompute_trends.precompute()

        self._make_runs(1, prefix="second")
        with patch.object(
            precompute_trends,
            "process_directory",
            side_effect=lambda d, _: _row(d, product="B", requester="bob", dataset="b.json"),
        ):
            precompute_trends.precompute()

        filters = self._filters()
        self.assertEqual(["A", "B"], filters["products"])
        self.assertEqual(["ann", "bob"], filters["requesters"])
        self.assertEqual(["a.json", "b.json"], filters["datasets"])
        self.assertCountEqual(["first-0", "second-0"], filters["eval_ids"])

    def test_filters_are_only_rewritten_when_they_change(self):
        """Most batches add no new product or requester; rewriting is pure churn."""
        self._make_runs(6)
        writes = []
        real_write_json = precompute_trends._write_json

        def spy(path, data):
            if str(path).endswith("filters_cache.json"):
                writes.append(path)
            return real_write_json(path, data)

        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ), patch.object(precompute_trends, "_write_json", side_effect=spy):
            precompute_trends.precompute()

        # Three batches, but every run carries the same product/requester/dataset,
        # so only the first batch changes anything.
        self.assertEqual(1, len(writes))

    def test_unknown_filter_values_are_not_offered_as_choices(self):
        self._make_runs(1)
        with patch.object(
            precompute_trends,
            "process_directory",
            side_effect=lambda d, _: _row(
                d, product="unknown", requester="unknown", dataset="unknown"
            ),
        ):
            precompute_trends.precompute()

        filters = self._filters()
        self.assertEqual([], filters["products"])
        self.assertEqual([], filters["requesters"])
        self.assertEqual([], filters["datasets"])

    def test_a_run_already_in_the_cache_is_not_appended_twice(self):
        """processed_dirs.json can be cleared on its own from the viewer."""
        self._make_runs(2)
        with patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ):
            precompute_trends.precompute()
            os.remove(self._path("processed_dirs.json"))
            precompute_trends.precompute()

        self.assertEqual(2, len(self._cache()))

    def test_no_new_directories_writes_nothing(self):
        self._make_runs(1)
        with patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ):
            precompute_trends.precompute()

        before = os.path.getmtime(self._path("trends_cache.csv"))
        with patch.object(
            precompute_trends, "process_directory", side_effect=AssertionError
        ):
            precompute_trends.precompute()

        self.assertEqual(before, os.path.getmtime(self._path("trends_cache.csv")))

    def test_a_truncated_cache_is_started_over_rather_than_appended_to(self):
        self._make_runs(1)
        open(self._path("trends_cache.csv"), "w").close()

        with patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ):
            precompute_trends.precompute()

        self.assertEqual(["run-0"], self._cache()["job_id"].tolist())

    def test_a_changed_row_schema_rewrites_the_cache_under_one_header(self):
        self._make_runs(1, prefix="old")
        with patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _row(d)
        ):
            precompute_trends.precompute()

        def with_new_field(directory, _):
            row = _row(directory)
            row["new_metric"] = 1.0
            return row

        self._make_runs(1, prefix="new")
        with patch.object(
            precompute_trends, "process_directory", side_effect=with_new_field
        ):
            precompute_trends.precompute()

        cache = self._cache()
        self.assertCountEqual(["old-0", "new-0"], cache["job_id"].tolist())
        self.assertIn("new_metric", cache.columns)


class ProcessDirectoryTest(unittest.TestCase):
    """The per-run read, which is where the memory was actually spent."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.results_dir = self.temp_dir.name
        self.run_dir = os.path.join(self.results_dir, "run-0")
        os.makedirs(self.run_dir)

        # The summarizer makes a live model call per run; irrelevant here.
        patcher = patch.dict(
            sys.modules, {"summarizer": unittest.mock.MagicMock()}
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self._write("configs.csv", pd.DataFrame([
            {"config": "experiment_config.product_name", "value": "Cloud SQL"},
            {"config": "experiment_config.dataset_config", "value": "datasets/x/y.json"},
            {"config": "model_config.generator", "value": "gemini"},
        ]))

    def _write(self, name, df):
        df.to_csv(os.path.join(self.run_dir, name), index=False)

    def _write_summary(self, include_goal_completion):
        rows = [{
            "metric_name": "end_to_end_latency",
            "metric_score": 1.5,
            "correct_results_count": 0,
            "total_results_count": 0,
            "run_time": "2026-08-05T00:00:00",
        }]
        if include_goal_completion:
            rows.append({
                "metric_name": "goal_completion",
                "metric_score": 0,
                "correct_results_count": 3,
                "total_results_count": 4,
                "run_time": "2026-08-05T00:00:00",
            })
        self._write("summary.csv", pd.DataFrame(rows))

    def test_reads_the_metrics_a_run_reports(self):
        self._write_summary(include_goal_completion=True)

        res = precompute_trends.process_directory("run-0", self.results_dir)

        self.assertEqual("Cloud SQL", res["product"])
        self.assertEqual("y.json", res["dataset"])
        self.assertEqual("gemini", res["model_config.generator"])
        self.assertEqual(1.5, res["latency"])
        self.assertEqual(75.0, res["goal_completion"])

    def test_goal_completion_falls_back_to_scores_without_reading_the_log_blobs(self):
        """scores.csv rows carry comparison_logs far larger than the scores."""
        self._write_summary(include_goal_completion=False)
        self._write("scores.csv", pd.DataFrame([
            {"comparator": "goal_completion", "score": 100.0,
             "comparison_logs": "x" * 100_000},
            {"comparator": "goal_completion", "score": 0.0,
             "comparison_logs": "x" * 100_000},
        ]))

        read_columns = []
        real_read_csv = pd.read_csv

        def spy(path, *args, **kwargs):
            if str(path).endswith("scores.csv") and kwargs.get("nrows") != 0:
                read_columns.append(kwargs.get("usecols"))
            return real_read_csv(path, *args, **kwargs)

        with patch.object(precompute_trends.pd, "read_csv", side_effect=spy):
            res = precompute_trends.process_directory("run-0", self.results_dir)

        self.assertEqual(50.0, res["goal_completion"])
        self.assertEqual([["comparator", "score"]], read_columns)

    def test_goal_completion_fallback_counts_the_weakest_trial(self):
        """Matches the analyzer: each prompt counts its weakest trial."""
        self._write_summary(include_goal_completion=False)
        self._write("scores.csv", pd.DataFrame([
            {"comparator": "goal_completion", "prompt_id": "p1", "score": 100.0},
            {"comparator": "goal_completion", "prompt_id": "p1", "score": 50.0},
            {"comparator": "goal_completion", "prompt_id": "p2", "score": 100.0},
            {"comparator": "goal_completion", "prompt_id": "p2", "score": 100.0},
        ]))

        res = precompute_trends.process_directory("run-0", self.results_dir)

        self.assertEqual(75.0, res["goal_completion"])

    def test_goal_completion_fallback_counts_bad_scores_as_0(self):
        """Matches the dashboard and the analyzer: a missing or non-numeric
        score counts as 0 and does not abort the fallback."""
        self._write_summary(include_goal_completion=False)
        self._write("scores.csv", pd.DataFrame([
            {"comparator": "goal_completion", "score": "100"},
            {"comparator": "goal_completion", "score": None},
            {"comparator": "goal_completion", "score": "N/A"},
            {"comparator": "goal_completion", "score": "50"},
        ]))

        res = precompute_trends.process_directory("run-0", self.results_dir)

        self.assertEqual(37.5, res["goal_completion"])

    def test_a_scores_file_without_the_expected_columns_is_left_alone(self):
        self._write_summary(include_goal_completion=False)
        self._write("scores.csv", pd.DataFrame([{"something_else": 1}]))

        res = precompute_trends.process_directory("run-0", self.results_dir)

        self.assertEqual(0.0, res["goal_completion"])

    def test_a_run_without_a_summary_is_skipped(self):
        self.assertIsNone(
            precompute_trends.process_directory("run-0", self.results_dir)
        )


class CacheCorruptionRecoveryTest(unittest.TestCase):
    """Tests for torn-write recovery and malformed-row filtering."""

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.results_dir = self.temp_dir.name

        self.enterContext(patch('precompute_lease.GUARD_SECONDS', 0))
        patcher = patch.object(
            precompute_trends, "get_results_dir", return_value=self.results_dir
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _path(self, name):
        return os.path.join(self.results_dir, name)

    def test_torn_multiline_summary_at_eof_is_truncated_before_next_append(self):
        """A killed write mid-quote must not fuse into the next batch's rows."""
        for jid in ["run-0", "run-1", "run-2"]:
            os.makedirs(os.path.join(self.results_dir, jid))

        cache_file = self._path("trends_cache.csv")
        r0 = _row("run-0")
        r0["ai_summary"] = "General Score: 90\n### **Summary of Performance**\nGood."
        r1 = _row("run-1")
        r1["ai_summary"] = (
            "General Score: 80\n\n### **Summary of Performance**\n"
            "The agent demonstrated strong problem-solving, resulting in a score.\n"
            "### **Key Successes**\n* Goal Completion (100%)"
        )
        pd.DataFrame([r0, r1]).to_csv(cache_file, index=False)

        # Simulate a SIGKILL mid-flush inside run-1's quoted multiline summary
        # (leaving an unclosed quote and no trailing newline), before
        # processed_dirs.json recorded run-1.
        with open(cache_file, "rb") as f:
            raw = f.read()
        cut = raw.index(b"The agent demonstrated") + 10
        with open(cache_file, "wb") as f:
            f.write(raw[:cut])
        with open(self._path("processed_dirs.json"), "w") as f:
            json.dump(["run-0"], f)

        def make_row(d, _):
            r = _row(d)
            r["ai_summary"] = (
                "General Score: 85\n\n### **Summary of Performance**\n"
                "Line one, with commas, inside summary.\n"
                "### **Key Failures**\n* None"
            )
            return r

        with patch.object(
            precompute_trends, "process_directory", side_effect=make_row
        ):
            precompute_trends.precompute()

        df = pd.read_csv(cache_file)
        self.assertCountEqual(["run-0", "run-1", "run-2"], df["job_id"].tolist())
        # Every run_time in the resulting cache must parse as a valid timestamp.
        parsed_times = pd.to_datetime(df["run_time"], format="mixed", errors="raise")
        self.assertEqual(3, len(parsed_times))

    def test_filter_valid_cache_rows_drops_spilled_markdown_lines(self):
        df = pd.DataFrame([
            _row("run-0"),
            {
                "run_time": "### **Summary of Performance**",
                "requester": None,
                "product": None,
                "job_id": None,
            },
            {
                "run_time": "The agent demonstrated strong problem-solving",
                "requester": " despite a flaw",
                "product": " resulting in a zero score",
                "job_id": float("nan"),
            },
            {
                **_row("run-1"),
                "run_time": "unknown",
            },
        ])
        filtered = precompute_trends.filter_valid_cache_rows(df)
        self.assertEqual(["run-0", "run-1"], filtered["job_id"].tolist())

    def test_trim_stale_summaries_purges_malformed_rows(self):
        cache_file = self._path("trends_cache.csv")
        r0 = _row("run-0")
        pd.DataFrame([r0]).to_csv(cache_file, index=False)
        with open(cache_file, "a") as f:
            f.write("### **Summary of Performance**\n")
            f.write("The agent demonstrated, a flaw, resulting in zero\n")

        precompute_trends._trim_stale_summaries(self.results_dir, cache_file)

        df = pd.read_csv(cache_file)
        self.assertEqual(["run-0"], df["job_id"].tolist())


class NewestFirstOrderingTest(unittest.TestCase):
    """A backlog must not hide runs that finished most recently.

    Run directories are UUIDs, so name order is random in time. After a cache
    reset, today's CI runs sat behind ~49k older runs.
    """

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.results_dir = self.temp_dir.name

        self.enterContext(patch('precompute_lease.GUARD_SECONDS', 0))
        patcher = patch.object(
            precompute_trends, "get_results_dir", return_value=self.results_dir
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def _make_run(self, name, mtime=None):
        run_dir = os.path.join(self.results_dir, name)
        os.makedirs(run_dir)
        if mtime is not None:
            summary = os.path.join(run_dir, "summary.csv")
            with open(summary, "w") as f:
                f.write("metric_name\n")
            os.utime(summary, (mtime, mtime))

    def test_orders_by_summary_mtime_descending(self):
        self._make_run("aaa-old", mtime=1_000)
        self._make_run("zzz-new", mtime=3_000)
        self._make_run("mmm-mid", mtime=2_000)

        ordered = precompute_trends.order_newest_first(
            self.results_dir, ["aaa-old", "mmm-mid", "zzz-new"]
        )

        self.assertEqual(["zzz-new", "mmm-mid", "aaa-old"], ordered)

    def test_runs_without_summary_sort_last(self):
        self._make_run("in-progress")
        self._make_run("done", mtime=1_000)

        ordered = precompute_trends.order_newest_first(
            self.results_dir, ["in-progress", "done"]
        )

        self.assertEqual(["done", "in-progress"], ordered)

    def test_reversed_names_are_still_processed_newest_first(self):
        # Name order is the opposite of completion order, as random UUIDs
        # often are; processing must follow completion order.
        for i in range(4):
            self._make_run(f"run-{i}", mtime=1_000 + i * 100)
        processed_in_order = []

        def record(directory, _):
            processed_in_order.append(directory)
            return _row(directory)

        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "MAX_WORKERS", 1
        ), patch.object(precompute_trends, "process_directory", side_effect=record):
            precompute_trends.precompute()

        self.assertEqual(["run-3", "run-2", "run-1", "run-0"], processed_in_order)


def _pending_row(job_id, run_time="2026-12-22 10:00:00", product="prod",
                 requester="req", dataset="ds.json"):
    row = _row(job_id, product=product, requester=requester, dataset=dataset)
    row.update({"run_time": run_time, "ai_score": "", "ai_summary": "", "ai_attempts": 0})
    return row


class ParseAiScoreTest(unittest.TestCase):

    def test_parses_first_line_variants_and_rejects_errors(self):
        cases = [
            ("General Score: 85\nBody", 85.0),
            ("General Score: 0\nAll failed", 0.0),
            ("**General Score: 0**\nBody", 0.0),
            ("**General Score:** 87.5%\nBody", 87.5),
            ("`General Score: 72/100`\nBody", 72.0),
            ("### General Score: 64\nBody", 64.0),
            ("Error: evals.csv not found", None),
            ("Error during summarization: General Score: 50", None),
            ("N/A", None),
            ("", None),
            (None, None),
            ("General Score: 101\nOut of range", None),
            ("General Score: -5\nNegative", None),
            ("Summary first\nGeneral Score: 80", None),
        ]
        for text, expected in cases:
            with self.subTest(text=text):
                self.assertEqual(expected, precompute_trends.parse_ai_score(text))


class MetricsFirstAndBackfillTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.results_dir = self.temp_dir.name
        self.enterContext(patch("precompute_lease.GUARD_SECONDS", 0))
        self.enterContext(
            patch.object(precompute_trends, "get_results_dir", return_value=self.results_dir)
        )

    def _path(self, *parts):
        return os.path.join(self.results_dir, *parts)

    def _make_runs(self, job_ids):
        for job_id in job_ids:
            os.makedirs(self._path(job_id), exist_ok=True)

    def _cache(self):
        return pd.read_csv(self._path("trends_cache.csv"), dtype={"job_id": str})

    def test_core_metrics_persist_before_ai_and_calls_stay_sequential(self):
        self._make_runs(["run-0", "run-1", "run-2"])
        seen_core_rows = []
        seen_timeouts = []
        active = 0
        max_active = 0

        def fake_summarize(run_dir, *, timeout_seconds=None):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            seen_timeouts.append(timeout_seconds)
            seen_core_rows.append(len(self._cache()))
            try:
                if os.path.basename(run_dir) == "run-1":
                    raise RuntimeError("transient model outage")
                return "General Score: 82\nGood run."
            finally:
                active -= 1

        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "AI_TIMEOUT_SECONDS", 42
        ), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _pending_row(d)
        ):
            precompute_trends.precompute()

        self.assertEqual([3, 3, 3], seen_core_rows)
        self.assertEqual([42, 42, 42], seen_timeouts)
        self.assertEqual(1, max_active)
        df = self._cache().set_index("job_id")
        self.assertEqual(82.0, df.loc["run-0", "ai_score"])
        self.assertEqual(82.0, df.loc["run-2", "ai_score"])
        self.assertTrue(pd.isna(df.loc["run-1", "ai_score"]))
        self.assertEqual(1, df.loc["run-1", "ai_attempts"])

    def test_real_zero_score_persists_and_is_never_retried(self):
        self._make_runs(["run-0"])
        calls = []

        def fake_summarize(run_dir, *, timeout_seconds=None):
            calls.append(os.path.basename(run_dir))
            return "General Score: 0\nNo criteria met."

        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _pending_row(d)
        ):
            precompute_trends.precompute()
            precompute_trends.precompute()

        self.assertEqual(["run-0"], calls)
        df = self._cache().set_index("job_id")
        self.assertEqual(0.0, df.loc["run-0", "ai_score"])
        self.assertEqual(1, df.loc["run-0", "ai_attempts"])
        self.assertIn("General Score: 0", precompute_trends.read_ai_summary(self.results_dir, "run-0"))

    def test_idle_passes_retry_failures_up_to_cap_without_writing_error_sidecars(self):
        self._make_runs(["run-0"])
        responses = iter([
            "Error: evals.csv not found",
            "Unformatted reply without score",
            RuntimeError("timeout"),
        ])
        calls = []

        def fake_summarize(run_dir, *, timeout_seconds=None):
            calls.append(os.path.basename(run_dir))
            outcome = next(responses)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "AI_MAX_ATTEMPTS", 3
        ), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _pending_row(d)
        ):
            for _ in range(4):
                precompute_trends.precompute()

        self.assertEqual(3, len(calls))
        df = self._cache().set_index("job_id")
        self.assertTrue(pd.isna(df.loc["run-0", "ai_score"]))
        self.assertEqual(3, df.loc["run-0", "ai_attempts"])
        self.assertFalse(os.path.exists(self._path("run-0", precompute_trends.AI_SUMMARY_FILENAME)))

    def test_kill_after_sidecar_reuses_summary_without_extra_model_call(self):
        self._make_runs(["run-0"])
        pd.DataFrame([_pending_row("run-0")]).to_csv(self._path("trends_cache.csv"), index=False)
        with open(self._path("processed_dirs.json"), "w") as f:
            json.dump(["run-0"], f)
        precompute_trends.write_ai_summary(self._path("run-0"), "General Score: 0\nSaved before kill.")
        with open(self._path("run-0", "ai_summary_attempts.json"), "w") as f:
            json.dump(1, f)

        fake_summarize = unittest.mock.MagicMock(side_effect=AssertionError("should not call model"))
        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}):
            precompute_trends.precompute()

        fake_summarize.assert_not_called()
        df = self._cache().set_index("job_id")
        self.assertEqual(0.0, df.loc["run-0", "ai_score"])
        self.assertEqual(1, df.loc["run-0", "ai_attempts"])
        self.assertFalse(os.path.exists(self._path("run-0", "ai_summary_attempts.json")))

    def test_repeated_kills_during_model_call_still_hit_attempt_cap(self):
        self._make_runs(["run-0"])
        pd.DataFrame([_pending_row("run-0")]).to_csv(self._path("trends_cache.csv"), index=False)
        with open(self._path("processed_dirs.json"), "w") as f:
            json.dump(["run-0"], f)

        calls = 0

        def kill_during_call(run_dir, *, timeout_seconds=None):
            nonlocal calls
            calls += 1
            raise BaseException("SIGKILL stand-in")

        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=kill_during_call)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "AI_MAX_ATTEMPTS", 2
        ):
            for _ in range(2):
                with self.assertRaises(BaseException):
                    precompute_trends.precompute()
            # Third pass sees the persisted budget is exhausted and merges without calling again.
            precompute_trends.precompute()

        self.assertEqual(2, calls)
        df = self._cache().set_index("job_id")
        self.assertEqual(2, df.loc["run-0", "ai_attempts"])
        self.assertTrue(pd.isna(df.loc["run-0", "ai_score"]))
        self.assertFalse(os.path.exists(self._path("run-0", "ai_summary_attempts.json")))

    def test_fair_backfill_serves_newest_and_oldest_without_starvation(self):
        initial = [f"run-{i:02d}" for i in range(10)]
        self._make_runs(initial)
        times = {f"run-{i:02d}": f"2026-12-{i + 1:02d} 00:00:00" for i in range(14)}
        batches_seen = []
        current_pass = []

        def fake_summarize(run_dir, *, timeout_seconds=None):
            current_pass.append(os.path.basename(run_dir))
            return "General Score: 90\nDone."

        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "AI_LIMIT", 4
        ), patch.object(
            precompute_trends,
            "process_directory",
            side_effect=lambda d, _: _pending_row(d, run_time=times[d]),
        ):
            precompute_trends.precompute()
            batches_seen.append(list(current_pass))
            current_pass.clear()

            # Fresh arrivals exceed capacity, yet the oldest pending run still advances.
            self._make_runs([f"run-{i:02d}" for i in range(10, 14)])
            precompute_trends.precompute()
            batches_seen.append(list(current_pass))

        self.assertEqual(["run-09", "run-08", "run-07", "run-00"], batches_seen[0])
        self.assertEqual(["run-13", "run-12", "run-11", "run-01"], batches_seen[1])

    def test_ai_limit_zero_skips_model_calls(self):
        self._make_runs(["run-0"])
        fake_summarize = unittest.mock.MagicMock(side_effect=AssertionError("should not run"))
        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "AI_LIMIT", 0
        ), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _pending_row(d)
        ):
            precompute_trends.precompute()

        fake_summarize.assert_not_called()
        df = self._cache()
        self.assertEqual(["run-0"], df["job_id"].tolist())
        self.assertTrue(pd.isna(df.loc[0, "ai_score"]))
        self.assertEqual(0, df.loc[0, "ai_attempts"])

    def test_legacy_cache_never_retries_old_rows_and_preserves_numeric_ids(self):
        self._make_runs(["001", "1", "legacy-zero", "legacy-blank"])
        legacy_rows = [
            {**_row("001"), "ai_score": 84.0, "ai_summary": ""},
            {**_row("1"), "ai_score": 77.0, "ai_summary": ""},
            {**_row("legacy-zero"), "ai_score": 0.0, "ai_summary": ""},
            {**_row("legacy-blank"), "ai_score": "", "ai_summary": ""},
        ]
        pd.DataFrame(legacy_rows).to_csv(self._path("trends_cache.csv"), index=False)
        with open(self._path("processed_dirs.json"), "w") as f:
            json.dump(["001", "1", "legacy-zero", "legacy-blank"], f)

        calls = []

        def fake_summarize(run_dir, *, timeout_seconds=None):
            calls.append(os.path.basename(run_dir))
            return "General Score: 65\nNew."

        fake_mod = unittest.mock.MagicMock(summarize_eval_scoring=fake_summarize)
        with patch.dict(sys.modules, {"summarizer": fake_mod}), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _pending_row(d)
        ):
            # Idle pass over legacy rows makes zero paid calls.
            precompute_trends.precompute()
            self.assertEqual([], calls)

            # New runs migrate header by streaming, leaving legacy ai_attempts blank.
            self._make_runs(["002", "2"])
            precompute_trends.precompute()

        self.assertCountEqual(["002", "2"], calls)
        df = self._cache().set_index("job_id")
        self.assertCountEqual(["001", "1", "legacy-zero", "legacy-blank", "002", "2"], df.index.tolist())
        self.assertTrue(pd.isna(df.loc["legacy-zero", "ai_attempts"]))
        self.assertTrue(pd.isna(df.loc["legacy-blank", "ai_attempts"]))
        self.assertEqual(0.0, df.loc["legacy-zero", "ai_score"])
        self.assertEqual(84.0, df.loc["001", "ai_score"])
        self.assertEqual(65.0, df.loc["002", "ai_score"])
        self.assertEqual(1, df.loc["002", "ai_attempts"])

    def test_append_ahead_of_json_recovers_exact_ids_and_filters(self):
        self._make_runs(["001", "1"])
        pd.DataFrame([
            _row("001", product="Spanner", requester="ann", dataset="a.json"),
            _row("1", product="AlloyDB", requester="bob", dataset="b.json"),
        ]).to_csv(self._path("trends_cache.csv"), index=False)
        # Simulate kill after CSV append, before processed_dirs.json or filters_cache.json updated.
        with open(self._path("processed_dirs.json"), "w") as f:
            json.dump([], f)

        with patch.object(
            precompute_trends, "process_directory", side_effect=AssertionError("should not reprocess")
        ):
            precompute_trends.precompute()

        self.assertCountEqual(["001", "1"], self._cache()["job_id"].tolist())
        with open(self._path("processed_dirs.json")) as f:
            self.assertCountEqual(["001", "1"], json.load(f))
        with open(self._path("filters_cache.json")) as f:
            filters = json.load(f)
        self.assertEqual(["AlloyDB", "Spanner"], filters["products"])
        self.assertEqual(["ann", "bob"], filters["requesters"])
        self.assertEqual(["a.json", "b.json"], filters["datasets"])

    def test_unreadable_cache_aborts_without_overwriting_existing_file(self):
        self._make_runs(["run-0"])
        cache_path = self._path("trends_cache.csv")
        pd.DataFrame([_row("existing")]).to_csv(cache_path, index=False)
        before = open(cache_path, "rb").read()

        with patch.object(
            precompute_trends, "_truncate_torn_row", side_effect=PermissionError("FUSE denied")
        ):
            with self.assertRaises(PermissionError):
                precompute_trends.precompute()

        self.assertEqual(before, open(cache_path, "rb").read())

    def test_failed_sidecar_write_during_trim_keeps_inline_and_existing_sidecars(self):
        self._make_runs(["run-0", "run-1"])
        existing_sidecar = self._path("run-0", precompute_trends.AI_SUMMARY_FILENAME)
        with open(existing_sidecar, "w") as f:
            f.write("original sidecar")

        cache_path = self._path("trends_cache.csv")
        pd.DataFrame([
            {**_row("run-0"), "run_time": "2026-01-01 00:00:00", "ai_summary": "inline-0"},
            {**_row("run-1"), "run_time": "2026-01-01 00:00:00", "ai_summary": "inline-1"},
        ]).to_csv(cache_path, index=False)

        with patch.object(
            precompute_trends, "write_ai_summary", side_effect=OSError("disk full")
        ):
            precompute_trends._trim_stale_summaries(self.results_dir, cache_path)

        with open(existing_sidecar) as f:
            self.assertEqual("original sidecar", f.read())
        df = self._cache().set_index("job_id")
        self.assertTrue(pd.isna(df.loc["run-0", "ai_summary"]))
        self.assertEqual("inline-1", df.loc["run-1", "ai_summary"])

    def test_large_backlog_amortizes_full_json_snapshots(self):
        existing_ids = [f"old-{i}" for i in range(1000)]
        with open(self._path("processed_dirs.json"), "w") as f:
            json.dump(existing_ids, f)
        self._make_runs([f"new-{i}" for i in range(6)])

        json_writes = []
        real_write_json = precompute_trends._write_json

        def spy(path, data):
            if str(path).endswith("processed_dirs.json"):
                json_writes.append(len(data))
            return real_write_json(path, data)

        with patch.object(precompute_trends, "BATCH_SIZE", 2), patch.object(
            precompute_trends, "AI_LIMIT", 0
        ), patch.object(
            precompute_trends, "process_directory", side_effect=lambda d, _: _pending_row(d)
        ), patch.object(precompute_trends, "_write_json", side_effect=spy):
            precompute_trends.precompute()

        self.assertEqual([1006], json_writes)
        self.assertEqual(6, len(self._cache()))


class LeaseGuardTest(unittest.TestCase):

    def setUp(self):
        self.temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp_dir.cleanup)
        self.results_dir = self.temp_dir.name
        self.enterContext(patch("precompute_lease.GUARD_SECONDS", 0))
        self.enterContext(
            patch.object(precompute_trends, "get_results_dir", return_value=self.results_dir)
        )

    def test_clean_and_precompute_skip_when_another_writer_holds_lease(self):
        cache_path = os.path.join(self.results_dir, "trends_cache.csv")
        pd.DataFrame([_row("existing")]).to_csv(cache_path, index=False)

        with precompute_trends.PrecomputeLease(self.results_dir, holder_id="other:1") as held:
            self.assertTrue(held)
            ran = precompute_trends.precompute(clean=True)

        self.assertFalse(ran)
        self.assertTrue(os.path.exists(cache_path))
        self.assertEqual(["existing"], pd.read_csv(cache_path)["job_id"].tolist())

    def test_lease_write_error_fails_closed(self):
        os.makedirs(os.path.join(self.results_dir, "run-0"))
        with patch("precompute_lease._write", side_effect=OSError("read-only mount")):
            ran = precompute_trends.precompute()

        self.assertFalse(ran)
        self.assertFalse(os.path.exists(os.path.join(self.results_dir, "trends_cache.csv")))

    def test_lost_lease_aborts_before_publishing_checkpoint(self):
        os.makedirs(os.path.join(self.results_dir, "run-0"))
        with precompute_trends.PrecomputeLease(self.results_dir, holder_id="writer:1") as lease:
            self.assertTrue(lease)

            def steal_lease(directory, _):
                with open(os.path.join(self.results_dir, "precompute.lease"), "w") as f:
                    f.write("successor:2\n9999999999\n")
                return _pending_row(directory)

            with patch.object(precompute_trends, "process_directory", side_effect=steal_lease):
                with self.assertRaises(RuntimeError):
                    precompute_trends.precompute(lease=lease)

        self.assertFalse(os.path.exists(os.path.join(self.results_dir, "trends_cache.csv")))


if __name__ == "__main__":
    unittest.main()
