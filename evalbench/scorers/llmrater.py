"""
LLMRater
In this comparison strategy, an LLM compares the golden execution results with the generated sql execution results.
It returns a score between 0 and 100, with a score of 100 for concrete positive cases,
where either there is a mismatch of columns names, extra relevant columns, or harmless unrequested sorting/limits in Generated SQL.

Evaluation rules given to LLM:
    1. Assume OUTPUT #1 is the gold standard and is ALWAYS correct.
    2. The order of columns in OUTPUT #2 does not matter.
    3. The order of rows in OUTPUT #2 does not matter UNLESS explicitly requested in the prompt.
    4. Allow slight variations due to differences in rounding or precision, for calculated values.
    5. The mapped column names might differ, do not make any assumptions based on them.

Run Configuration Options:
    1. model_config: Required
        - File that defines the configuration settings for the LLM model to be used in evaluation.
"""

from typing import Tuple
from generators.models import get_generator
from scorers import setmatcher
import logging

from scorers import comparator, sqlite_bridge
from .util import make_hashable, with_cache_execute
from util.config import load_yaml_config
from databases.util import get_cache_client

ERROR_CATEGORIZATION_PROMPT = """
You are an expert SQL evaluator. Your task is to analyze a "Generated SQL" query against a "Golden SQL" (ground truth) query and their respective execution results.

### Input Data
**NL Prompt:** {nl_prompt}
**Golden SQL:** {golden_sql}
**Golden Result:** {golden_execution_result}
**Generated SQL:** {generated_sql}
**Generated Result:** {generated_execution_result}

### Task
Compare the queries and results to identify specific errors in the Generated SQL. If the Generated SQL is functionally equivalent to the Golden SQL (even if syntax differs), mark it as correct.

### Error Taxonomy
If errors exist, categorize them using ONLY the following tags:

1. [EntityError] - Wrong table or entity was used.
2. [ValueLinkingError] - Wrong literal value (string/number) was used.
3. [ColumnLinkingError] - Wrong column was selected or used in a condition.
4. [OrderingError] - Sorting order (ASC/DESC) or column is incorrect (only flag if prompt explicitly requested sorting).
5. [InstructionError] - Failed to follow specific constraints in the prompt (e.g., "return top 5").
6. [IntentError] - Misinterpreted the user's fundamental request.
7. [DataTypesError] - Incorrect handling of data types (e.g., casting, dates).
8. [CountingError] - Aggregation or counting logic is flawed.
9. [FilterError] - Correct columns used, but wrong logical operator or filter condition.
10. [LogicError] - Fundamental logic flaw not covered by other categories (e.g., wrong join type).
11. [OtherError] - Any other error not covered by the above categories.

### Output Format
Provide your response in the following format:

**Reasoning:**
<Analyze the differences between the queries and results here>

**Tags & Explanations:**
<Tag 1>: <One-line explanation of the specific error>
<Tag 2>: <One-line explanation of the specific error>
"""


TOOL_ERROR_CATEGORIZATION_PROMPT = """
You are an expert AI Data Agent evaluator. In this evaluation, the agent does NOT generate raw SQL; instead, it invokes MCP tools. Your task is to analyze the agent's "MCP Tool Call Trajectory" and its returned "Generated Tool Result" (or error) against the "Golden SQL" and "Golden Result" (ground truth) for a user's natural language question.

### Input Data
**NL Prompt:** {nl_prompt}
**Golden SQL (Ground Truth):** {golden_sql}
**Golden Result:** {golden_execution_result}
**Agent MCP Tool Call Trajectory (No SQL Generated):** {generated_sql}
**Generated Tool Result:** {generated_execution_result}
**Tool Execution Error (if any):** {generated_error}

### Task
Compare the Golden Result and the Agent's MCP Tool Call Trajectory / Generated Tool Result to identify why the agent's tool call produced a different result or failed.

### Error Taxonomy
Categorize the failure using ONLY the following tags:

1. [ValueLinkingError] - Wrong parameter value, code, or ID was passed to a tool (e.g., a natural-language phrase instead of the value stored in the database, or the wrong ID).
2. [AmbiguityError] - An ambiguous entity or value was not clarified, or the wrong interpretation was chosen.
3. [EntityError] - Wrong MCP tool was selected for the user's question.
4. [FilterError] - Correct tool was called, but with missing or wrong filter arguments.
5. [OrderingError] - Sorting order or limit did not match the question's requirements.
6. [InstructionError] - Failed to follow specific constraints in the prompt.
7. [IntentError] - Misinterpreted the user's fundamental request.
8. [DataTypesError] - Incorrect parameter data type passed to the tool (e.g., string instead of integer ID).
9. [CountingError] - Aggregation or summary mismatch.
10. [OtherError] - Any other error not covered by the above categories.

### Output Format
Provide your response in the following format:

**Reasoning:**
<Analyze the agent's tool calls, parameter values, and why the returned result differed from the Golden Result>

**Tags & Explanations:**
<Tag 1>: <One-line explanation of the specific error>
"""

