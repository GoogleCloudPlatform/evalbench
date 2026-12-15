from typing import Tuple, Any
import logging
from scorers import comparator
from generators.models import get_generator
from util.rate_limit import rate_limit
from .prompt.goalcompletion import (
    GOAL_COMPLETION_CRITERIA_SCHEMA,
    GOAL_COMPLETION_SCHEMA,
    GOAL_COMPLETION_SUB_GOALS_SCHEMA,
    build_goal_completion_prompt,
    build_sub_goals_prompt,
)
from .util import (
    extract_json,
    filter_conversation_history_json,
    generate_json,
    supports_json_mode,
)
import json
import threading

# The sub-goals that the judge made from a plan, for multi-trial runs. The key
# is the job id, the model config of the judge, and the plan. Above the limit,
# the oldest entry is dropped, so a process that runs many jobs, such as the
# eval server, does not keep all. The lock is for threads that run at the same
# time.
_PLAN_SUB_GOALS: dict[tuple, list[str]] = {}
_PLAN_SUB_GOALS_IN_FLIGHT: dict[tuple, threading.Event] = {}
_PLAN_SUB_GOALS_LOCK = threading.Lock()
_MAX_PLAN_SUB_GOALS = 10000


def _is_met(value: Any) -> bool:
    if isinstance(value, str):
        return value.strip().lower() == "true"
    return value is True


def _criteria_list(value: Any) -> list[str]:
    """Returns the non-blank items of the optional `success_criteria` field.

    A bare string counts as one criterion. Whitespace inside a criterion
    collapses to single spaces, so each criterion fits on one prompt line.
    """
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        if value is not None:
            logging.warning(
                f"Ignored success_criteria that is not a list: {value!r}")
        return []
    criteria = []
    for item in value:
        if isinstance(item, str) and item.strip():
            criteria.append(" ".join(item.split()))
        elif item is not None:
            logging.warning(
                f"Ignored success criterion that is not a string: {item!r}")
    return criteria


def _match_verdicts(items: Any, count: int) -> Tuple[list, list]:
    """Pairs the judge's verdicts with the criteria by 1-based `index`.

    A verdict without an `index` takes its position in the list. If two
    verdicts share an index, the first one is used.

    Returns:
      The verdicts in criteria order, and the 1-based numbers of the criteria
      that have no verdict.
    """
    by_index = {}
    for position, item in enumerate(items if isinstance(items, list) else [], 1):
        if not isinstance(item, dict):
            continue
        try:
            index = int(item.get("index", position))
        except (TypeError, ValueError):
            continue
        if 1 <= index <= count:
            by_index.setdefault(index, item)
    missing = [i for i in range(1, count + 1) if i not in by_index]
    return [by_index.get(i) for i in range(1, count + 1)], missing


def _records_tool_calls(history: Any) -> bool:
    """Returns True if any agent turn in `history` has a `tool_calls` list.

    Some harnesses, such as agy_cli, do not record tool calls.
    """
    if isinstance(history, str):
        try:
            history = json.loads(history)
        except (json.JSONDecodeError, TypeError):
            return False
    for turn in history if isinstance(history, list) else []:
        agent = turn.get("agent") if isinstance(turn, dict) else None
        if isinstance(agent, str):
            try:
                agent = json.loads(agent)
            except (json.JSONDecodeError, TypeError):
                continue
        if isinstance(agent, dict) and isinstance(agent.get("tool_calls"), list):
            return True
    return False


