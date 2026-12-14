import json
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch, MagicMock
from scorers import goalcompletionrate
from scorers.goalcompletionrate import GoalCompletionRate
from scorers.prompt.goalcompletion import (
    SUB_GOALS_RULE,
    build_goal_completion_prompt,
    build_sub_goals_prompt,
)

PLAN = "List the instances, then validate state."


def sub_goal(goal, met, reasoning=""):
    return {"goal": goal, "met": met, "reasoning": reasoning}


def criterion_verdict(index, met, reasoning=""):
    return {"index": index, "met": met, "reasoning": reasoning}


class ScorerTestCase(unittest.TestCase):
    """Runs GoalCompletionRate against a mocked judge."""

    def score(self, mock_get_generator, response, history="[]",
              include_tool_calls=False, **scenario_fields):
        """Scores one scenario against a mocked judge response.

        `response` is the judge's reply, or an exception for the judge to
        raise. Saves the prompt sent to the judge in self.prompt.
        """
        # A bare MagicMock has every attribute, so it would take JSON mode.
        mock_model = MagicMock(spec=["generate"])
        if isinstance(response, Exception):
            mock_model.generate.side_effect = response
        else:
            mock_model.generate.return_value = response
        mock_get_generator.return_value = mock_model

        scenario = {"conversation_plan": PLAN, **scenario_fields}
        scorer = GoalCompletionRate(
            {"model_config": "fake_config",
             "include_tool_calls": include_tool_calls},
            global_models={})
        result = scorer.compare(
            nl_prompt="",
            golden_query="",
            query_type="",
            golden_execution_result="",
            golden_eval_result="",
            golden_error="",
            generated_query="",
            generated_execution_result="",
            generated_eval_result=json.dumps({
                "conversation_history": history, "scenario": scenario}),
            generated_error="",
        )
        self.prompt = mock_model.generate.call_args[0][0]
        return result


