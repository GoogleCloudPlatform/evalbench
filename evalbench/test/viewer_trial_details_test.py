"""The result of each trial of a scenario, for the Stability tab of the viewer."""

import os
import sys
import tempfile
import unittest
from unittest.mock import MagicMock, patch

import pandas as pd

# Allow running unit tests in core test environments where mesop is not installed
sys.modules.setdefault("mesop", MagicMock())

# Add viewer directory and root to sys.path
sys.path.append(
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../../viewer"))
)
sys.path.append(
    os.path.abspath(os.path.join(os.path.dirname(__file__), "../.."))
)

from viewer import conversations, trial_details
from viewer.conversations import conversation_indexes

JUDGE_LOG = (
    "1/2 success criteria met.\n"
    "[MET] The agent creates a backup — The create_backup call succeeded.\n"
    "[UNMET] The agent reports the backup id — The reply has no id.\n"
    "Summary: The agent created the backup but did not report its id.")


def _score_row(scenario, trial, comparator, score, **values):
    """Returns a scores.csv row with the labels of a multi-trial agent run."""
    row = {"id": f"{scenario}_trial_{trial}", "prompt_id": scenario,
           "trial_index": trial, "comparator": comparator, "score": score,
           "comparison_logs": None, "generated_error": None,
           "comparison_error": None}
    row.update(values)
    return row


def _set_later_change_time(path):
    """Gives a file a later change time than the time that it has.

    Two writes in a short time can have the same change time.
    """
    later = os.stat(path).st_mtime_ns + 1_000_000_000
    os.utime(path, ns=(later, later))


class TestParseJudgeLog(unittest.TestCase):

    def test_reads_the_goals_and_the_summary(self):
        goals, summary = trial_details.parse_judge_log(JUDGE_LOG)

        self.assertEqual(
            [{"met": True, "goal": "The agent creates a backup",
              "reasoning": "The create_backup call succeeded."},
             {"met": False, "goal": "The agent reports the backup id",
              "reasoning": "The reply has no id."}],
            goals)
        self.assertEqual(
            "The agent created the backup but did not report its id.",
            summary)

    def test_a_line_without_a_tag_continues_the_line_before_it(self):
        goals, summary = trial_details.parse_judge_log(
            "0/1 sub-goals met.\n"
            "[UNMET] List the instances — The agent did not call a tool.\n"
            "It asked for the project.\n"
            "Summary: No tool call.\n"
            "The agent asked a question.")

        self.assertEqual(
            "The agent did not call a tool. It asked for the project.",
            goals[0]["reasoning"])
        self.assertEqual("No tool call. The agent asked a question.", summary)

    def test_a_goal_without_reasoning(self):
        goals, _ = trial_details.parse_judge_log("[MET] List the instances")

        self.assertEqual(
            [{"met": True, "goal": "List the instances", "reasoning": ""}],
            goals)

    def test_an_empty_log_has_no_goals(self):
        for log in (None, float("nan"), "", "A reply in a different format"):
            with self.subTest(log=log):
                self.assertEqual(
                    ([], ""), trial_details.parse_judge_log(log))