class GoalCompletionRate(comparator.Comparator):
    """
    Evaluates whether the agent accomplished the conversation plan's intent.

    The score is the share of goals the agent met. By default, the judge splits
    `conversation_plan` into sub-goals. If the scenario sets the optional
    `success_criteria` list, the judge rules on those criteria instead.

    If a scenario without `success_criteria` runs in more than one trial, the
    judge makes the sub-goals from the plan alone and rules on the same
    sub-goals in each trial, so the scores of the trials can be compared.
    """

    def __init__(self, config: dict, global_models):
        self.name = "goal_completion"
        self.model_config = config.get("model_config") or ""
        if not self.model_config:
            raise ValueError("model_config is required for GoalCompletionRate")
        self.model = get_generator(global_models, self.model_config)
        self.include_tool_calls = config.get("include_tool_calls", False)

    def _generate(self, prompt: str, schema: dict) -> str:
        """Returns the judge's raw reply.

        Uses Gemini JSON mode (`generate_json`) if the judge supports it and
        has no tools, because JSON mode cannot call tools. Otherwise uses
        `model.generate`. JSON mode uses temperature 0. `model.generate` uses
        the judge model's default temperature.
        """
        model = self.model
        if (not supports_json_mode(model)
                or getattr(model, "_genai_tool_config", None)):
            response = model.generate(prompt)
            return getattr(response, "stdout", response) if response else ""
        # generate_json skips QueryGenerator.generate, so apply its rate limit.
        # Some judges cap output below 65536 and reject a higher limit, so use
        # the model's default.
        return rate_limit(
            (getattr(model, "base_prompt", "") + prompt, schema),
            lambda p, s: generate_json(model, p, s, max_output_tokens=None),
            model.execs_per_minute,
            model.semaphore,
            model.max_attempts,
        )

    def _judge_json(self, prompt: str, schema: dict) -> Tuple[dict, str]:
        """Returns the judge's reply as JSON data and as raw text.

        A judge error or a malformed reply raises, so score.py records it in
        comparison_error and the viewer shows it. It must not look like a
        judged score of 0.
        """
        response_text = self._generate(prompt, schema)
        if not response_text:
            raise RuntimeError(
                "goal_completion judge returned an empty response (see logs)")
        if not isinstance(response_text, str):
            raise RuntimeError("Failed to parse LLM evaluation response.")
        try:
            return extract_json(response_text), response_text
        except ValueError as e:
            raise RuntimeError(
                f"Invalid JSON in response: {response_text[:200]}") from e

    def _plan_sub_goals(self, job_id: Any, conversation_plan: Any) -> list[str]:
        """Returns the sub-goals that the judge makes from the plan alone.

        The judge makes the list one time for a plan in a job. Concurrent
        calls for the same key wait for the in-flight call to finish.
        """
        # The plan can be a list, and a key must be hashable.
        key = (job_id, self.model_config, str(conversation_plan))
        while True:
            with _PLAN_SUB_GOALS_LOCK:
                sub_goals = _PLAN_SUB_GOALS.get(key)
                if sub_goals:
                    return sub_goals
                in_flight = _PLAN_SUB_GOALS_IN_FLIGHT.get(key)
                if in_flight is None:
                    in_flight = threading.Event()
                    _PLAN_SUB_GOALS_IN_FLIGHT[key] = in_flight
                    break
            in_flight.wait()

        try:
            data, response_text = self._judge_json(
                build_sub_goals_prompt(conversation_plan),
                GOAL_COMPLETION_SUB_GOALS_SCHEMA)
            sub_goals = _criteria_list([
                sg.get("goal") for sg in (data.get("sub_goals") or [])
                if isinstance(sg, dict)])
            if not sub_goals:
                raise RuntimeError(
                    f"No sub-goals returned: {response_text[:200]}")
            with _PLAN_SUB_GOALS_LOCK:
                sub_goals = _PLAN_SUB_GOALS.setdefault(key, sub_goals)
                if len(_PLAN_SUB_GOALS) > _MAX_PLAN_SUB_GOALS:
                    del _PLAN_SUB_GOALS[next(iter(_PLAN_SUB_GOALS))]
            logging.info(
                "goal_completion sub-goals for all trials of the plan %r: %s",
                conversation_plan, sub_goals)
            return sub_goals
        finally:
            with _PLAN_SUB_GOALS_LOCK:
                if _PLAN_SUB_GOALS_IN_FLIGHT.get(key) is in_flight:
                    del _PLAN_SUB_GOALS_IN_FLIGHT[key]
                in_flight.set()

    def compare(
        self,
        nl_prompt: Any,
        golden_query: Any,
        query_type: Any,
        golden_execution_result: Any,
        golden_eval_result: Any,
        golden_error: Any,
        generated_query: Any,
        generated_execution_result: Any,
        generated_eval_result: Any,
        generated_error: Any,
    ) -> Tuple[float, str]:

        if not generated_eval_result:
            return 0.0, "No eval result context passed."

        try:
            context = (
                json.loads(generated_eval_result)
                if isinstance(generated_eval_result, str)
                else generated_eval_result
            )
        except json.JSONDecodeError:
            return 0.0, "Invalid JSON in eval result context."

        history_list = context.get("conversation_history", [])
        formatted_history = filter_conversation_history_json(
            history_list, include_tool_calls=self.include_tool_calls
        )

        scenario = context.get("scenario", {})
        conversation_plan = scenario.get("conversation_plan", "")
        success_criteria = _criteria_list(scenario.get("success_criteria"))
        if not success_criteria and not str(conversation_plan or "").strip():
            raise ValueError("The scenario has no conversation_plan or "
                             "success_criteria to grade.")
        # The evaluator sets `shared_sub_goals` if the scenario runs in more
        # than one trial. The key of the stored sub-goals needs a job id.
        # Without one, each trial makes its own sub-goals.
        job_id = context.get("job_id")
        from_plan = bool(
            not success_criteria and scenario.get("shared_sub_goals")
            and job_id)
        if from_plan:
            success_criteria = self._plan_sub_goals(job_id, conversation_plan)

        prompt = build_goal_completion_prompt(
            conversation_plan=conversation_plan,
            conversation_history=formatted_history,
            success_criteria=success_criteria,
            # With no tool calls to check, the judge must use the agent's report.
            include_tool_calls=(self.include_tool_calls
                                and _records_tool_calls(history_list)),
        )

        data, response_text = self._judge_json(
            prompt,
            GOAL_COMPLETION_CRITERIA_SCHEMA if success_criteria
            else GOAL_COMPLETION_SCHEMA,
        )

        if success_criteria:
            label = "sub-goals" if from_plan else "success criteria"
            verdicts, missing = _match_verdicts(
                data.get("success_criteria"), len(success_criteria))
            if missing:
                raise RuntimeError(
                    f"No verdict for {label} {missing}: "
                    f"{response_text[:200]}")
            goals = [
                (criterion, _is_met(v.get("met")), v.get("reasoning", ""))
                for criterion, v in zip(success_criteria, verdicts)
            ]
        else:
            goals = [
                (sg.get("goal", ""), _is_met(sg.get("met")),
                 sg.get("reasoning", ""))
                for sg in (data.get("sub_goals") or [])
                if isinstance(sg, dict)
            ]
            if not goals:
                raise RuntimeError(
                    f"No sub-goals returned: {response_text[:200]}")
            label = "sub-goals"

        met_count = sum(1 for _, met, _ in goals if met)
        score = round(100.0 * met_count / len(goals), 1)

        lines = [f"{met_count}/{len(goals)} {label} met."]
        for goal, met, reasoning in goals:
            status = "MET" if met else "UNMET"
            lines.append(f"[{status}] {goal} — {reasoning}")

        summary = data.get("summary", "")
        if summary:
            lines.append(f"Summary: {summary}")
        return score, "\n".join(lines)