TOOL_LOGIC_COMPARISON_PROMPT = """
We are trying to answer this question by invoking MCP tools against a database:

QUESTION: {nl_prompt}

Golden SQL (Ground Truth):
{golden_sql}

Agent MCP Tool Call Trajectory (No SQL Generated):
{generated_sql}

Both the Golden SQL and the Agent's MCP tool call returned empty datasets. Evaluate whether the Agent's MCP tool selection and tool arguments are logically equivalent to the Golden SQL for answering the question.

FINAL QUESTION: Is the Agent's MCP tool call logically equivalent to the Golden SQL?
FINAL ANSWER: Choose ONLY ONE
- EQUIVALENT -- The Agent called the appropriate MCP tool with arguments matching the Golden SQL's intent.
- NOT_EQUIVALENT -- The Agent called the wrong tool, passed wrong parameter values, or failed to call a query tool.
"""

SQL_LOGIC_COMPARISON_PROMPT = """
We are trying to answer this question by querying a database:

QUESTION: {nl_prompt}

Golden SQL (Ground Truth):
{golden_sql}

Generated SQL:
{generated_sql}

Both queries returned empty datasets, likely due to lack of test data. Therefore, you must evaluate the queries based on their SQL logic.

Thinking step by step, compare the two SQL queries and look for differences in logic and structure.
Here are steps to follow:

1. Analyze the QUESTION: Does it explicitly ask for a specific sorting order or limit?
2. Compare SQL Logic: Ensure that the Generated SQL implements the same logical operations (joins, filters, aggregations) as the Golden SQL to answer the question.
3. Handle Variations: Allow slight variations in syntax if the logic remains equivalent.

RULES & RELAXED EVALUATION CRITERIA - These MUST be strictly followed:

1. Assume the Golden SQL is correct in its core logic.
2. The mapped column names/aliases might differ, do not make any assumptions based on them.
3. Do NOT penalize the Generated SQL if it differs from the Golden SQL for ANY of the following reasons:
    - Column/Row Order: Differences in column names, column order, or row order when no requirements are specified in the QUESTION.
    - Rounding: Differences in integer/decimal rounding or precision when the QUESTION lacks specific guidelines.
    - Ambiguous Limit: The QUESTION asks for "top/highest" or "bottom/lowest" entries but doesn't specify a concrete limit, leading to different numbers of entries.
    - Entity Representation: The QUESTION asks for a list of items but doesn't specify IDs or names, leading one output to return IDs and the other names.
    - Extra Columns: The Generated SQL has a small number of extra columns that are not explicitly excluded and don't render the overall result incorrect.

FINAL QUESTION: Is the Generated SQL logically equivalent to the Golden SQL?
FINAL ANSWER: Choose ONLY ONE
- EQUIVALENT -- The Generated SQL is logically equivalent to the Golden SQL and correctly handles the question (or differences fall under the acceptable relaxed criteria).
- NOT_EQUIVALENT -- The Generated SQL has logical flaws, missing conditions, or incorrect structure compared to the Golden SQL.
"""