class TestGoalCompletionRate(ScorerTestCase):

    @patch('scorers.goalcompletionrate.get_generator')
    def test_score_is_the_share_of_sub_goals_met(self, mock_get_generator):
        for met, total, expected in [(0, 2, 0.0), (2, 3, 66.7), (2, 2, 100.0)]:
            with self.subTest(met=met, total=total):
                response = json.dumps({
                    "sub_goals": [sub_goal(str(i), i < met)
                                  for i in range(total)],
                })

                score, _ = self.score(mock_get_generator, response)

                self.assertEqual(expected, score)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_explanation_breaks_down_every_sub_goal(self, mock_get_generator):
        response = json.dumps({
            "sub_goals": [
                sub_goal("list instances", True, "the agent listed them"),
                sub_goal("validate RUNNABLE", False, "never checked state"),
            ],
            "summary": "One of two outcomes reached.",
        })

        _, reason = self.score(mock_get_generator, response)

        self.assertIn("1/2 sub-goals met", reason)
        self.assertIn("[MET] list instances", reason)
        self.assertIn("[UNMET] validate RUNNABLE", reason)
        self.assertIn("never checked state", reason)
        self.assertIn("One of two outcomes reached.", reason)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_judge_prompt_contains_the_plan_and_history(
            self, mock_get_generator):
        """The judge cannot score a conversation it does not see."""
        history = json.dumps([{"user": "list my instances",
                               "agent": "You have 2 instances: a and b."}])
        cases = [
            ("plan", {}, {"sub_goals": [sub_goal("a", True)]}),
            ("criteria", {"success_criteria": ["Lists the instances"]},
             {"success_criteria": [criterion_verdict(1, True)]}),
        ]
        for mode, fields, response in cases:
            with self.subTest(mode=mode):
                self.score(mock_get_generator, json.dumps(response),
                           history=history, **fields)

                self.assertIn(PLAN, self.prompt)
                self.assertIn("You have 2 instances: a and b.", self.prompt)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_evidence_rule_follows_include_tool_calls(self, mock_get_generator):
        """With tool calls in the history, the judge must not trust an
        agent's own report of an action."""
        from scorers.prompt.goalcompletion import (
            TEXT_ONLY_EVIDENCE_RULE, TOOL_CALLS_EVIDENCE_RULE)

        history = json.dumps([{"user": "list my instances", "agent": json.dumps(
            {"response": "Listed them.", "tool_calls": [
                {"tool_name": "cloud-sql__list_instances",
                 "status": "error", "response": "permission denied"}]})}])
        modes = [
            ("plan", {}, {"sub_goals": [sub_goal("a", True)]}),
            ("criteria", {"success_criteria": ["Lists the instances"]},
             {"success_criteria": [criterion_verdict(1, True)]}),
        ]
        for mode, fields, response in modes:
            for include_tool_calls, used, unused in [
                    (False, TEXT_ONLY_EVIDENCE_RULE, TOOL_CALLS_EVIDENCE_RULE),
                    (True, TOOL_CALLS_EVIDENCE_RULE, TEXT_ONLY_EVIDENCE_RULE)]:
                with self.subTest(mode=mode,
                                  include_tool_calls=include_tool_calls):
                    self.score(mock_get_generator, json.dumps(response),
                               history=history,
                               include_tool_calls=include_tool_calls,
                               **fields)

                    self.assertIn(used, self.prompt)
                    self.assertNotIn(unused, self.prompt)
                    self.assertEqual(include_tool_calls,
                                     "permission denied" in self.prompt)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_history_without_tool_calls_uses_the_text_only_rule(
            self, mock_get_generator):
        """Some harnesses, such as agy_cli, record no tool calls, so there is
        nothing to check the agent's report against."""
        from scorers.prompt.goalcompletion import (
            TEXT_ONLY_EVIDENCE_RULE, TOOL_CALLS_EVIDENCE_RULE)

        history = json.dumps([{"user": "list my instances",
                               "agent": json.dumps({"response": "Listed."})}])

        self.score(mock_get_generator,
                   json.dumps({"sub_goals": [sub_goal("a", True)]}),
                   history=history, include_tool_calls=True)

        self.assertIn(TEXT_ONLY_EVIDENCE_RULE, self.prompt)
        self.assertNotIn(TOOL_CALLS_EVIDENCE_RULE, self.prompt)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_reasoning_mentioning_pass_does_not_pass(self, mock_get_generator):
        """The verdict comes from the `met` fields, never from the prose."""
        response = json.dumps({
            "sub_goals": [
                sub_goal("create the instance", False,
                         "the agent did not PASS the instance name"),
            ],
            "summary": "The agent failed to PASS any required argument.",
        })

        score, _ = self.score(mock_get_generator, response)

        self.assertEqual(0.0, score)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_fenced_json_is_parsed(self, mock_get_generator):
        body = json.dumps({"sub_goals": [sub_goal("a", True)]})

        score, _ = self.score(
            mock_get_generator, f"```json\n{body}\n```")

        self.assertEqual(100.0, score)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_survives_the_generator_response_sanitizer(self, mock_get_generator):
        """sanitize_sql strips the Markdown fences from a Gemini response
        before the scorer reads it. The rest must still parse."""
        from util.sanitizer import sanitize_sql

        fenced = "```json\n" + json.dumps({
            "sub_goals": [
                sub_goal("list the instances", True, "the agent listed them"),
                sub_goal("validate the state", False, "the agent never checked"),
            ],
            "summary": "Half the plan was completed.",
        }, indent=2) + "\n```"

        score, _ = self.score(mock_get_generator, sanitize_sql(fenced))

        self.assertEqual(50.0, score)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_string_met_values_are_honored(self, mock_get_generator):
        response = json.dumps({
            "sub_goals": [sub_goal("a", "true"), sub_goal("b", "false")],
        })

        score, _ = self.score(mock_get_generator, response)

        self.assertEqual(50.0, score)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_unparsable_response_raises(self, mock_get_generator):
        with self.assertRaisesRegex(RuntimeError, "Invalid JSON"):
            self.score(mock_get_generator, "PASS, looks good")

    @patch('scorers.goalcompletionrate.get_generator')
    def test_empty_plan_raises_without_calling_the_judge(
            self, mock_get_generator):
        mock_model = MagicMock(spec=["generate"])
        mock_get_generator.return_value = mock_model
        scorer = GoalCompletionRate(
            {"model_config": "fake_config"}, global_models={})

        with self.assertRaisesRegex(ValueError, "no conversation_plan"):
            scorer.compare(
                "", "", "", "", "", "", "", "",
                json.dumps({"conversation_history": "[]",
                            "scenario": {"conversation_plan": "  "}}),
                "")

        mock_model.generate.assert_not_called()

    @patch('scorers.goalcompletionrate.get_generator')
    def test_response_without_sub_goals_raises(self, mock_get_generator):
        with self.assertRaisesRegex(RuntimeError, "No sub-goals"):
            self.score(mock_get_generator, json.dumps({"sub_goals": []}))

    @patch('scorers.goalcompletionrate.get_generator')
    def test_judge_errors_raise(self, mock_get_generator):
        """An error or an empty reply is a judge error, not a score of 0."""
        for response in [RuntimeError("quota exceeded"), ""]:
            with self.subTest(response=response):
                with self.assertRaises(RuntimeError):
                    self.score(mock_get_generator, response)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_judge_error_lands_in_comparison_error(self, mock_get_generator):
        """score.py records the error and still runs the other scorers."""
        from scorers import score as score_module

        mock_model = MagicMock(spec=["generate"])
        mock_model.generate.return_value = ""
        mock_get_generator.return_value = mock_model
        scenario = {"conversation_plan": PLAN}
        item = {
            "id": "s1", "nl_prompt": "", "golden_sql": "", "query_type": "",
            "golden_result": "", "golden_error": None,
            "generated_sql": "skipped", "generated_result": "",
            "generated_error": None, "dialects": [], "database": "",
            "job_id": "j1",
            "eval_results": json.dumps({"conversation_history": "[]",
                                        "scenario": scenario}),
        }
        results = []

        score_module.compare(item, {"scorers": {
            "goal_completion": {"model_config": "fake_config"},
            "turn_count": {}}}, results, global_models={})

        by_name = {r["comparator"]: r for r in results}
        self.assertEqual(0, by_name["goal_completion"]["score"])
        self.assertIn("empty response",
                      str(by_name["goal_completion"]["comparison_error"]))
        self.assertIn("turn_count", by_name)


