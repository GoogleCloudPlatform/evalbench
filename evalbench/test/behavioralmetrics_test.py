import datetime
import json
import subprocess
import unittest
from unittest.mock import patch
from google.api_core.exceptions import NotFound
from generators.models.generator import QueryGenerator
from reporting import analyzer
from reporting.bqstore import BigQueryReporter
from reporting.report import STORETYPE
from scorers import score as score_module
from scorers.behavioralmetrics import BehavioralMetrics
from util.rate_limit import ResourceExhaustedError

EMPTY_RESPONSE_ERROR = (
    "behavioral_metrics judge returned an empty response (see logs)")
EVAL_RESULT = json.dumps({
    "conversation_history": "[]",
    "scenario": {"conversation_plan": "List the instances."},
})


def reply(hallucinations, clarifications):
    return (f"Hallucination Count: {hallucinations}\n"
            f"Clarification Count: {clarifications}\n"
            "Reasoning: checked every turn.")


def score_rows(scorers):
    """Returns the rows that score.py makes for one conversation."""
    item = {
        "id": "s1", "nl_prompt": "", "golden_sql": "", "query_type": "",
        "golden_result": "", "golden_error": None,
        "generated_sql": "skipped", "generated_result": "",
        "generated_error": None, "dialects": [], "database": "",
        "job_id": "j1", "eval_results": EVAL_RESULT,
    }
    rows = []
    score_module.compare(item, {"scorers": scorers}, rows, global_models={})
    return rows


class _FakeJudge(QueryGenerator):
    """A judge that fakes only the model call, so generate() is the real one."""

    def __init__(self, response):
        super().__init__({"max_attempts": 2})
        self.response = response
        self.calls = 0

    def generate_internal(self, prompt):
        self.calls += 1
        if isinstance(self.response, Exception):
            raise self.response
        return self.response