class TestLoadTrials(unittest.TestCase):

    def setUp(self):
        self.results_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.results_dir, trial_details.SCORES_FILE)

    def write(self, rows):
        pd.DataFrame(rows).to_csv(self.path, index=False)

    def load(self, rows):
        self.write(rows)
        # Two writes can have the same change time. Read the file again.
        trial_details._read_trials.cache_clear()
        return trial_details.load_trials(self.results_dir)

    def test_trials_are_in_the_order_of_the_trial_index(self):
        trials = self.load([
            _score_row("s1", 2, "goal_completion", 0.0),
            _score_row("s1", 0, "goal_completion", 100.0),
            _score_row("s2", 0, "goal_completion", 100.0),
            _score_row("s1", 1, "goal_completion", 50.0),
        ])

        self.assertEqual(["s1", "s2"], sorted(trials))
        self.assertEqual(
            [("s1_trial_0", 0, 100.0), ("s1_trial_1", 1, 50.0),
             ("s1_trial_2", 2, 0.0)],
            [(t["eval_id"], t["trial_index"], t["score"])
             for t in trials["s1"]])

    def test_a_trial_has_the_goals_of_the_goal_completion_row(self):
        trial = self.load([
            _score_row("s1", 0, "turn_count", 3,
                       comparison_logs="[UNMET] Not a goal"),
            _score_row("s1", 0, "goal_completion", 50.0,
                       comparison_logs=JUDGE_LOG),
        ])["s1"][0]

        self.assertEqual(50.0, trial["score"])
        self.assertEqual([True, False], [g["met"] for g in trial["goals"]])
        self.assertTrue(trial["summary"].startswith("The agent created"))
        self.assertEqual(("", ""),
                         (trial["run_error"], trial["scorer_error"]))

    def test_a_trial_with_a_scorer_error_has_no_score(self):
        trial = self.load([_score_row(
            "s1", 0, "goal_completion", None,
            comparison_error="The judge reply was not JSON.")])["s1"][0]

        self.assertIsNone(trial["score"])
        self.assertEqual("The judge reply was not JSON.",
                         trial["scorer_error"])
        self.assertEqual([], trial["goals"])

    def test_a_trial_with_an_agent_error_and_no_goal_row(self):
        trial = self.load([_score_row(
            "s1", 0, "turn_count", None,
            generated_error="The CLI timed out.")])["s1"][0]

        self.assertIsNone(trial["score"])
        self.assertEqual("The CLI timed out.", trial["run_error"])

    def test_a_trial_tells_if_it_has_a_goal_completion_row(self):
        # A job without the goal_completion scorer writes no such row.
        trials = self.load([
            _score_row("s1", 0, "turn_count", 3),
            _score_row("s2", 0, "goal_completion", 100.0),
            _score_row("s2", 0, "turn_count", 3),
        ])

        self.assertFalse(trials["s1"][0]["has_goal_row"])
        self.assertIsNone(trials["s1"][0]["score"])
        self.assertTrue(trials["s2"][0]["has_goal_row"])

    def test_a_trial_with_an_error_is_unscored_also_with_a_judge_score(self):
        # The job leaves this trial out of the stats in run_stats.csv.
        trial = self.load([_score_row(
            "s1", 0, "goal_completion", 100.0, comparison_logs=JUDGE_LOG,
            generated_error="Simulated user error: empty reply")])["s1"][0]

        self.assertIsNone(trial["score"])
        self.assertEqual("Simulated user error: empty reply",
                         trial["run_error"])
        self.assertEqual(2, len(trial["goals"]))

    def test_a_run_with_one_trial_has_no_trials(self):
        # A run with one trial has no trial labels.
        self.assertEqual({}, self.load([
            {"id": "s1", "comparator": "goal_completion", "score": 100.0}]))
        self.assertEqual({}, self.load([
            {"id": "s1", "prompt_id": None, "trial_index": None,
             "comparator": "goal_completion", "score": 100.0}]))

    def test_a_run_without_the_file_has_no_trials(self):
        self.assertEqual({}, trial_details.load_trials(self.results_dir))

    def test_a_scenario_id_of_digits_stays_text(self):
        # Without a text type, pandas reads "007" as 7. With an empty cell
        # in the column, it reads 7.0.
        trials = self.load([
            _score_row("007", 0, "goal_completion", 100.0),
            {"id": "no-trial", "prompt_id": None, "trial_index": None,
             "comparator": "goal_completion", "score": 100.0},
        ])

        self.assertEqual(["007"], list(trials))
        self.assertEqual("007_trial_0", trials["007"][0]["eval_id"])

    def test_an_eval_id_of_digits_stays_text(self):
        trial = self.load([_score_row(
            "s1", 0, "goal_completion", 100.0, id="007")])["s1"][0]

        self.assertEqual("007", trial["eval_id"])

    def test_a_log_without_goals_and_summary_is_the_raw_log(self):
        trial = self.load([_score_row(
            "s1", 0, "goal_completion", 0.0,
            comparison_logs="No eval result context passed.")])["s1"][0]

        self.assertEqual(([], ""), (trial["goals"], trial["summary"]))
        self.assertEqual("No eval result context passed.", trial["raw_log"])

    def test_a_log_with_goals_has_no_raw_log(self):
        trial = self.load([_score_row(
            "s1", 0, "goal_completion", 50.0,
            comparison_logs=JUDGE_LOG)])["s1"][0]

        self.assertEqual("", trial["raw_log"])

    def test_reads_only_the_columns_that_it_uses(self):
        with patch.object(
                trial_details, "_trial", wraps=trial_details._trial) as trial:
            self.load([_score_row(
                "s1", 0, "goal_completion", 100.0, generated_sql="skipped",
                job_id="job-1")])

        self.assertEqual(
            {"id", "prompt_id", "trial_index", "comparator", "score",
             "comparison_logs", "generated_error", "comparison_error"},
            set(trial.call_args.args[0].columns))

    def test_reads_an_unchanged_file_one_time(self):
        self.load([_score_row("s1", 0, "goal_completion", 100.0)])

        with patch.object(trial_details.pd, "read_csv") as read_csv:
            trials = trial_details.load_trials(self.results_dir)

        read_csv.assert_not_called()
        self.assertEqual(["s1"], list(trials))

    def test_reads_a_changed_file_again(self):
        self.load([_score_row("s1", 0, "goal_completion", 100.0)])

        self.write([_score_row("s2", 0, "goal_completion", 100.0)])
        _set_later_change_time(self.path)

        self.assertEqual(
            ["s2"], list(trial_details.load_trials(self.results_dir)))

    def test_a_failed_read_is_not_kept(self):
        self.write([_score_row("s1", 0, "goal_completion", 100.0)])
        trial_details._read_trials.cache_clear()

        with patch.object(
                trial_details.pd, "read_csv", side_effect=OSError("I/O")):
            self.assertEqual({}, trial_details.load_trials(self.results_dir))

        self.assertEqual(
            ["s1"], list(trial_details.load_trials(self.results_dir)))