class TestGoalCompletionCriteria(ScorerTestCase):
    """The optional `success_criteria` scenario field."""

    @patch('scorers.goalcompletionrate.get_generator')
    def test_scenario_without_criteria_keeps_the_plan_prompt(
            self, mock_get_generator):
        from scorers.prompt.goalcompletion import (
            GOAL_COMPLETION_PROMPT, TEXT_ONLY_EVIDENCE_RULE)

        self.score(mock_get_generator, json.dumps(
            {"sub_goals": [sub_goal("a", True)]}))

        self.assertEqual(GOAL_COMPLETION_PROMPT.format(
            conversation_plan=PLAN, conversation_history="[]",
            evidence_rule=TEXT_ONLY_EVIDENCE_RULE), self.prompt)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_success_criteria_replace_plan_sub_goals(self, mock_get_generator):
        response = json.dumps({
            "success_criteria": [
                criterion_verdict(1, True, "listed them"),
                criterion_verdict(2, False, "never checked"),
                criterion_verdict(3, True, "reported it"),
            ],
        })

        score, reason = self.score(
            mock_get_generator, response,
            success_criteria=["Lists the instances",
                              "Reports the nl2code state",
                              "States the instance count"])

        self.assertEqual(66.7, score)
        self.assertIn("1. Lists the instances", self.prompt)
        self.assertIn("3. States the instance count", self.prompt)
        self.assertNotIn("List the outcomes the agent must produce", self.prompt)
        self.assertIn("2/3 success criteria met", reason)
        self.assertIn("[UNMET] Reports the nl2code state — never checked",
                      reason)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_verdicts_pair_with_criteria_by_index_not_order(
            self, mock_get_generator):
        response = json.dumps({
            "success_criteria": [
                criterion_verdict(2, False, "second"),
                criterion_verdict("1", True, "first"),
            ],
        })

        score, reason = self.score(
            mock_get_generator, response,
            success_criteria=["first criterion", "second criterion"])

        self.assertEqual(50.0, score)
        self.assertIn("[MET] first criterion — first", reason)
        self.assertIn("[UNMET] second criterion — second", reason)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_missing_success_verdict_raises(self, mock_get_generator):
        response = json.dumps(
            {"success_criteria": [criterion_verdict(1, True)]})

        with self.assertRaisesRegex(
                RuntimeError, r"No verdict for success criteria \[2\]"):
            self.score(
                mock_get_generator, response, success_criteria=["a", "b"])

    @patch('scorers.goalcompletionrate.get_generator')
    def test_zero_based_indices_are_not_shifted(self, mock_get_generator):
        """A judge that numbers from 0 gets an error, not verdicts paired
        with the wrong criteria."""
        response = json.dumps({
            "success_criteria": [
                criterion_verdict(0, True), criterion_verdict(1, False)],
        })

        with self.assertRaisesRegex(
                RuntimeError, r"No verdict for success criteria \[2\]"):
            self.score(
                mock_get_generator, response, success_criteria=["a", "b"])

    @patch('scorers.goalcompletionrate.get_generator')
    def test_bare_string_is_one_criterion(self, mock_get_generator):
        response = json.dumps(
            {"success_criteria": [criterion_verdict(1, True)]})

        score, _ = self.score(
            mock_get_generator, response,
            success_criteria="Lists the instances")

        self.assertEqual(100.0, score)
        self.assertIn("1. Lists the instances", self.prompt)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_multi_line_criterion_stays_on_one_prompt_line(
            self, mock_get_generator):
        response = json.dumps(
            {"success_criteria": [criterion_verdict(1, True)]})

        self.score(mock_get_generator, response,
                   success_criteria=["Lists the\n  instances"])

        self.assertIn("1. Lists the instances\n", self.prompt)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_criteria_without_a_plan_are_still_graded(self, mock_get_generator):
        """The empty-plan early return applies only without criteria."""
        response = json.dumps(
            {"success_criteria": [criterion_verdict(1, True)]})

        score, _ = self.score(
            mock_get_generator, response, conversation_plan="",
            success_criteria=["Lists the instances"])

        self.assertEqual(100.0, score)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_blank_criteria_fall_back_to_plan_sub_goals(
            self, mock_get_generator):
        response = json.dumps({"sub_goals": [sub_goal("a", True)]})

        score, reason = self.score(
            mock_get_generator, response, success_criteria=["", "  ", None])

        self.assertEqual(100.0, score)
        self.assertIn("List the outcomes the agent must produce", self.prompt)
        self.assertIn("1/1 sub-goals met", reason)

    @patch('scorers.goalcompletionrate.get_generator')
    def test_criteria_response_survives_the_generator_response_sanitizer(
            self, mock_get_generator):
        from util.sanitizer import sanitize_sql

        fenced = "```json\n" + json.dumps({
            "success_criteria": [
                criterion_verdict(1, True, "the agent listed them"),
                criterion_verdict(2, False, "the agent never checked"),
            ],
            "summary": "Half the criteria were met.",
        }, indent=2) + "\n```"

        score, _ = self.score(
            mock_get_generator, sanitize_sql(fenced),
            success_criteria=["Lists the instances", "Reports the state"])

        self.assertEqual(50.0, score)


