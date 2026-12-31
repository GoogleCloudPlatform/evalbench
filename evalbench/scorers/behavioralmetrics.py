from typing import Tuple, Any
from scorers import comparator
from generators.models import get_generator
from .prompt.behavioralmetrics import BEHAVIORAL_METRICS_PROMPT
import json
import re


class BehavioralMetrics(comparator.Comparator):
    """
    Evaluates both Hallucination Rate and Clarification Rate
    in a single LLM pass.
    """

    def __init__(self, config: dict, global_models):
        self.name = "behavioral_metrics"
        self.model_config = config.get("model_config") or ""
        if not self.model_config:
            raise ValueError("model_config is required for BehavioralMetrics")
        self.model = get_generator(global_models, self.model_config)
        self.include_tool_calls = config.get("include_tool_calls", False)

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

        from .util import filter_conversation_history_json

        history_list = context.get("conversation_history", [])
        formatted_history = filter_conversation_history_json(
            history_list, include_tool_calls=self.include_tool_calls
        )

        scenario = context.get("scenario", {})
        conversation_plan = scenario.get("conversation_plan", "")

        prompt = BEHAVIORAL_METRICS_PROMPT.format(
            conversation_plan=conversation_plan,
            conversation_history=formatted_history
        )

        # A judge error or a malformed reply raises, so score.py records it in
        # comparison_error. It must not look like a judged score.
        response = self.model.generate(prompt)
        response_text = getattr(
            response, 'stdout', response) if response else ""
        if not response_text:
            raise RuntimeError(
                "behavioral_metrics judge returned an empty response (see logs)")
        if not isinstance(response_text, str):
            raise RuntimeError("Failed to parse LLM evaluation response.")

        hallucination_match = re.search(
            r'Hallucination Count:\s*(\d+)', response_text)
        clarification_match = re.search(
            r'Clarification Count:\s*(\d+)', response_text)
        if not hallucination_match or not clarification_match:
            raise RuntimeError(
                "Missing hallucination or clarification count in response: "
                f"{response_text[:200]}")
        hallucinations = int(hallucination_match.group(1))
        clarifications = int(clarification_match.group(1))

        # Baseline score starts at 100 and drops per hallucination
        # (e.g. 50pts) and clarification (e.g. 20pts)
        penalty = (hallucinations * 50) + (clarifications * 20)
        score = max(0.0, 100.0 - penalty)
        return score, response_text
