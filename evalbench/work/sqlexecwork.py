"""Work is the base class for all work items."""

from typing import Any
from databases import DB
from work import Work
from util.sanitizer import sanitize_sql
from queue import Queue
import json
import logging
import sqlparse
import traceback
import datetime
from decimal import Decimal


def _align_tool_result_types(
    generated_rows: Any, golden_rows: Any
) -> list[dict[str, Any]]:
    """Aligns JSON-deserialized MCP tool row types with Python DB driver types (e.g. Decimal, date)."""
    if not isinstance(generated_rows, list):
        return []
    if not isinstance(golden_rows, list) or not golden_rows:
        return generated_rows
    sample_golden = golden_rows[0]
    if not isinstance(sample_golden, dict):
        return generated_rows

    aligned: list[dict[str, Any]] = []
    for row in generated_rows:
        if not isinstance(row, dict):
            aligned.append(row)
            continue
        new_row = dict(row)
        for col, val in list(new_row.items()):
            if val is None or col not in sample_golden:
                continue
            g_val = sample_golden[col]
            if isinstance(g_val, Decimal) and not isinstance(val, Decimal):
                try:
                    new_row[col] = Decimal(str(val))
                except Exception:
                    pass
            elif isinstance(g_val, float) and isinstance(val, (int, str, Decimal)):
                try:
                    new_row[col] = float(val)
                except Exception:
                    pass
            elif (
                isinstance(g_val, datetime.date)
                and not isinstance(g_val, datetime.datetime)
                and isinstance(val, str)
            ):
                try:
                    new_row[col] = datetime.date.fromisoformat(val[:10])
                except Exception:
                    pass
        aligned.append(new_row)
    return aligned


def validate_and_normalize_execution_result(
    result: Any, connector_name: str = ""
) -> list[dict[str, Any]]:
    """Enforces the EvalBench execution result contract at the boundary.

    The contract requires that query execution returns a list of dictionaries,
    where each dictionary represents a row mapping column name to column value:
    list[dict[str, Any]].

    - None or empty sequence is normalized to an empty list [].
    - Non-empty sequence must contain dict rows; otherwise TypeError is raised to fail fast.
    """
    if result is None:
        return []
    if not isinstance(result, (list, tuple)):
        raise TypeError(
            f"Connector '{connector_name}' execute() returned invalid result type "
            f"'{type(result).__name__}'. Expected list[dict[str, Any]]."
        )
    if not result:
        return []

    for i, row in enumerate(result):
        if not isinstance(row, dict):
            raise TypeError(
                f"Connector '{connector_name}' execute() returned row {i} of type "
                f"'{type(row).__name__}': {row!r}. "
                "Each row must be a dict mapping column name to value (dict[str, Any]). "
                "If using a database cursor that yields tuples, convert each row with dict(zip(column_names, row))."
            )
    return list(result)