DATA_COMPARISON_PROMPT = """
We are trying to answer this question by querying a database:

QUESTION: {nl_prompt}

The correct answer to this question is:

OUTPUT #1 (Gold Standard):

{golden_execution_result}


We get the following answer from a generated query:

OUTPUT #2 (Generated Result):

{generated_execution_result}


Thinking step by step, compare the two outputs and look for differences in data and presentation.
Here are steps to follow:

1. Analyze the QUESTION: Does it explicitly ask for a specific sorting order (e.g., "ordered by date", "top 5")? Does it explicitly ask for a limit?
2. Column Mapping: Ensure that every column in OUTPUT #1 has a corresponding column in OUTPUT #2 that represents the same information. OUTPUT #2 is allowed to have additional descriptive columns.
3. Data Comparison: Compare the data within each mapped column pair.
4. Row Order: Ignore differences in row order UNLESS the QUESTION explicitly requested a specific sorting. Treat the data as unordered sets if no order is specified.
5. Extra Rows: If OUTPUT #2 has extra rows but contains all of OUTPUT #1, evaluate if the extra rows violate the prompt's constraints. If the prompt was ambiguous about limits (e.g. "Identify the MSA with the highest growth" and the model returns a ranked list instead of a single row), treating it as EXTRA_INFORMATION is acceptable and correct.

RULES & RELAXED EVALUATION CRITERIA - These MUST be strictly followed:

1. Assume OUTPUT #1 is the gold standard and its core data values are ALWAYS mathematically/logically correct.
2. The mapped column names might differ, do not make any assumptions based on them.
3. Do NOT penalize OUTPUT #2 if it differs from OUTPUT #1 for ANY of the following reasons:
    - Column/Row Order: Differences in column names, column order, or row order when no requirements are specified in the QUESTION.
    - Rounding: Differences in integer/decimal rounding or precision when the QUESTION lacks specific guidelines.
    - Ambiguous Limit: The QUESTION asks for "top/highest" or "bottom/lowest" entries but doesn't specify a concrete limit, leading to different numbers of entries.
    - Entity Representation: The QUESTION asks for a list of items but doesn't specify IDs or names, leading one output to return IDs and the other names.
    - Extra Columns: OUTPUT #2 has a small number of extra columns that are not explicitly excluded and don't render the overall result incorrect.

FINAL QUESTION: Does OUTPUT #2 provide the same information as OUTPUT #1?
FINAL ANSWER: Choose ONLY ONE
- INFORMATION_MATCHES -- OUTPUT #1 and OUTPUT #2 provide the same core information (or differences fall under the acceptable relaxed criteria).
- MISSING_INFORMATION -- Something important requested by the QUESTION is missing from OUTPUT #2 (e.g. data points dropped, missing expected columns).
- EXTRA_INFORMATION -- OUTPUT #2 includes the correct answer but added non-harmful extra relevant columns, or harmless extra rows due to an ambiguous limit/sorting constraint in the QUESTION.
- INCORRECT_INFORMATION -- OUTPUT #2 contains mathematically or logically incorrect data, wrong aggregations, bad joins, missing expected rows, or violates explicit constraints in the QUESTION.
"""


