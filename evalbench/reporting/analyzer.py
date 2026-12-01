"""Analyze accuracy result from dataframe."""

import logging
import pandas as pd

# Metrics that score a fraction of a pass, not a pass/fail verdict. The analyzer
# sums their scores instead of counting exact 100s, so partial credit counts.
PARTIAL_CREDIT_METRICS = ("goal_completion",)

# Metrics that measure an amount, not a 0-100 score.
NUMERIC_METRICS = (
    "turn_count",
    "agent_steps",
    "end_to_end_latency",
    "tool_call_latency",
    "token_consumption",
    "tokens_processed",
    "effective_billed_tokens",
)

# LLM scorers that the summary does not report. The run stats skip them too.
QUALITATIVE_METRICS = ("behavioral_metrics", "parameter_analysis")

# The orchestrators that run agent scenarios.
AGENT_ORCHESTRATORS = ("agent", "geminicli")


def _partial_credit_names(scorers: dict) -> set[str]:
    """Returns the metric names that score partial credit.

    A named scorer counts if its `type`, or its nested config block, is a
    partial-credit metric, the same two forms that scorers/score.py accepts.
    """
    names = set(PARTIAL_CREDIT_METRICS)
    for key, cfg in (scorers.items() if isinstance(scorers, dict) else []):
        if not isinstance(cfg, dict):
            continue
        target = cfg.get("type") or next(
            (m for m in PARTIAL_CREDIT_METRICS if isinstance(cfg.get(m), dict)),
            None)
        if target in PARTIAL_CREDIT_METRICS:
            names.add(key)
            if cfg.get("scorer_name"):
                names.add(cfg["scorer_name"])
    return names


def _partial_credit_count(scores: pd.Series) -> float:
    """Returns 0-100 scores as a pass count, rounded to remove float noise."""
    return round(float(scores.sum()) / 100.0, 4)


def _scored_rows(df: pd.DataFrame) -> pd.DataFrame:
    """Returns the rows that have no agent error and no scorer error."""
    for col in ("generated_error", "comparison_error"):
        if col in df.columns:
            df = df[df[col].isna() | (df[col] == "")]
    return df


def _is_sub_comparator(comp: str, metric_name: str) -> bool:
    if comp == metric_name:
        return True
    if comp.startswith(f"{metric_name}_"):
        suffix = comp[len(metric_name) + 1:]
        return suffix.isdigit()
    return False


def _extract_base_metric_name(comp: str) -> str:
    """Extract base metric name from sub-comparator (e.g. 'rubric_0')."""
    if "_" in comp and comp.rsplit("_", 1)[1].isdigit():
        return comp.rsplit("_", 1)[0]
    return comp


def _resolve_metric_names_to_analyze(
    scorers: dict, df: pd.DataFrame
) -> list[str]:
    """Determine top-level metric names to analyze."""
    configured_scorers = [
        k.strip()
        for k in (scorers.keys() if isinstance(scorers, dict) else [])
        if k and k.strip() != "executable"
    ]

    metric_names = []

    # 1. Always include configured scorers so zero-result scorers are kept
    for key in configured_scorers:
        if key not in metric_names:
            metric_names.append(key)

    # 2. Add unconfigured comparators present in the DataFrame
    if "comparator" in df.columns:
        raw_comparators = [
            str(comp).strip() for comp in df["comparator"].dropna().unique()
            if comp and str(comp).strip() != "executable"
        ]
        for comp in raw_comparators:
            has_sub = any(
                _is_sub_comparator(comp, metric) for metric in metric_names
            )
            if not has_sub:
                base_name = _extract_base_metric_name(comp)
                if base_name not in metric_names:
                    metric_names.append(base_name)

    return metric_names


