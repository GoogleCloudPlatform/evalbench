import json
import subprocess
import unittest
from unittest.mock import patch
from generators.models.generator import QueryGenerator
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
        item = {
            "id": "s1", "nl_prompt": "", "golden_sql": "", "query_type": "",
            "golden_result": "", "golden_error": None,
            "generated_sql": "skipped", "generated_result": "",
            "generated_error": None, "dialects": [], "database": "",
            "job_id": "j1", "eval_results": EVAL_RESULT,
        }
        rows = []
        score_module.compare(
            item,
            {"scorers": {
                "behavioral_metrics": {"model_config": "fake_config"}}},
            rows, global_models={})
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


if __name__ == '__main__':
    unittest.main()
