"""
SkillsTrajectoryMatcher

Compares expected activated skills vs actual activated skill names.
Supports flexible coverage matching (when allow_extra_skills is True),
Jaccard set similarity (default), and strict Levenshtein sequence alignment.
"""
from typing import Tuple, Any, List
from scorers import comparator
import json


class SkillsTrajectoryMatcher(comparator.Comparator):
    """
    Compares expected_skills from scenario with accumulated_skills from execution.

    Reads golden/generated data from the eval_results context dict because
    skills data does not map to the generic golden_result/generated_result fields
    used by trajectory_matcher for tools.
    """

    def __init__(self, config: dict):
        self.name = "skills_trajectory"
        self.config = config
        self.enforce_order = config.get("enforce_order", False)
        self.allow_extra_skills = config.get("allow_extra_skills", False)
        self.ignore_prefix = config.get("ignore_prefix", "")

        if self.enforce_order and self.allow_extra_skills:
            raise ValueError(
                "Cannot set both 'enforce_order' and 'allow_extra_skills' to True."
            )

    def _levenshtein_distance(self, seq1: List[str], seq2: List[str]) -> int:
        n, m = len(seq1), len(seq2)
        if n == 0:
            return m
        if m == 0:
            return n

        dp = [[0] * (m + 1) for _ in range(n + 1)]
        for i in range(n + 1):
            dp[i][0] = i
        for j in range(m + 1):
            dp[0][j] = j

        for i in range(1, n + 1):
            for j in range(1, m + 1):
                cost = 0 if seq1[i - 1] == seq2[j - 1] else 1
                dp[i][j] = min(
                    dp[i - 1][j] + 1,
                    dp[i][j - 1] + 1,
                    dp[i - 1][j - 1] + cost
                )

        return dp[n][m]

    def _jaccard_similarity(self, set1: set, set2: set) -> float:
        intersection = len(set1 & set2)
        union = len(set1 | set2)
        return 1.0 if union == 0 else intersection / union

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
        if generated_error:
            return 0.0, f"Generation error: {generated_error}"

        # Extract context from eval_results (same pattern as ParameterAnalysis)
        try:
            context = (
                json.loads(generated_eval_result)
                if isinstance(generated_eval_result, str)
                else generated_eval_result
            )
        except (json.JSONDecodeError, TypeError):
            return 0.0, "Invalid or missing eval result context."

        if not isinstance(context, dict) or not isinstance(context.get("scenario", {}), dict):
            return 0.0, "Invalid or missing eval result context."

        expected = context.get("scenario", {}).get("expected_skills")
        actual = context.get("accumulated_skills")
        expected = [] if expected is None else expected
        actual = [] if actual is None else actual

        if not isinstance(expected, list) or not isinstance(actual, list):
            return 0.0, "Skills data must be lists."
        if any(not isinstance(skill, str) for skills in (expected, actual) for skill in skills):
            return 0.0, "Skill names must be strings."

        if self.ignore_prefix:
            prefix = self.ignore_prefix
            actual = [
                s[len(prefix):] if s.startswith(prefix) else s for s in actual
            ]

        if any(not skill.strip() for skills in (expected, actual) for skill in skills):
            return 0.0, "Skill names must be non-empty."

        if not expected and not actual:
            return 100.0, "Both expected and actual skill lists are empty."

        if not expected and self.allow_extra_skills:
            return 100.0, "No expected skills specified and extra skills are allowed."

        if self.enforce_order:
            distance = self._levenshtein_distance(expected, actual)
            max_len = max(len(expected), len(actual))
            normalized_score = max(
                0.0, 1.0 - (distance / max_len)) if max_len > 0 else 1.0
            score = normalized_score * 100.0
            return score, (
                f"Skills Sequence Alignment: {score:.2f} "
                f"(Distance: {distance}, Max: {max_len}). "
                f"Expected: {expected}, Actual: {actual}"
            )
        elif self.allow_extra_skills:
            expected_set = set(expected)
            actual_set = set(actual)
            matched = expected_set & actual_set
            similarity = len(matched) / len(expected_set)
            score = similarity * 100.0
            return score, (
                f"Skills Coverage (allow_extra_skills=True): {score:.2f}%. "
                f"Expected: {expected_set}, Actual: {actual_set}, Matched: {matched}"
            )
        else:
            similarity = self._jaccard_similarity(set(expected), set(actual))
            score = similarity * 100.0
            return score, (
                f"Skills Jaccard Similarity: {score:.2f}. "
                f"Expected: {set(expected)}, Actual: {set(actual)}"
            )