def analyze_one_metric(
    df: pd.DataFrame,
    metric_name: str,
    metric_score: int,
    execution: bool = False,
    num_scorers: int = 1,
    num_prompts: int = None,
    num_trials: int = None,
    partial_credit: bool | None = None,
    skip_unscored: bool = False,
) -> dict:
    """Analyze one metric from dataframe with flexibility.

    `partial_credit` defaults to whether `metric_name` is in
    PARTIAL_CREDIT_METRICS. If `skip_unscored` is set, a row with an agent
    error or a scorer error does not count as a pass or as a failure.
    """
    if partial_credit is None:
        partial_credit = metric_name in PARTIAL_CREDIT_METRICS
    num_scorers = max(1, num_scorers)

    if num_prompts is not None:
        original_df_size = (
            num_prompts * num_trials
            if (execution and num_trials is not None)
            else num_prompts
        )
    elif "prompt_id" in df.columns and not df["prompt_id"].isna().all():
        original_df_size = len(df["prompt_id"].dropna().unique())
    else:
        original_df_size = int(len(df) / num_scorers)

    if execution:
        df_exec = (
            df[df["generated_sql"].notna()]
            if "generated_sql" in df.columns
            else pd.DataFrame()
        )

        # Use prompt_id to count unique successful prompts if available
        has_prompt_id = (
            "prompt_id" in df_exec.columns
            and not df_exec["prompt_id"].isna().all()
        )
        if has_prompt_id:
            id_col = "prompt_id"
        else:
            id_col = "id"

        if df_exec.empty or id_col not in df_exec.columns:
            correct_results_count = 0
        elif (
            "comparator" in df_exec.columns
            and "returned_sql" in df_exec["comparator"].values
        ):
            has_score = "score" in df_exec.columns
            score_filter = (df_exec["score"] == 100) if has_score else False
            has_error = "generated_error" in df_exec.columns
            error_filter = (
                (df_exec["generated_error"].isna())
                | (df_exec["generated_error"] == "")
            ) if has_error else True
            correct_results_count = len(
                df_exec[
                    error_filter
                    & (df_exec["comparator"] == "returned_sql")
                    & score_filter
                ][id_col]
                .dropna()
                .drop_duplicates()
            )
        else:
            has_error = "generated_error" in df_exec.columns
            error_filter = (
                (df_exec["generated_error"].isna())
                | (df_exec["generated_error"] == "")
            ) if has_error else True
            correct_results_count = len(
                df_exec[error_filter][id_col]
                .dropna()
                .drop_duplicates()
            )
    else:
        df_metric = (
            df[
                df["comparator"].astype(str).apply(
                    lambda c: _is_sub_comparator(c, metric_name)
                )
            ]
            if "comparator" in df.columns
            else pd.DataFrame()
        )

        if df_metric.empty or "score" not in df_metric.columns:
            correct_results_count = 0
            if original_df_size == 0 and num_prompts is not None:
                original_df_size = num_prompts
            elif original_df_size == 0:
                original_df_size = len(df_metric)
        elif (
            "prompt_id" in df_metric.columns
            and not df_metric["prompt_id"].isna().all()
        ):
            # Aggregate at prompt level
            prompt_scores = df_metric.groupby("prompt_id")["score"].min()
            if partial_credit:
                correct_results_count = _partial_credit_count(prompt_scores)
            else:
                correct_results_count = len(
                    prompt_scores[prompt_scores == metric_score])
            original_df_size = len(prompt_scores)

            if original_df_size == 0 and num_prompts is not None:
                original_df_size = num_prompts
        else:
            if skip_unscored:
                df_metric = _scored_rows(df_metric)
            original_df_size = len(df_metric)
            # If every row is unscored, the total stays 0. There is no rate.
            if (original_df_size == 0 and num_prompts is not None
                    and not skip_unscored):
                original_df_size = num_prompts

            non_binary_metrics = [
                *NUMERIC_METRICS,
                # 0-100 grades: matching against 100 would report every
                # grade below it as a flat 0%.
                "dataset_quality",
                "tool_activation_faithfulness",
                "discoverability_coverage",
                "error_recovery_coverage",
                "composition_coverage",
                "cuj_diversity",
                "skills_best_practices",
            ]
            if metric_name in non_binary_metrics:
                # Error rows score 0. Leave them out of the average.
                if "generated_error" in df_metric.columns:
                    df_metric = df_metric[
                        df_metric["generated_error"].isna()
                        | (df_metric["generated_error"] == "")
                    ]
                avg_val = (
                    df_metric["score"].mean()
                    if (not df_metric.empty and "score" in df_metric.columns)
                    else 0.0
                )
                total_sum = (
                    df_metric["score"].sum()
                    if (not df_metric.empty and "score" in df_metric.columns)
                    else 0.0
                )

                unit = ""
                if "latency" in metric_name:
                    unit = " ms"
                elif "token" in metric_name:
                    unit = " tokens"
                elif "turn" in metric_name:
                    unit = " turns"
                elif "agent_steps" in metric_name:
                    unit = " steps"

                logging.info(f"{metric_name}: \tAverage = {avg_val:.2f}{unit}")
                return {
                    "metric_name": metric_name,
                    "metric_score": avg_val,
                    "correct_results_count": total_sum,
                    "total_results_count": original_df_size,
                }

            if partial_credit:
                correct_results_count = _partial_credit_count(
                    df_metric["score"])
            else:
                correct_results_count = len(
                    df_metric[df_metric["score"] == metric_score])

    percentage = (
        (correct_results_count / original_df_size * 100)
        if original_df_size > 0
        else 0.0
    )
    logging.info(
        f"{metric_name}: \t{correct_results_count}/{original_df_size} = "
        f"{round(percentage, 2)}%"
    )
    return {
        "metric_name": metric_name,
        "metric_score": metric_score,
        "correct_results_count": correct_results_count,
        "total_results_count": original_df_size,
    }