class LLMRater(comparator.Comparator):
    """
    LLMRater class implements the Comparator base class.

    Attributes:
        1. name: Name of the comparator. Set to "llmrater"
        2. model_config: File that defines the configuration settings for the LLM model used in evaluation.
    """

    def __init__(self, config: dict, global_models):
        self.name = "llmrater"
        self.set_match_checker = setmatcher.SetMatcher({})
        self.cache_client = get_cache_client(config)
        self.model_config = config.get("model_config") or ""
        if not self.model_config:
            raise ValueError("model_config is required for LLM Rater")
        self.model = get_generator(global_models, self.model_config)
        self.hybrid_ground_truth = config.get("hybrid_ground_truth", False)

        # Derive SQLite database directory from database_configs list.
        self.sqlite_db_dir = ""
        for db_cfg_path in config.get("database_configs", []):
            db_cfg = load_yaml_config(db_cfg_path)
            if db_cfg and db_cfg.get("db_type") == "sqlite":
                self.sqlite_db_dir = db_cfg.get("database_path", "")
                break

    def _is_exact_match(
        self,
        nl_prompt: str,
        golden_query: str,
        query_type: str,
        golden_execution_result: list,
        golden_eval_result: str,
        golden_error: str,
        generated_query: str,
        generated_execution_result: list,
        generated_eval_result: str,
        generated_error: str,
    ):
        score, _ = self.set_match_checker.compare(
            nl_prompt,
            golden_query,
            query_type,
            golden_execution_result,
            golden_eval_result,
            golden_error,
            generated_query,
            generated_execution_result,
            generated_eval_result,
            generated_error,
        )
        return score == 100

    def _inference_without_caching(self, prompt):
        if self.model is None:
            raise RuntimeError("Model not initialized")
        return self.model.generate(prompt)

    @staticmethod
    def take_n_uniques(output_list: list, n: int) -> list:
        """Takes n number of unique (non duplicate) values from the output list.

        Args:
          output_list: The execution output result set
          n: Max number of unique values needed.

        Returns:
          The execution output result set without duplicates in a size of n values or less.
        """
        seen_dicts = set()
        new_list = []
        for d in (output_list or []):
            # Convert the dictionary to a hashable frozenset for efficient lookup
            t = frozenset((k, make_hashable(v)) for k, v in d.items())
            if t not in seen_dicts:
                seen_dicts.add(t)
                new_list.append(d)
                if len(new_list) == n:
                    break
        return new_list

    def compare(
        self,
        nl_prompt: str,
        golden_query: str,
        query_type: str,
        golden_execution_result: list,
        golden_eval_result: str,
        golden_error: str,
        generated_query: str,
        generated_execution_result: list,
        generated_eval_result: str,
        generated_error: str,
        database: str = "",
        **kwargs,
    ) -> Tuple[float, str]:
        golden_execution_result = golden_execution_result or []
        generated_execution_result = generated_execution_result or []
        is_empty_results = len(golden_execution_result) == 0 and len(generated_execution_result) == 0

        if not is_empty_results and self._is_exact_match(
            nl_prompt,
            golden_query,
            query_type,
            golden_execution_result,
            golden_eval_result,
            golden_error,
            generated_query,
            generated_execution_result,
            generated_eval_result,
            generated_error,
        ):
            return 100, "Skipped. Exact Match was found."

        if golden_error:
            # If using hybrid judge, fetch ground truth from SQLite when BQ
            # fails on golden query syntax (e.g. SQLite functions in reference
            # queries).
            if self.hybrid_ground_truth:
                logging.info(
                    "Hybrid ground truth: BQ golden query failed, resolving "
                    "from SQLite reference. query=%s",
                    golden_query,
                )
                golden_execution_result = (
                    sqlite_bridge.get_sqlite_ground_truth(
                        golden_query, database, self.sqlite_db_dir
                    )
                )
            else:
                return 0, "Golden query failed to execute."
        is_mcp_tool_eval = isinstance(generated_query, str) and (
            generated_query.startswith("[MCP Tool Calls]")
            or not golden_query
        )
        if generated_error:
            base_err_msg = f"Generated query failed to execute: {generated_error}"
            if is_mcp_tool_eval:
                err_prompt = TOOL_ERROR_CATEGORIZATION_PROMPT.format(
                    nl_prompt=nl_prompt,
                    golden_sql=golden_query or "N/A (judged on tool output)",
                    golden_execution_result=self.take_n_uniques(
                        golden_execution_result, 50
                    ),
                    generated_sql=generated_query,
                    generated_execution_result=generated_execution_result,
                    generated_error=generated_error,
                )
                try:
                    err_analysis = (
                        with_cache_execute(
                            err_prompt,
                            self.model_config,
                            self._inference_without_caching,
                            self.cache_client,
                        )
                        if self.cache_client
                        else self._inference_without_caching(err_prompt)
                    )
                    return 0, f"{base_err_msg}\nError analysis:\n\n{err_analysis}"
                except Exception as e:
                    logging.warning("LLMRater error analysis failed: %s", e)
            return 0, "Generated query failed to execute."

        only_first_n = 50

        golden_execution_result = self.take_n_uniques(
            golden_execution_result, only_first_n
        )
        generated_execution_result = self.take_n_uniques(
            generated_execution_result, only_first_n
        )

        if is_empty_results:
            if is_mcp_tool_eval:
                prompt = TOOL_LOGIC_COMPARISON_PROMPT.format(
                    nl_prompt=nl_prompt,
                    golden_sql=golden_query or "N/A",
                    generated_sql=generated_query,
                )
            else:
                prompt = SQL_LOGIC_COMPARISON_PROMPT.format(
                    nl_prompt=nl_prompt,
                    golden_sql=golden_query,
                    generated_sql=generated_query,
                )
        else:
            prompt = DATA_COMPARISON_PROMPT.format(
                nl_prompt=nl_prompt,
                golden_execution_result=golden_execution_result,
                generated_execution_result=generated_execution_result,
            )

        logging.debug("\n --------- prompt:   --------- \n %s ", prompt)

        if self.cache_client:
            response = with_cache_execute(
                prompt,
                self.model_config,
                self._inference_without_caching,
                self.cache_client,
            )
        else:
            response = self._inference_without_caching(prompt)

        logging.debug(
            "\n --------- llm_rater_output:   --------- \n %s ", response)

        # Scoring Logic
        if is_empty_results:
            score = 100 if "EQUIVALENT" in response and "NOT_EQUIVALENT" not in response else 0
        else:
            score = (
                100
                if ("INFORMATION_MATCHES" in response or "EXTRA_INFORMATION" in response)
                else 0
            )

        if score == 0:
            if is_mcp_tool_eval:
                prompt = TOOL_ERROR_CATEGORIZATION_PROMPT.format(
                    nl_prompt=nl_prompt,
                    golden_sql=golden_query or "N/A (judged on tool output)",
                    golden_execution_result=golden_execution_result,
                    generated_sql=generated_query,
                    generated_execution_result=generated_execution_result,
                    generated_error=generated_error or "None",
                )
            else:
                prompt = ERROR_CATEGORIZATION_PROMPT.format(
                    nl_prompt=nl_prompt,
                    golden_sql=golden_query,
                    golden_execution_result=golden_execution_result,
                    generated_sql=generated_query,
                    generated_execution_result=generated_execution_result,
                )
            if self.cache_client:
                error_categorization_response = with_cache_execute(
                    prompt,
                    self.model_config,
                    self._inference_without_caching,
                    self.cache_client,
                )
            else:
                error_categorization_response = self._inference_without_caching(
                    prompt)

            response += "\nError analysis:\n\n" + error_categorization_response

        return score, response