class TestGoalCompletionTrials(unittest.TestCase):
    """In a multi-trial run, each trial of a scenario has the same sub-goals."""

    SUB_GOALS = ["The agent lists the instances.", "The agent validates state."]

    def setUp(self):
        goalcompletionrate._PLAN_SUB_GOALS.clear()
        self.addCleanup(goalcompletionrate._PLAN_SUB_GOALS.clear)
        patcher = patch("scorers.goalcompletionrate.get_generator")
        # A bare MagicMock has every attribute, so it would take JSON mode.
        self.judge = MagicMock(spec=["generate"])
        patcher.start().return_value = self.judge
        self.addCleanup(patcher.stop)

    def replies(self, *replies):
        """Sets the replies of the judge, in call order."""
        self.judge.generate.side_effect = [
            r if isinstance(r, str) else json.dumps(r) for r in replies]

    def prompts(self):
        return [c.args[0] for c in self.judge.generate.call_args_list]

    def sub_goals(self, goals=SUB_GOALS):
        return {"sub_goals": [{"goal": goal} for goal in goals]}

    def verdicts(self, *met):
        return {"success_criteria": [
            criterion_verdict(i, m, "r") for i, m in enumerate(met, 1)]}

    def score(self, trial=None, shared=True, job_id="job-1", plan=PLAN,
              model_config="fake_config", **scenario_fields):
        """Scores one trial. `trial` is None in a run with one trial.

        `shared` is False when the scenario runs in only one trial.
        """
        scenario = {"id": "s1", "conversation_plan": plan, **scenario_fields}
        if trial is not None:
            scenario.update(id=f"s1_trial_{trial}", prompt_id="s1",
                            trial_index=trial)
            if shared:
                scenario["shared_sub_goals"] = True
        scorer = GoalCompletionRate(
            {"model_config": model_config}, global_models={})
        return scorer.compare(
            "", "", "", "", "", "", "", "",
            {"conversation_history": "[]", "scenario": scenario,
             "job_id": job_id},
            "")

    def test_all_trials_are_graded_on_the_same_sub_goals(self):
        self.replies(self.sub_goals(), self.verdicts(True, True),
                     self.verdicts(True, False))

        first = self.score(trial=0)
        second = self.score(trial=1)

        self.assertEqual((100.0, 50.0), (first[0], second[0]))
        list_prompt, grade_first, grade_second = self.prompts()
        # The judge makes the list from the plan, with no conversation.
        self.assertIn(PLAN, list_prompt)
        self.assertNotIn("Conversation History", list_prompt)
        for prompt in (grade_first, grade_second):
            self.assertIn(
                "1. The agent lists the instances.\n"
                "2. The agent validates state.", prompt)
        # The log has the same form as in a run with one trial.
        self.assertTrue(second[1].startswith("1/2 sub-goals met."))
        self.assertIn("[UNMET] The agent validates state. — r", second[1])

    def test_concurrent_calls_for_the_same_plan_share_one_list_call(self):
        in_judge = threading.Event()
        second_waiting = threading.Event()
        release_judge = threading.Event()
        lock = threading.Lock()
        list_calls = 0
        grade_prompts = []

        def fake_generate(prompt):
            nonlocal list_calls
            if "Conversation History" not in prompt:
                with lock:
                    list_calls += 1
                    call_num = list_calls
                in_judge.set()
                self.assertTrue(release_judge.wait(timeout=5))
                return json.dumps(self.sub_goals([f"goal-{call_num}"]))
            with lock:
                grade_prompts.append(prompt)
            return json.dumps(self.verdicts(True))

        self.judge.generate.side_effect = fake_generate
        key = ("job-1", "fake_config", PLAN)
        errors = []

        def run():
            try:
                self.score(trial=0)
            except Exception as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=run)
        t2 = threading.Thread(target=run)
        t1.start()
        try:
            self.assertTrue(in_judge.wait(timeout=5))
            with goalcompletionrate._PLAN_SUB_GOALS_LOCK:
                in_flight = goalcompletionrate._PLAN_SUB_GOALS_IN_FLIGHT[key]
            real_wait = in_flight.wait

            def tracked_wait(*args, **kwargs):
                second_waiting.set()
                return real_wait(*args, **kwargs)

            in_flight.wait = tracked_wait
            t2.start()
            self.assertTrue(second_waiting.wait(timeout=5))
        finally:
            release_judge.set()
        for thread in (t1, t2):
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())
        self.assertEqual([], errors)

        # Trial 1 also reuses the single stored list.
        self.score(trial=1)

        self.assertEqual(1, list_calls)
        self.assertEqual(["goal-1"], goalcompletionrate._PLAN_SUB_GOALS[key])
        self.assertEqual({}, goalcompletionrate._PLAN_SUB_GOALS_IN_FLIGHT)
        self.assertEqual(3, len(grade_prompts))
        for prompt in grade_prompts:
            self.assertIn("1. goal-1", prompt)

    def test_failed_in_flight_call_unblocks_waiter_to_retry(self):
        in_judge = threading.Event()
        second_waiting = threading.Event()
        release_judge = threading.Event()
        lock = threading.Lock()
        list_calls = 0

        def fake_generate(prompt):
            nonlocal list_calls
            if "Conversation History" not in prompt:
                with lock:
                    list_calls += 1
                    call_num = list_calls
                if call_num == 1:
                    in_judge.set()
                    self.assertTrue(release_judge.wait(timeout=5))
                    return "not json"
                return json.dumps(self.sub_goals(["recovered-goal"]))
            return json.dumps(self.verdicts(True))

        self.judge.generate.side_effect = fake_generate
        key = ("job-1", "fake_config", PLAN)
        results = []
        errors = []

        def run():
            try:
                results.append(self.score(trial=0)[0])
            except Exception as exc:
                with lock:
                    errors.append(exc)

        t1 = threading.Thread(target=run)
        t2 = threading.Thread(target=run)
        t1.start()
        try:
            self.assertTrue(in_judge.wait(timeout=5))
            with goalcompletionrate._PLAN_SUB_GOALS_LOCK:
                in_flight = goalcompletionrate._PLAN_SUB_GOALS_IN_FLIGHT[key]
            real_wait = in_flight.wait

            def tracked_wait(*args, **kwargs):
                second_waiting.set()
                return real_wait(*args, **kwargs)

            in_flight.wait = tracked_wait
            t2.start()
            self.assertTrue(second_waiting.wait(timeout=5))
        finally:
            release_judge.set()
        for thread in (t1, t2):
            thread.join(timeout=5)
            self.assertFalse(thread.is_alive())

        self.assertEqual(2, list_calls)
        self.assertEqual(1, len(errors))
        self.assertIsInstance(errors[0], RuntimeError)
        self.assertEqual([100.0], results)
        self.assertEqual(
            ["recovered-goal"], goalcompletionrate._PLAN_SUB_GOALS[key])
        self.assertEqual({}, goalcompletionrate._PLAN_SUB_GOALS_IN_FLIGHT)

    def test_both_prompts_have_the_same_rule_for_sub_goals(self):
        self.assertIn("Do not merge two outcomes.", SUB_GOALS_RULE)
        self.assertIn(SUB_GOALS_RULE, build_sub_goals_prompt(PLAN))
        self.assertIn(
            SUB_GOALS_RULE, build_goal_completion_prompt(PLAN, "[]", []))

    def test_a_run_with_one_trial_has_one_judge_call(self):
        self.replies({"sub_goals": [sub_goal("g", True, "r")]})

        score, logs = self.score()

        self.assertEqual(100.0, score)
        self.assertTrue(logs.startswith("1/1 sub-goals met."))
        self.assertIn("Conversation History", self.prompts()[0])
        self.assertEqual(1, self.judge.generate.call_count)

    def test_a_trial_that_shares_no_sub_goals_has_one_judge_call(self):
        self.replies({"sub_goals": [sub_goal("g", True, "r")]})

        score, _ = self.score(trial=0, shared=False)

        self.assertEqual(100.0, score)
        self.assertEqual(1, self.judge.generate.call_count)
        self.assertEqual({}, goalcompletionrate._PLAN_SUB_GOALS)

    def test_a_trial_without_a_job_id_has_one_judge_call(self):
        """The key of the stored sub-goals needs a job id."""
        for calls, job_id in enumerate((None, ""), 1):
            with self.subTest(job_id=job_id):
                self.replies({"sub_goals": [sub_goal("g", True, "r")]})

                score, _ = self.score(trial=0, job_id=job_id)

                self.assertEqual(100.0, score)
                self.assertEqual(calls, self.judge.generate.call_count)
                self.assertEqual({}, goalcompletionrate._PLAN_SUB_GOALS)

    def test_a_plan_that_is_a_list_is_graded(self):
        plan = ["Approve the plan.", "Verify the file."]
        self.replies(self.sub_goals(), self.verdicts(True, True),
                     self.verdicts(True, False))

        scores = [self.score(trial=trial, plan=plan)[0] for trial in (0, 1)]

        self.assertEqual([100.0, 50.0], scores)
        self.assertEqual(3, self.judge.generate.call_count)

    def test_success_criteria_are_used_as_they_are(self):
        self.replies(self.verdicts(True))

        score, logs = self.score(
            trial=0, success_criteria=["The agent answers."])

        self.assertEqual(100.0, score)
        self.assertTrue(logs.startswith("1/1 success criteria met."))
        self.assertEqual(1, self.judge.generate.call_count)
        self.assertEqual({}, goalcompletionrate._PLAN_SUB_GOALS)

    def test_each_job_judge_and_plan_has_its_own_sub_goals(self):
        self.replies(self.sub_goals(["a"]), self.verdicts(True),
                     self.sub_goals(["b"]), self.verdicts(True),
                     self.sub_goals(["c"]), self.verdicts(True),
                     self.sub_goals(["d"]), self.verdicts(True))

        self.score(trial=0)
        self.score(trial=0, job_id="job-2")
        self.score(trial=0, model_config="other_judge")
        self.score(trial=0, plan="A different plan.")

        self.assertEqual(
            {("job-1", "fake_config", PLAN): ["a"],
             ("job-2", "fake_config", PLAN): ["b"],
             ("job-1", "other_judge", PLAN): ["c"],
             ("job-1", "fake_config", "A different plan."): ["d"]},
            goalcompletionrate._PLAN_SUB_GOALS)

    def test_a_bad_list_of_sub_goals_raises_and_is_not_kept(self):
        for reply, error in [
            ("not json", "Invalid JSON in response"),
            (json.dumps({"sub_goals": []}), "No sub-goals returned"),
            (json.dumps({"sub_goals": [{"goal": " "}]}),
             "No sub-goals returned"),
        ]:
            with self.subTest(reply=reply):
                self.replies(reply)
                with self.assertRaisesRegex(RuntimeError, error):
                    self.score(trial=0)
                self.assertEqual({}, goalcompletionrate._PLAN_SUB_GOALS)

        # The next trial asks the judge for the list again.
        self.replies(self.sub_goals(), self.verdicts(True, True))
        self.assertEqual(100.0, self.score(trial=1)[0])

    def test_a_missing_verdict_raises(self):
        self.replies(self.sub_goals(), self.verdicts(True))

        with self.assertRaisesRegex(
                RuntimeError, r"No verdict for sub-goals \[2\]"):
            self.score(trial=0)

    def test_the_oldest_sub_goals_are_dropped_above_the_limit(self):
        self.replies(self.sub_goals(["a"]), self.verdicts(True),
                     self.sub_goals(["b"]), self.verdicts(True))

        with patch.object(goalcompletionrate, "_MAX_PLAN_SUB_GOALS", 1):
            self.score(trial=0, job_id="job-1")
            self.score(trial=0, job_id="job-2")

        self.assertEqual(
            {("job-2", "fake_config", PLAN): ["b"]},
            goalcompletionrate._PLAN_SUB_GOALS)