def analyze_result(
    scores,
    experiment_config: dict[str, str],
    num_prompts: int = None,
    num_trials: int = None,
):
    """Analyze accuracy result from dataframe."""
    summary_scores = []
    df = pd.DataFrame.from_dict(scores)

    # Ensure expected columns exist to avoid KeyErrors
    cols = ["generated_sql", "generated_error", "comparator", "score", "id"]
    for col in cols:
        if col not in df.columns:
            df[col] = None

    # Adjust num_prompts for agent/geminicli orchestrators
    orch = (
        experiment_config.get("orchestrator", "")
        if isinstance(experiment_config, dict)
        else ""
    )
    if orch in AGENT_ORCHESTRATORS:
        if "id" in df.columns and not df["id"].isna().all():
            unique_ids = len(df["id"].dropna().unique())
            if num_prompts is None or unique_ids > num_prompts:
                num_prompts = unique_ids
    # An agent trial with an agent error or a scorer error is unscored. On
    # the other paths, such an error is a failure, for example invalid SQL.
    skip_unscored = orch in AGENT_ORCHESTRATORS

    # The summary of an agent run counts each result row as one trial.
    summary_df = df
    if skip_unscored:
        # Without `prompt_id`, the trials of a scenario are not merged.
        summary_df = df.drop(columns=["prompt_id"], errors="ignore")
        # `num_prompts` already counts every trial row.
        num_trials = 1

    scorers = experiment_config["scorers"]
    num_scorers = len(scorers)
    partial_credit_names = _partial_credit_names(scorers)
    llm_metrics_list = [
        "goal_completion",
        "behavioral_metrics",
        "parameter_analysis",
        "skills_best_practices",
    ]

    metric_names_to_analyze = _resolve_metric_names_to_analyze(scorers, df)

    for metric_name in metric_names_to_analyze:
        metric_name = metric_name.strip()
        metric_score = 100

        if metric_name in llm_metrics_list:
            metric_df = df[df["comparator"] == metric_name]
            for _, row in metric_df.iterrows():
                row_id = row.get("id")
                header = f"--- {metric_name} Analysis"
                if pd.notna(row_id):
                    header += f" [id={row_id}]"
                header += " ---"
                logging.info(f"\n{header}")
                if pd.notna(row.get("comparison_logs")):
                    logging.info(f"{row['comparison_logs']}")
                elif pd.notna(row.get("comparison_error")):
                    logging.info(f"Error: {row['comparison_error']}")
                else:
                    logging.info("No analysis provided.")
            if metric_name in QUALITATIVE_METRICS:
                continue

        summary = analyze_one_metric(
            df=summary_df,
            metric_name=metric_name,
            metric_score=metric_score,
            num_scorers=num_scorers,
            num_prompts=num_prompts,
            num_trials=num_trials,
            partial_credit=metric_name in partial_credit_names,
            skip_unscored=skip_unscored,
        )
        summary_scores.append(summary)

    summary = analyze_one_metric(
        df=summary_df,
        metric_name="executable",
        metric_score=1,
        execution=True,
        num_scorers=num_scorers,
        num_prompts=num_prompts,
        num_trials=num_trials,
    )

    summary_scores.append(summary)
    summary_scores_df = pd.DataFrame.from_dict(summary_scores)

    existing_cols = [
        "generated_error",
        "comparator",
        "comparison_error",
        "generated_sql",
        "job_id",
        "id",
    ]
    # Filter to only existing columns before casting
    existing_cols = [col for col in existing_cols if col in df.columns]

    if existing_cols:
        df[existing_cols] = df[existing_cols].astype("string")

    return df, summary_scores_df