class TestConversationIndexes(unittest.TestCase):

    def setUp(self):
        self.results_dir = tempfile.mkdtemp()
        self.path = os.path.join(self.results_dir, "evals.csv")

    def write(self, rows):
        pd.DataFrame(rows).to_csv(self.path, index=False)

    def test_a_row_without_a_conversation_has_no_index(self):
        self.write([
            {"eval_id": "s1_trial_0", "conversation_history": "[]"},
            {"eval_id": "s2_trial_0", "conversation_history": None},
            {"eval_id": "s1_trial_1", "conversation_history": "[]"},
        ])

        self.assertEqual({"s1_trial_0": 0, "s1_trial_1": 1},
                         conversation_indexes(self.results_dir))

    def test_uses_the_id_column_without_an_eval_id_column(self):
        self.write([{"id": "s1_trial_0", "conversation_history": "[]"}])

        self.assertEqual({"s1_trial_0": 0},
                         conversation_indexes(self.results_dir))

    def test_an_eval_id_of_digits_stays_text(self):
        # Without a text type, pandas reads "007" as 7.
        for column in ("eval_id", "id"):
            with self.subTest(column=column):
                self.write([{column: "007", "conversation_history": "[]"}])
                conversations._read_conversation_indexes.cache_clear()

                self.assertEqual({"007": 0},
                                 conversation_indexes(self.results_dir))

    def test_a_run_without_conversations_has_no_indexes(self):
        self.assertEqual({}, conversation_indexes(self.results_dir))
        self.write([{"eval_id": "s1"}])
        self.assertEqual({}, conversation_indexes(self.results_dir))

    def test_reads_only_the_columns_that_it_uses(self):
        self.write([{"eval_id": "s1_trial_0", "id": "s1_trial_0",
                     "stdout": "text", "scenario": "{}",
                     "conversation_history": "[]"}])

        with patch.object(
                conversations, "_conversation_rows",
                wraps=conversations._conversation_rows) as rows:
            conversation_indexes(self.results_dir)

        self.assertEqual({"eval_id", "id", "conversation_history"},
                         set(rows.call_args.args[0].columns))

    def test_reads_an_unchanged_file_one_time(self):
        self.write([{"eval_id": "s1_trial_0", "conversation_history": "[]"}])
        conversation_indexes(self.results_dir)

        with patch.object(conversations.pd, "read_csv") as read_csv:
            indexes = conversation_indexes(self.results_dir)

        read_csv.assert_not_called()
        self.assertEqual({"s1_trial_0": 0}, indexes)

    def test_reads_a_changed_file_again(self):
        self.write([{"eval_id": "s1_trial_0", "conversation_history": "[]"}])
        conversation_indexes(self.results_dir)

        self.write([{"eval_id": "s2_trial_0", "conversation_history": "[]"}])
        _set_later_change_time(self.path)

        self.assertEqual({"s2_trial_0": 0},
                         conversation_indexes(self.results_dir))

    def test_a_failed_read_is_not_kept(self):
        self.write([{"eval_id": "s1_trial_0", "conversation_history": "[]"}])

        with patch.object(
                conversations.pd, "read_csv", side_effect=OSError("I/O")):
            self.assertEqual({}, conversation_indexes(self.results_dir))

        self.assertEqual({"s1_trial_0": 0},
                         conversation_indexes(self.results_dir))


if __name__ == "__main__":
    unittest.main()