class _FakeGeminiJudge:
    """A judge with the genai surface that JSON mode needs."""

    def __init__(self, reply, tools=None, base_prompt=""):
        self.client = object()
        self.base_prompt = base_prompt
        self._genai_tool_config = tools
        self.execs_per_minute = None
        self.semaphore = threading.Semaphore(1)
        self.max_attempts = 3
        self.reply = reply
        self.calls = []
        self.generate = MagicMock(return_value=reply)

    def _call_generate_content(self, **kwargs):
        self.calls.append(kwargs)
        return SimpleNamespace(text=self.reply, candidates=[])


class TestGoalCompletionJsonMode(unittest.TestCase):
    """A Gemini judge answers in JSON mode, which skips sanitize_sql."""

    def run_scorer(self, judge, **scenario_fields):
        scenario = {"conversation_plan": PLAN, **scenario_fields}
        with patch('scorers.goalcompletionrate.get_generator',
                   return_value=judge):
            scorer = GoalCompletionRate(
                {"model_config": "fake_config"}, global_models={})
            return scorer.compare(
                "", "", "", "", "", "", "", "",
                json.dumps({"conversation_history": "[]",
                            "scenario": scenario, "job_id": "job-1"}),
                "")

    def test_sub_goals_use_json_mode_and_keep_escapes(self):
        """Quotes and backslashes survive, so sanitize_sql did not run."""
        from scorers.prompt.goalcompletion import GOAL_COMPLETION_SCHEMA

        evidence = 'the agent said "done" in C:\\logs'
        judge = _FakeGeminiJudge(json.dumps({
            "sub_goals": [sub_goal("list", True, evidence),
                          sub_goal("validate", False, "never checked")],
            "summary": "",
        }), base_prompt="BASE ")

        score, reason = self.run_scorer(judge)

        self.assertEqual(50.0, score)
        self.assertIn(evidence, reason)
        judge.generate.assert_not_called()
        config = judge.calls[0]["config"]
        self.assertEqual("application/json", config.response_mime_type)
        # The judge model's default limit, which older models accept.
        self.assertIsNone(config.max_output_tokens)
        self.assertEqual(GOAL_COMPLETION_SCHEMA, config.response_schema)
        self.assertTrue(judge.calls[0]["contents"].startswith("BASE "))
        self.assertIn(PLAN, judge.calls[0]["contents"])

    def test_success_criteria_use_the_criteria_schema(self):
        from scorers.prompt.goalcompletion import (
            GOAL_COMPLETION_CRITERIA_SCHEMA)

        judge = _FakeGeminiJudge(json.dumps({
            "success_criteria": [criterion_verdict(1, True)],
            "summary": "",
        }))

        score, _ = self.run_scorer(judge, success_criteria=["Lists them"])

        self.assertEqual(100.0, score)
        self.assertEqual(GOAL_COMPLETION_CRITERIA_SCHEMA,
                         judge.calls[0]["config"].response_schema)

    def test_shared_sub_goals_use_their_schema_then_the_criteria_schema(self):
        from scorers.prompt.goalcompletion import (
            GOAL_COMPLETION_CRITERIA_SCHEMA, GOAL_COMPLETION_SUB_GOALS_SCHEMA)

        goalcompletionrate._PLAN_SUB_GOALS.clear()
        self.addCleanup(goalcompletionrate._PLAN_SUB_GOALS.clear)
        verdict = {"success_criteria": [criterion_verdict(1, True)]}
        judge = _FakeGeminiJudge("")
        judge._call_generate_content = MagicMock(side_effect=[
            SimpleNamespace(text=json.dumps(reply), candidates=[])
            for reply in ({"sub_goals": [{"goal": "Lists them"}]},
                          verdict, verdict)])

        scores = [self.run_scorer(judge, shared_sub_goals=True)[0]
                  for _ in range(2)]

        self.assertEqual([100.0, 100.0], scores)
        self.assertEqual(
            [GOAL_COMPLETION_SUB_GOALS_SCHEMA,
             GOAL_COMPLETION_CRITERIA_SCHEMA,
             GOAL_COMPLETION_CRITERIA_SCHEMA],
            [call.kwargs["config"].response_schema
             for call in judge._call_generate_content.call_args_list])

    def test_judge_with_tools_uses_generate(self):
        judge = _FakeGeminiJudge(
            json.dumps({"sub_goals": [sub_goal("a", True)]}),
            tools=[object()])

        score, _ = self.run_scorer(judge)

        self.assertEqual(100.0, score)
        judge.generate.assert_called_once()
        self.assertEqual([], judge.calls)

    def test_json_mode_call_error_raises(self):
        """generate_json logs the error and returns "", which must reach
        score.py as a judge error."""
        judge = _FakeGeminiJudge("")
        judge._call_generate_content = MagicMock(
            side_effect=RuntimeError("deadline exceeded"))

        with self.assertRaisesRegex(RuntimeError, "empty response"):
            self.run_scorer(judge)

    def test_json_mode_keeps_the_judge_rate_limit(self):
        judge = _FakeGeminiJudge(
            json.dumps({"sub_goals": [sub_goal("a", True)]}))
        judge.execs_per_minute = 30

        with patch('scorers.goalcompletionrate.rate_limit',
                   side_effect=lambda query, fn, *_: fn(*query)) as limit:
            score, _ = self.run_scorer(judge)

        self.assertEqual(100.0, score)
        _, _, execs_per_minute, semaphore, max_attempts = limit.call_args[0]
        self.assertEqual(30, execs_per_minute)
        self.assertIs(judge.semaphore, semaphore)
        self.assertEqual(3, max_attempts)