@patch('scorers.behavioralmetrics.get_generator')
class TestBehavioralMetrics(unittest.TestCase):

    def score(self, mock_get_generator, response, eval_result=EVAL_RESULT):
        """Scores one conversation against a judge that gives `response`."""
        self.judge = _FakeJudge(response)
        mock_get_generator.return_value = self.judge
        scorer = BehavioralMetrics(
            {"model_config": "fake_config"}, global_models={})
        return scorer.compare(
            nl_prompt="",
            golden_query="",
            query_type="",
            golden_execution_result="",
            golden_eval_result="",
            golden_error="",
            generated_query="",
            generated_execution_result="",
            generated_eval_result=eval_result,
            generated_error="",
        )

    def score_row(self, mock_get_generator, response):
        """Returns the row that score.py makes for a judge `response`."""
        self.judge = _FakeJudge(response)
        mock_get_generator.return_value = self.judge
        rows = score_rows(
            {"behavioral_metrics": {"model_config": "fake_config"}})
        self.assertEqual(1, len(rows))
        return rows[0]

    def test_score_drops_per_hallucination_and_clarification(
            self, mock_get_generator):
        cases = [(0, 0, 100.0), (1, 0, 50.0), (0, 1, 80.0), (1, 2, 10.0),
                 (2, 1, 0.0)]
        for hallucinations, clarifications, expected in cases:
            with self.subTest(hallucinations=hallucinations,
                              clarifications=clarifications):
                response = reply(hallucinations, clarifications)

                self.assertEqual(
                    (expected, response),
                    self.score(mock_get_generator, response))

    def test_reply_in_stdout_is_scored(self, mock_get_generator):
        """CLI judges return a process result that holds the reply."""
        response = subprocess.CompletedProcess([], 0, stdout=reply(1, 0))

        self.assertEqual(
            (50.0, reply(1, 0)), self.score(mock_get_generator, response))

    def test_empty_reply_raises(self, mock_get_generator):
        """Some generators return None, not "", when the API call fails."""
        failed_cli = subprocess.CompletedProcess([], 1, stdout="")
        for response in ["", None, failed_cli]:
            with self.subTest(response=response):
                with self.assertRaises(RuntimeError) as raised:
                    self.score(mock_get_generator, response)
                self.assertEqual(EMPTY_RESPONSE_ERROR, str(raised.exception))

    def test_reply_without_both_counts_raises(self, mock_get_generator):
        cases = {
            "no clarification count": "Hallucination Count: 1\nReasoning: ok",
            "no hallucination count": "Clarification Count: 1\nReasoning: ok",
            "no counts": "The agent did well.",
        }
        for name, response in cases.items():
            with self.subTest(name):
                response += "x" * 300
                with self.assertRaises(RuntimeError) as raised:
                    self.score(mock_get_generator, response)
                self.assertEqual(
                    "Missing hallucination or clarification count in response: "
                    + response[:200],
                    str(raised.exception))

    def test_reply_that_is_not_text_raises(self, mock_get_generator):
        with self.assertRaisesRegex(RuntimeError, "Failed to parse"):
            self.score(mock_get_generator, {"Hallucination Count": 0})

    def test_model_error_propagates(self, mock_get_generator):
        with self.assertRaisesRegex(ValueError, "invalid model name"):
            self.score(mock_get_generator, ValueError("invalid model name"))

    @patch('time.sleep')
    def test_rate_limited_judge_lands_in_comparison_error(
            self, mock_sleep, mock_get_generator):
        """QueryGenerator.generate returns "" if the rate limit persists."""
        row = self.score_row(
            mock_get_generator, ResourceExhaustedError("429"))

        self.assertEqual(2, self.judge.calls)
        self.assertEqual("behavioral_metrics", row["comparator"])
        self.assertEqual(0, row["score"])
        self.assertIsNone(row["comparison_logs"])
        self.assertEqual(EMPTY_RESPONSE_ERROR, str(row["comparison_error"]))

    def test_no_context_does_not_call_the_judge(self, mock_get_generator):
        cases = [("", "No eval result context passed."),
                 ("{not json", "Invalid JSON in eval result context.")]
        for eval_result, explanation in cases:
            with self.subTest(eval_result=eval_result):
                self.assertEqual(
                    (0.0, explanation),
                    self.score(mock_get_generator, reply(0, 0), eval_result))
                self.assertEqual(0, self.judge.calls)

    @patch('reporting.bqstore.bigquery.Client')
    @patch('scorers.goalcompletionrate.get_generator')
    def test_bigquery_score_is_string_if_all_judges_fail_in_the_first_run(
            self, mock_goal_generator, mock_client, mock_get_generator):
        """The rows of failed judges hold the int 0, later scores are floats."""
        scorers = {"goal_completion": {"model_config": "fake_config"},
                   "behavioral_metrics": {"model_config": "fake_config"}}
        tables = {}

        def get_table(table_id):
            if table_id not in tables:
                raise NotFound("missing")
            return tables[table_id]

        def create_table(table, exists_ok=False):
            return tables.setdefault(str(table.reference), table)

        client = mock_client.return_value
        client.get_table.side_effect = get_table
        client.create_table.side_effect = create_table
        client.insert_rows_json.return_value = []

        def run(goal_reply, behavior_reply):
            """Scores and stores one run, and returns the scores it sent."""
            mock_goal_generator.return_value = _FakeJudge(goal_reply)
            mock_get_generator.return_value = _FakeJudge(behavior_reply)
            scores_df, _ = analyzer.analyze_result(
                score_rows(scorers),
                {"orchestrator": "agent", "scorers": scorers}, num_prompts=1)
            BigQueryReporter(
                {"gcp_project_id": "p"}, "j1", datetime.datetime(2026, 1, 1)
            ).store(scores_df, STORETYPE.SCORES)
            sent = client.insert_rows_json.call_args.args[1]
            return {row["comparator"]: row["score"] for row in sent}

        goals = json.dumps(
            {"sub_goals": [{"goal": g, "met": g != "c"} for g in "abc"]})

        self.assertEqual(
            {"goal_completion": "0", "behavioral_metrics": "0"}, run("", ""))
        self.assertEqual(
            {"goal_completion": "66.7", "behavioral_metrics": "80"},
            run(goals, reply(0, 1)))
        client.create_table.assert_called_once()
        schema = {f.name: f.field_type
                  for f in tables["p.evalbench.scores"].schema}
        self.assertEqual("STRING", schema["score"])


if __name__ == '__main__':
    unittest.main()