class SQLExecWork(Work):
    """SQLExecWork Generates SQL from the generator."""

    def __init__(
        self,
        db: DB,
        experiment_config: dict,
        eval_result: dict,
        db_queue: Queue,
    ):
        self.db = db
        self.experiment_config = experiment_config
        self.eval_result = eval_result
        self.db_queue = db_queue

    def run(self, work_config: Any = None) -> dict:
        try:
            return self._run_inner(work_config)
        finally:
            self.db_queue.put(self.db)

    def _run_inner(self, work_config: Any = None) -> dict:
        """Runs the work item.

        Args:
          work_config:

        Returns:

        """
        generated_result = None
        generated_eval_result = None
        generated_error = None
        golden_result = None
        golden_eval_result = None
        golden_error = None

        query_type = self.eval_result["query_type"]
        eval_query = self._get_eval_query()
        preprocess_sql = self._get_preprocess_sql_query()
        golden_sql = self._get_golden_sql()

        if golden_sql:
            golden_result, golden_eval_result, golden_error = (
                self._evaluate_execution_results(
                    golden_sql,
                    preprocess_sql,
                    eval_query,
                    query_type,
                    is_golden=True,
                )
            )
        elif self.eval_result.get("golden_result") is not None:
            golden_result = self.eval_result.get("golden_result")
        elif isinstance(self.eval_result.get("other"), dict) and "golden_result" in self.eval_result["other"]:
            raw_gr = self.eval_result["other"]["golden_result"]
            golden_result = json.loads(raw_gr) if isinstance(raw_gr, str) else raw_gr

        if self.eval_result.get("tool_result_precomputed"):
            generated_error = self.eval_result.get("generated_error")
            generated_eval_result = self.eval_result.get("eval_results")
            raw_gen_res = self.eval_result.get("generated_result")
            if generated_error is None:
                generated_result = _align_tool_result_types(
                    validate_and_normalize_execution_result(
                        raw_gen_res, "mcp_tool"
                    ),
                    golden_result,
                )
            else:
                generated_result = []
            self.eval_result["sanitized_sql"] = self.eval_result.get(
                "generated_sql"
            )
        elif (
            self.eval_result["sql_generator_error"] is None
            and self.eval_result.get("generated_sql")
        ):
            sanitized_generated_sql = self._sanitize_sql()
            if sanitized_generated_sql:
                generated_result, generated_eval_result, generated_error = (
                    self._evaluate_execution_results(
                        sanitized_generated_sql,
                        preprocess_sql,
                        eval_query,
                        query_type,
                        is_golden=False,
                    )
                )

        self.eval_result["generated_result"] = generated_result
        self.eval_result["eval_results"] = generated_eval_result
        self.eval_result["generated_error"] = generated_error
        self.eval_result["golden_result"] = golden_result
        self.eval_result["golden_eval_results"] = golden_eval_result
        self.eval_result["golden_error"] = golden_error

        return self.eval_result

    def _evaluate_execution_results(
        self, query, preprocess_sql, eval_query, query_type, is_golden=False
    ):
        # Ensure query is a scalar string, joining if presented as a list
        if isinstance(query, list):
            query = "\n".join(str(q) for q in query)

        result = None
        eval_result = None
        error = None
        connector_name = type(self.db).__name__
        if preprocess_sql and not is_golden:
            try:
                self.db.execute(preprocess_sql)
            except Exception as preprocess_error:
                traceback.print_exc()

        if not query or not query.strip():
            return None, None, "list index out of range (empty query)"

        setup_succeeded = False
        try:
            if query_type == "dql":
                setup_succeeded = True
                stmts = sqlparse.split(query)
                if not stmts:
                    return None, None, "list index out of range (empty query)"
                result, _, error = self.db.execute(
                    stmts[0], use_cache=True, rollback=True
                )
            elif query_type == "dml":
                try:
                    setup_sql = self.eval_result.get("setup_sql")
                    if isinstance(setup_sql, dict):
                        setup_sql = setup_sql.get(getattr(self.db, "dialect", None))
                    elif isinstance(setup_sql, list) and len(setup_sql) > 0:
                        setup_sql = setup_sql[0]
                    if setup_sql:
                        self.db.execute(setup_sql)
                except Exception as setup_error:
                    return (
                        None,
                        None,
                        f"DML setup_sql failed: {setup_error}",
                    )
                setup_succeeded = True
                result, eval_result, error = self.db.execute(
                    query, eval_query, use_cache=False, rollback=True
                )
            elif query_type == "ddl":
                # self.db.resetup_database(force=True)
                try:
                    setup_sql = self.eval_result.get("setup_sql")
                    if isinstance(setup_sql, dict):
                        setup_sql = setup_sql.get(getattr(self.db, "dialect", None))
                    elif isinstance(setup_sql, list) and len(setup_sql) > 0:
                        setup_sql = setup_sql[0]
                    if setup_sql:
                        self.db.execute(setup_sql)
                except Exception as setup_error:
                    return (
                        None,
                        None,
                        f"Was not able to run DDL due to setup_error {setup_error}",
                    )
                setup_succeeded = True
                result, _, error = self.db.execute(query, use_cache=False)
                eval_result = self.db.get_metadata()

            if error is None:
                result = validate_and_normalize_execution_result(
                    result, connector_name
                )
        except Exception as e:
            error = str(e)
            result = None
        finally:
            if setup_succeeded and query_type in ("dml", "ddl"):
                cleanup_sql = self.eval_result.get("cleanup_sql")
                if isinstance(cleanup_sql, dict):
                    cleanup_sql = cleanup_sql.get(getattr(self.db, "dialect", None))
                elif isinstance(cleanup_sql, list) and len(cleanup_sql) > 0:
                    cleanup_sql = cleanup_sql[0]
                if cleanup_sql:
                    try:
                        self.db.execute(cleanup_sql)
                    except Exception as cleanup_error:
                        logging.warning(
                            "cleanup_sql failed (id=%s, query_type=%s): %s",
                            self.eval_result.get("id"),
                            query_type,
                            cleanup_error,
                        )

        if is_golden and error:
            logging.warning(
                "Golden SQL exec failed (id=%s db=%s): %s\nSQL: %s",
                self.eval_result.get("id"),
                getattr(self.db, "database", None),
                error,
                query,
            )
        return result, eval_result, error

    def _sanitize_sql(self):
        if (
            self.experiment_config["prompt_generator"] == "NOOPGenerator"
            and self.experiment_config.get("dialect") != "googlesql"
        ):
            self.eval_result["sanitized_sql"] = self.eval_result[
                "generated_sql"
            ]
        else:
            self.eval_result["sanitized_sql"] = sanitize_sql(
                self.eval_result["generated_sql"],
                dialect=self.experiment_config.get("dialect"),
            )
        return self.eval_result["sanitized_sql"]

    def _get_golden_sql(self):
        golden_sql = ""
        if isinstance(self.eval_result["golden_sql"], str):
            golden_sql = self.eval_result["golden_sql"]
        elif (
            isinstance(self.eval_result["golden_sql"], list)
            and len(self.eval_result["golden_sql"]) > 0
        ):
            golden_sql = self.eval_result["golden_sql"][0]
        return golden_sql

    def _get_eval_query(self):
        if self.eval_result["eval_query"] and len(
                self.eval_result["eval_query"]) > 0:
            return self.eval_result["eval_query"][0]
        else:
            return None

    def _get_preprocess_sql_query(self):
        if "preprocess_sql" in self.eval_result:
            if len(self.eval_result["preprocess_sql"]) > 0:
                return "".join(self.eval_result["preprocess_sql"])
            else:
                return None
        else:
            return None