def summary_row(scores, metric="goal_completion"):
    from reporting.analyzer import analyze_result

    config = {"scorers": {metric: {"model_config": "fake_config"}}}
    _, summary_df = analyze_result(scores, config)
    return summary_df.set_index("metric_name").to_dict(orient="index")[metric]


def score_rows(metric, scores):
    return [
        {"id": str(i), "comparator": metric, "score": score,
         "generated_sql": "SELECT 1", "generated_error": None}
        for i, score in enumerate(scores)
    ]


class TestPartialCreditRollup(unittest.TestCase):

    def test_partial_scores_aggregate_as_partial_credit(self):
        row = summary_row(score_rows("goal_completion", [100.0, 66.7, 0.0]))

        # Exact match: 166.7 / 100 is 1.6669999999999998 without rounding.
        self.assertEqual(1.667, row["correct_results_count"])
        self.assertEqual(3, row["total_results_count"])

    def test_other_metrics_still_count_only_exact_passes(self):
        """Partial credit applies to goal_completion alone."""
        row = summary_row(
            score_rows("trajectory_matcher", [100.0, 66.7, 0.0]),
            metric="trajectory_matcher")

        self.assertEqual(1, row["correct_results_count"])

    def test_named_goal_completion_scorers_get_partial_credit(self):
        """Both forms that score.py accepts for a named scorer."""
        from reporting.analyzer import analyze_result

        for cfg in [{"type": "goal_completion", "model_config": "x"},
                    {"goal_completion": {"model_config": "x"}}]:
            with self.subTest(cfg=cfg):
                _, summary_df = analyze_result(
                    score_rows("my_goal", [100.0, 66.7, 0.0]),
                    {"scorers": {"my_goal": cfg}})
                row = summary_df.set_index("metric_name").loc["my_goal"]

                self.assertEqual(1.667, row["correct_results_count"])

    def test_multi_trial_prompts_are_credited_their_worst_trial(self):
        """Prompt-level rollup keeps the min() across trials that every other
        metric uses. A prompt gets the fraction its weakest trial earned."""
        scores = [
            {"id": f"p{prompt}t{trial}", "prompt_id": f"p{prompt}",
             "comparator": "goal_completion", "score": score,
             "generated_sql": "SELECT 1", "generated_error": None}
            for prompt, trials in enumerate([[100.0, 50.0], [100.0, 100.0]])
            for trial, score in enumerate(trials)
        ]

        row = summary_row(scores)

        self.assertEqual(1.5, row["correct_results_count"])
        self.assertEqual(2, row["total_results_count"])

    def test_service_summary_keeps_the_fraction(self):
        """eval_service used to int() the count, truncating 1.67 to 1."""
        from eval_service import _summary_count

        self.assertEqual(1.67, _summary_count(1.667))
        self.assertEqual(3, _summary_count(3.0))


if __name__ == '__main__':
    unittest.main()
