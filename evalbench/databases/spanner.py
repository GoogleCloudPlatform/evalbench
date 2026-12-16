import logging
import os
import json
import contextlib
import random
import re
import time
from decimal import Decimal
from typing import Any, List, Optional, Tuple
from dateutil.parser import parse as parse_date
from datetime import timezone

from google.api_core import exceptions
from google.cloud import spanner
from google.cloud.spanner_admin_database_v1.types import DatabaseDialect
import sqlglot

from .db import DB
from .util import (
    rows_to_dicts,
    get_db_secret,
    with_cache_execute,
    DatabaseSchema,
    Table,
    Column
)
from util.rate_limit import rate_limit, ResourceExhaustedError
from .emulator_manager import SpannerEmulatorManager

# Module-level alias so unit tests can patch retry backoff sleeps without
# replacing global time.sleep for background threads in the test process.
_sleep = time.sleep


class SpannerDB(DB):
    def __init__(self, db_config):
        super().__init__(db_config)
        self.config = db_config
        self.dialect = db_config.get("dialect", "spanner_gsql")
        self.db_type = "spanner"
        self.query_timeout = db_config.get("query_timeout", 120)
        self.engine = None

        self.emulator_manager = None
        self.use_managed_emulator = db_config.get(
            "use_managed_emulator", False)

        raw_dialect = self.dialect.lower()
        logging.debug(
            f"SpannerDB init for {db_config.get('database_name')} with self.dialect={self.dialect}")
        if "pg" in raw_dialect or "postgres" in raw_dialect:
            self.dialect_enum = DatabaseDialect.POSTGRESQL
            self.expected_dialect_str = "POSTGRESQL"
        else:
            self.dialect_enum = DatabaseDialect.GOOGLE_STANDARD_SQL
            self.expected_dialect_str = "GOOGLESQL"

        client_kwargs = {"project": db_config["gcp_project_id"]}
        if self.use_managed_emulator:
            self.emulator_manager = SpannerEmulatorManager()
            self.emulator_manager.start()
            client_kwargs.update(self.emulator_manager.get_client_config(
                db_config["gcp_project_id"]))
            self.emulator_manager.provision_database(
                db_config["gcp_project_id"],
                db_config["instance_id"],
                db_config["database_name"],
                dialect=self.expected_dialect_str)
        elif not os.environ.get("SPANNER_EMULATOR_HOST"):
            client_kwargs["client_options"] = {
                "api_endpoint": "spanner.googleapis.com"}

        self.project_id = db_config["gcp_project_id"]
        self.instance_id = db_config["instance_id"]
        # Spanner database IDs cannot end with an underscore
        db_name = db_config["database_name"].rstrip("_")
        client_kwargs["disable_builtin_metrics"] = True
        client = spanner.Client(**client_kwargs)
        self.spanner_instance = client.instance(self.instance_id)
        self.database = self.spanner_instance.database(
            db_name, database_dialect=self.dialect_enum)

    def close_connections(self):
        if self.emulator_manager:
            self.emulator_manager.stop()

    def batch_execute(self, commands: list[str]):
        if not commands:
            return
        logging.debug(
            f"Executing batch in {self.database.database_id}. Object dialect: {self.database.database_dialect}")
        logging.debug(
            f"Executing batch of {len(commands)} statements in Spanner {self.expected_dialect_str} for {self.database.database_id}")
        if commands:
            logging.debug(f"First statement: {commands[0][:100]}...")
        # Chunk DDL statements into groups of 10 to avoid limit
        chunk_size = 10
        for i in range(0, len(commands), chunk_size):
            chunk = commands[i:i + chunk_size]
            try:
                print(
                    f"Creating tables in {self.database.name} with {len(chunk)} commands (chunk {i // chunk_size + 1})")
                op = self.database.update_ddl(chunk)
                op.result(timeout=600)
            except Exception as e:
                logging.warning(
                    f"update_ddl failed for chunk {i // chunk_size + 1}, trying individual execution: {e}")
                for stmt in chunk:
                    _, _, error = self.execute(stmt)
                    if error:
                        # Ignore 'already exists' / 'Duplicate name' errors during fallback
                        if "Duplicate name" in error or "already exists" in error:
                            logging.info(
                                f"Ignoring duplicate error during fallback: {error}")
                        else:
                            raise RuntimeError(
                                f"Error in batch statement: {stmt}\nError: {error}")

    def execute(self, query, eval_query=None, use_cache=False, rollback=False):
        if query.strip() == "":
            return None, None, None

        # Detect DDL
        upper_query = query.strip().upper()
        is_ddl = any(upper_query.startswith(prefix)
                     for prefix in ["CREATE", "ALTER", "DROP", "RENAME"])

        if is_ddl:
            logging.info(f"Executing mixed DDL/DML sequence in Spanner...")
            try:
                statements = [s.strip() for s in query.split(";") if s.strip()]
                for stmt in statements:
                    stmt = stmt.strip()
                    if stmt.endswith(";"):
                        stmt = stmt[:-1].strip()
                    if not stmt:
                        continue
                    upper_stmt = stmt.upper()
                    is_sub_ddl = any(upper_stmt.startswith(prefix) for prefix in [
                                     "CREATE", "ALTER", "DROP", "RENAME"])
                    if is_sub_ddl:
                        op = self.database.update_ddl([stmt])
                        op.result(timeout=600)
                    else:
                        # Route DML statement to normal execution
                        self._execute(stmt, eval_query=None, rollback=False)
                return [{"status": "success"}], None, None
            except Exception as e:
                return None, None, str(e)

        return self._execute(query, eval_query, rollback)

    @staticmethod
    def _strip_leading_comments_and_hints(query: str) -> str:
        stripped = (query or "").lstrip("\ufeff").lstrip()
        while True:
            if stripped.startswith(";"):
                stripped = stripped[1:].lstrip()
            elif stripped.startswith("--") or stripped.startswith("#"):
                nl = stripped.find("\n")
                stripped = "" if nl == -1 else stripped[nl + 1:].lstrip()
            elif stripped.startswith("/*"):
                depth = 1
                pos = 2
                n = len(stripped)
                while pos < n and depth > 0:
                    if stripped[pos:pos + 2] == "/*":
                        depth += 1
                        pos += 2
                    elif stripped[pos:pos + 2] == "*/":
                        depth -= 1
                        pos += 2
                    else:
                        pos += 1
                stripped = "" if depth > 0 else stripped[pos:].lstrip()
            elif stripped.startswith("@{"):
                end = stripped.find("}")
                if end == -1:
                    break
                stripped = stripped[end + 1:].lstrip()
            else:
                break
        return stripped

    _DML_TOKEN_TYPES = frozenset({
        sqlglot.TokenType.INSERT,
        sqlglot.TokenType.UPDATE,
        sqlglot.TokenType.DELETE,
        sqlglot.TokenType.MERGE,
    })

    @staticmethod
    def _strip_spanner_hint_tokens(tokens: List[Any]) -> List[Any]:
        """Strips Spanner @{...} hint token sequences from a sqlglot token list."""
        out = []
        i = 0
        n = len(tokens)
        while i < n:
            if (
                tokens[i].text == "@"
                and i + 1 < n
                and tokens[i + 1].token_type == sqlglot.TokenType.L_BRACE
            ):
                i += 2
                depth = 1
                while i < n and depth > 0:
                    if tokens[i].token_type == sqlglot.TokenType.L_BRACE:
                        depth += 1
                    elif tokens[i].token_type == sqlglot.TokenType.R_BRACE:
                        depth -= 1
                    i += 1
                continue
            out.append(tokens[i])
            i += 1
        return out

    @staticmethod
    def _skip_balanced_parens(tokens: List[Any], start_idx: int) -> int:
        """Returns the index right after the matching ')' for '(' at start_idx."""
        depth = 0
        pos = start_idx
        n = len(tokens)
        while pos < n:
            tt = tokens[pos].token_type
            if tt == sqlglot.TokenType.L_PAREN:
                depth += 1
            elif tt == sqlglot.TokenType.R_PAREN:
                depth -= 1
                if depth == 0:
                    return pos + 1
            pos += 1
        return n

    @classmethod
    def _dml_statement_returns_rows(cls, tokens: List[Any]) -> bool:
        """Reports whether top-level DML has a RETURNING or THEN RETURN clause."""
        depth = 0
        case_depth = 0
        n = len(tokens)
        for i, tok in enumerate(tokens):
            tt = tok.token_type
            if tt == sqlglot.TokenType.L_PAREN:
                depth += 1
                continue
            if tt == sqlglot.TokenType.R_PAREN:
                depth = max(0, depth - 1)
                continue
            if depth > 0:
                continue
            if tt == sqlglot.TokenType.CASE:
                case_depth += 1
                continue
            if tt == sqlglot.TokenType.END and case_depth > 0:
                case_depth -= 1
                continue
            if case_depth > 0:
                continue
            if tt == sqlglot.TokenType.RETURNING:
                return True
            if (
                tt == sqlglot.TokenType.THEN
                and i + 1 < n
                and tokens[i + 1].token_type == sqlglot.TokenType.VAR
                and tokens[i + 1].text.upper() == "RETURN"
            ):
                return True
        return False

    @classmethod
    def _classify_tokens(cls, tokens: List[Any]) -> Tuple[bool, bool]:
        """Classifies hint-stripped tokens as (is_dml, returns_rows)."""
        pos = 0
        n = len(tokens)
        while pos < n and tokens[pos].token_type == sqlglot.TokenType.SEMICOLON:
            pos += 1
        if pos >= n:
            return False, False
        first = tokens[pos]
        if first.token_type in cls._DML_TOKEN_TYPES:
            return True, cls._dml_statement_returns_rows(tokens[pos:])
        if first.token_type != sqlglot.TokenType.WITH:
            return False, False

        pos += 1
        if pos < n and tokens[pos].text.upper() == "RECURSIVE":
            pos += 1

        # Walk CTE definitions:
        #   name [(col, ...)] AS [NOT] [MATERIALIZED] ( <cte_body> ) [, ...]
        # and then inspect the outer statement.
        cte_has_dml = False
        while pos < n:
            pos += 1  # CTE name
            if pos < n and tokens[pos].token_type == sqlglot.TokenType.L_PAREN:
                pos = cls._skip_balanced_parens(tokens, pos)
            if pos >= n or tokens[pos].text.upper() != "AS":
                return False, False
            pos += 1
            if pos < n and tokens[pos].text.upper() == "NOT":
                pos += 1
            if pos < n and tokens[pos].text.upper() == "MATERIALIZED":
                pos += 1
            if pos >= n or tokens[pos].token_type != sqlglot.TokenType.L_PAREN:
                return False, False
            body_start = pos + 1
            after_body = cls._skip_balanced_parens(tokens, pos)
            body_end = (
                after_body - 1
                if (
                    after_body > body_start
                    and tokens[after_body - 1].token_type == sqlglot.TokenType.R_PAREN
                )
                else after_body
            )
            body_is_dml, _ = cls._classify_tokens(tokens[body_start:body_end])
            if body_is_dml:
                cte_has_dml = True
            pos = after_body
            if pos < n and tokens[pos].token_type == sqlglot.TokenType.COMMA:
                pos += 1
                continue
            break

        if pos >= n:
            return cte_has_dml, False
        if tokens[pos].token_type in cls._DML_TOKEN_TYPES:
            return True, cls._dml_statement_returns_rows(tokens[pos:])
        if cte_has_dml:
            # Data-modifying CTE whose outer statement is non-DML (e.g. SELECT)
            # needs a read-write transaction and returns result rows.
            return True, True
        return False, False

    @classmethod
    def _tokens_are_dml(cls, tokens: List[Any]) -> bool:
        """Inspects hint-stripped sqlglot tokens for top-level or CTE DML."""
        is_dml, _ = cls._classify_tokens(tokens)
        return is_dml

    @classmethod
    def _classify_query(
        cls, query: str, dialect: Optional[str] = None
    ) -> Tuple[bool, bool]:
        """Classifies query as (is_dml, returns_rows)."""
        q = (query or "").lstrip("\ufeff")
        if not q.strip():
            return False, False
        d_upper = (dialect or "").upper()
        if "PG" in d_upper or "POSTGRES" in d_upper:
            dialects = ("postgres",)
        elif d_upper in ("GOOGLESQL", "GOOGLE_STANDARD_SQL") or "GSQL" in d_upper:
            dialects = ("bigquery",)
        else:
            dialects = ("postgres", "bigquery")

        for d in dialects:
            try:
                raw_tokens = sqlglot.tokenize(q, read=d)
            except sqlglot.errors.TokenError:
                continue
            tokens = cls._strip_spanner_hint_tokens(raw_tokens)
            while tokens and tokens[0].token_type == sqlglot.TokenType.SEMICOLON:
                tokens.pop(0)
            if not tokens:
                return False, False
            if (
                d == "postgres"
                and len(dialects) > 1
                and (
                    tokens[0].text == "#"
                    or (
                        tokens[0].token_type == sqlglot.TokenType.WITH
                        and any(t.text == "#" for t in tokens)
                    )
                )
            ):
                continue
            return cls._classify_tokens(tokens)

        stripped = cls._strip_leading_comments_and_hints(q).upper()
        is_dml = bool(re.match(r"^(INSERT|UPDATE|DELETE|MERGE)\b", stripped))
        returns_rows = is_dml and bool(
            re.search(r"\b(RETURNING|THEN\s+RETURN)\b", stripped)
        )
        return is_dml, returns_rows

    @classmethod
    def _is_dml_query(cls, query: str, dialect: Optional[str] = None) -> bool:
        is_dml, _ = cls._classify_query(query, dialect=dialect)
        return is_dml

    @staticmethod
    def _is_transient_abort(err: Any, *, allow_unavailable: bool = True) -> bool:
        if isinstance(err, exceptions.Aborted):
            return True
        if allow_unavailable and isinstance(err, exceptions.ServiceUnavailable):
            return True
        # Do not misclassify typed non-transient API errors (e.g. InvalidArgument).
        if isinstance(err, exceptions.GoogleAPICallError):
            return False
        msg = str(err).lower()
        if (
            "409 transaction was aborted" in msg
            or "transaction was aborted" in msg
            or "aborted due to memory pressure" in msg
        ):
            return True
        if allow_unavailable and "503 service unavailable" in msg:
            return True
        return False

    @staticmethod
    def _extract_retry_delay_s(err: Any) -> Optional[float]:
        msg = str(err)
        lines = msg.splitlines()
        for idx, line in enumerate(lines):
            if "retry_delay" in line:
                window = "\n".join(lines[idx:idx + 4])
                s_match = re.search(r"seconds:\s*(\d+)", window)
                n_match = re.search(r"nanos:\s*(\d+)", window)
                if s_match or n_match:
                    secs = int(s_match.group(1)) if s_match else 0
                    nanos = int(n_match.group(1)) if n_match else 0
                    return min(30.0, secs + nanos / 1e9)
        return None

    @classmethod
    def _compute_backoff_s(cls, err: Any, attempt: int) -> float:
        server_delay = cls._extract_retry_delay_s(err)
        base = min(8.0, 0.25 * (2 ** attempt))
        delay = max(server_delay, base) if server_delay is not None else base
        return delay + random.uniform(0.0, min(0.25, delay * 0.25))

    def _execute(self, query, eval_query=None, rollback=False):

        # Detect INFORMATION_SCHEMA queries which cannot be run in RW transactions
        if "information_schema" in query.lower():
            rollback = False

        is_dml, returns_rows = self._classify_query(
            query, dialect=getattr(self, "expected_dialect_str", None)
        )
        use_rw_tx = is_dml
        cfg = getattr(self, "config", None)
        raw_retries = (
            cfg.get("spanner_aborted_max_retries")
            if isinstance(cfg, dict)
            else None
        )
        max_aborted_retries = max(0, int(2 if raw_retries is None else raw_retries))

        def _run_once(query, eval_query=None, rollback=False):
            result, eval_result, error = [], [], None

            if use_rw_tx:
                class RollbackException(Exception):
                    pass

                tx_attempts = 0

                def _tx_logic(transaction):
                    nonlocal result, eval_result, error, tx_attempts
                    tx_attempts += 1
                    result, eval_result, error = [], [], None
                    try:
                        if returns_rows:
                            res = transaction.execute_sql(
                                query, timeout=self.query_timeout)
                            rows = list(res)
                            fields = [
                                f.name for f in res.fields] if res.fields else []
                            result = rows_to_dicts(fields, rows)
                        else:
                            rows_affected = transaction.execute_update(
                                query, timeout=self.query_timeout)
                            result = [{"rows_affected": rows_affected}]

                        if eval_query:
                            res_eval = transaction.execute_sql(
                                eval_query, timeout=self.query_timeout)
                            rows_eval = list(res_eval)
                            fields_eval = [
                                f.name for f in res_eval.fields] if res_eval.fields else []
                            eval_result = rows_to_dicts(fields_eval, rows_eval)
                    except exceptions.Aborted as e:
                        # Session.run_in_transaction retries exceptions.Aborted
                        # internally (preserving previous_transaction_id and
                        # server retryinfo). Cap attempts at
                        # 1 + max_aborted_retries so 0 disables retries.
                        if tx_attempts <= max_aborted_retries:
                            raise
                        result, eval_result = [], []
                        error = str(e)
                    except exceptions.ServiceUnavailable as e:
                        if rollback:
                            # Session.run_in_transaction skips txn.rollback()
                            # for GoogleAPICallError subclasses, so release
                            # write locks explicitly before outer retry.
                            if getattr(transaction, "rolled_back", False) is not True:
                                with contextlib.suppress(Exception):
                                    transaction.rollback()
                            raise
                        error = str(e)
                    except Exception as e:
                        if (
                            not self._is_transient_abort(e, allow_unavailable=False)
                            and self._is_transient_abort(e, allow_unavailable=rollback)
                        ):
                            raise
                        error = str(e)
                    # Preserve existing EvalBench Spanner semantics: RW DML
                    # transactions always roll back after evaluation.
                    raise RollbackException()

                try:
                    self.database.run_in_transaction(_tx_logic)
                except RollbackException:
                    pass
                except exceptions.Aborted as e:
                    # run_in_transaction already handled Aborted retries; do
                    # not multiply with the outer retry loop.
                    if not error:
                        error = str(e)
                except Exception as e:
                    if (
                        not error
                        and not self._is_transient_abort(e, allow_unavailable=False)
                        and self._is_transient_abort(e, allow_unavailable=rollback)
                    ):
                        raise
                    if not error:
                        error = str(e)
            else:
                snap_kwargs = {"multi_use": True} if eval_query else {}
                with self.database.snapshot(**snap_kwargs) as snapshot:
                    res = snapshot.execute_sql(
                        query, timeout=self.query_timeout)
                    rows = list(res)
                    fields = [
                        f.name for f in res.fields] if res.fields else []
                    result = rows_to_dicts(fields, rows)

                    if eval_query:
                        try:
                            res_eval = snapshot.execute_sql(
                                eval_query, timeout=self.query_timeout)
                            rows_eval = list(res_eval)
                            fields_eval = [
                                f.name for f in res_eval.fields] if res_eval.fields else []
                            eval_result = rows_to_dicts(fields_eval, rows_eval)
                        except Exception as e:
                            if self._is_transient_abort(e):
                                raise
                            error = str(e)
            return result, eval_result, error

        def _run_execute(query, eval_query=None, rollback=False):
            for attempt in range(max_aborted_retries + 1):
                try:
                    return _run_once(query, eval_query, rollback)
                except Exception as e:
                    if use_rw_tx:
                        retryable = (
                            bool(rollback)
                            and not self._is_transient_abort(
                                e, allow_unavailable=False
                            )
                            and self._is_transient_abort(
                                e, allow_unavailable=True
                            )
                        )
                    else:
                        retryable = self._is_transient_abort(
                            e, allow_unavailable=True
                        )
                    if retryable and attempt < max_aborted_retries:
                        backoff = self._compute_backoff_s(e, attempt)
                        snippet = str(e).replace("\n", " ")[:160]
                        logging.warning(
                            "Spanner 409/503 abort (attempt %d/%d); retrying in %.2fs: %s",
                            attempt + 1, max_aborted_retries + 1, backoff, snippet,
                        )
                        _sleep(backoff)
                        continue
                    return [], [], str(e)

        try:
            return rate_limit(
                (query,
                 eval_query,
                 rollback),
                _run_execute,
                self.execs_per_minute,
                self.semaphore,
                self.max_attempts)
        except ResourceExhaustedError:
            return None, None, None

    def get_metadata(self):
        db_metadata = {}
        try:
            schema_name = 'public' if self.expected_dialect_str == "POSTGRESQL" else ''
            type_col = "spanner_type" if self.expected_dialect_str == "GOOGLESQL" else "data_type"
            query = f"SELECT table_name, column_name, {type_col} FROM information_schema.columns WHERE table_schema = '{schema_name}' ORDER BY table_name, ordinal_position"
            with self.database.snapshot() as snapshot:
                res = snapshot.execute_sql(query, timeout=self.query_timeout)
                for row in res:
                    t_name, c_name, d_type = row[0], row[1], row[2]
                    if t_name not in db_metadata:
                        db_metadata[t_name] = []
                    db_metadata[t_name].append(
                        {"name": c_name, "type": str(d_type)})

            if db_metadata:
                logging.info(
                    f"Metadata extracted for {len(db_metadata)} tables in Spanner {self.expected_dialect_str}")
                return db_metadata
            else:
                logging.warning(
                    f"No metadata found in Spanner {self.expected_dialect_str} information_schema for schema '{schema_name}'")
        except Exception as e:
            logging.error(f"Native metadata inspection failed: {e}")
        return db_metadata

    def generate_ddl(self, schema: DatabaseSchema) -> str:
        ddl_parts = []
        for table in schema.tables:
            cols = ", ".join([f"{c.name} {c.type}" for c in table.columns])
            ddl_parts.append(f"CREATE TABLE {table.name} (\n  {cols}\n);")
        return "\n\n".join(ddl_parts)

    def create_tmp_database(self, database_name):
        # Spanner database IDs cannot end with an underscore
        database_name = database_name.rstrip("_")
        logging.info(
            f"Creating temporary Spanner database: {database_name}...")
        self.ensure_database_exists(database_name)

    def drop_tmp_database(self, database_name):
        database_name = database_name.rstrip("_")
        logging.info(
            f"Dropping temporary Spanner database: {database_name}...")
        try:
            spanner_client = spanner.Client(disable_builtin_metrics=True)
            instance = spanner_client.instance(self.instance_id)
            database = instance.database(database_name)
            database.drop()
            logging.info(
                f"Successfully dropped Spanner database {database_name}.")
        except Exception as e:
            logging.warning(
                f"Failed to drop temporary Spanner database {database_name}: {e}")

    def resetup_database(self, force=False, setup_users=False) -> None:
        # For Spanner, we need to ensure the database exists before we can resetup it
        db_id = self.database.database_id.rstrip("_")

        if self.database.exists():
            # Verify the backend dialect matches what we expect
            self.database.reload()
            if self.database.database_dialect != self.dialect_enum:
                logging.warning(
                    f"Database {db_id} exists but has wrong dialect ({self.database.database_dialect} != {self.dialect_enum}). Dropping it.")
                self.drop_tmp_database(db_id)
                # Wait for drop to complete (drop is usually fast, but just in case)
                time.sleep(2)

        if not self.database.exists():
            logging.info(
                f"Database {db_id} does not exist. Creating it before setup...")
            self.create_tmp_database(db_id)

        super().resetup_database(force=force, setup_users=setup_users)

    def ensure_database_exists(self, database_name: str) -> None:
        spanner_client = spanner.Client(disable_builtin_metrics=True)
        instance_id = self.instance_id
        instance = spanner_client.instance(instance_id)
        # Create database with the configured dialect
        database = instance.database(
            database_name, database_dialect=self.dialect_enum)
        try:
            op = database.create()
            op.result()  # Wait for completion
            logging.info(
                f"Successfully created Spanner database {database_name}.")
        except exceptions.AlreadyExists:
            pass
        except Exception as e:
            raise RuntimeError(
                f"Failed to create Spanner DB {database_name}: {e}") from e

    def _get_quote_char(self):
        return '"' if self.expected_dialect_str == "POSTGRESQL" else '`'

    def _execute_ddl_batch(self, commands, batch_size=50):
        for i in range(0, len(commands), batch_size):
            op = self.database.update_ddl(commands[i:i + batch_size])
            op.result(timeout=300)

    def _drop_views(self):
        with self.database.snapshot() as snapshot:
            if self.expected_dialect_str == "POSTGRESQL":
                res = snapshot.execute_sql(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'VIEW'", timeout=self.query_timeout)
            else:
                res = snapshot.execute_sql(
                    "SELECT table_name FROM information_schema.tables WHERE (table_schema = '' OR table_schema IS NULL) AND table_type = 'VIEW'", timeout=self.query_timeout)
            view_names = [row[0] for row in res]

        if view_names:
            quote = self._get_quote_char()
            commands = [f"DROP VIEW {quote}{v}{quote}" for v in view_names]
            try:
                self._execute_ddl_batch(commands)
            except Exception:
                for v in view_names:
                    try:
                        self.database.update_ddl(
                            [f"DROP VIEW {quote}{v}{quote}"]).result(timeout=60)
                    except Exception:
                        pass

    def _drop_indices(self):
        with self.database.snapshot() as snapshot:
            query = "SELECT index_name FROM information_schema.indexes WHERE (table_schema = '' OR table_schema IS NULL OR table_schema = 'public') AND index_name != 'PRIMARY_KEY'"
            res = snapshot.execute_sql(query, timeout=self.query_timeout)
            index_names = [row[0] for row in res]

        if index_names:
            quote = self._get_quote_char()
            commands = [
                f"DROP INDEX {quote}{idx}{quote}" for idx in index_names]
            try:
                self._execute_ddl_batch(commands)
            except Exception:
                for idx in index_names:
                    try:
                        self.database.update_ddl(
                            [f"DROP INDEX {quote}{idx}{quote}"]).result(timeout=60)
                    except Exception:
                        pass

    def _drop_foreign_keys(self):
        with self.database.snapshot() as snapshot:
            if self.expected_dialect_str == "POSTGRESQL":
                query = "SELECT table_name, constraint_name FROM information_schema.table_constraints WHERE table_schema = 'public' AND constraint_type = 'FOREIGN KEY'"
            else:
                query = "SELECT table_name, constraint_name FROM information_schema.table_constraints WHERE (table_schema = '' OR table_schema IS NULL) AND constraint_type = 'FOREIGN KEY'"
            res = snapshot.execute_sql(query, timeout=self.query_timeout)
            fk_info = [(row[0], row[1]) for row in res]

        if fk_info:
            quote = self._get_quote_char()
            commands = [
                f"ALTER TABLE {quote}{table}{quote} DROP CONSTRAINT {quote}{fk}{quote}" for table, fk in fk_info]
            try:
                self._execute_ddl_batch(commands)
            except Exception:
                for table, fk in fk_info:
                    try:
                        self.database.update_ddl(
                            [f"ALTER TABLE {quote}{table}{quote} DROP CONSTRAINT {quote}{fk}{quote}"]).result(timeout=60)
                    except Exception:
                        pass

    def _drop_tables(self):
        with self.database.snapshot() as snapshot:
            if self.expected_dialect_str == "POSTGRESQL":
                res = snapshot.execute_sql(
                    "SELECT table_name FROM information_schema.tables WHERE table_schema = 'public' AND table_type = 'BASE TABLE'", timeout=self.query_timeout)
            else:
                res = snapshot.execute_sql(
                    "SELECT table_name FROM information_schema.tables WHERE (table_schema = '' OR table_schema IS NULL) AND table_type = 'BASE TABLE'", timeout=self.query_timeout)
            table_names = [row[0] for row in res]

        if not table_names:
            return

        quote = self._get_quote_char()
        commands = [f"DROP TABLE {quote}{t}{quote}" for t in table_names]

        try:
            self._execute_ddl_batch(commands)
        except Exception:
            pending_tables = table_names
            for _ in range(5):
                if not pending_tables:
                    break
                next_pending = []
                for t in pending_tables:
                    try:
                        self.database.update_ddl(
                            [f"DROP TABLE {quote}{t}{quote}"]).result(timeout=30)
                    except Exception as e:
                        if "Table not found" not in str(e) and "does not exist" not in str(e):
                            next_pending.append(t)
                pending_tables = next_pending

    def drop_all_tables(self):
        try:
            if not self.database.exists():
                logging.info(
                    f"Database {self.database.database_id} does not exist. Skipping drop_all_tables.")
                return

            self._drop_views()
            self._drop_indices()
            self._drop_foreign_keys()
            self._drop_tables()
        except Exception:
            pass

    def insert_data(self, data, setup=None):
        if not data:
            return
        try:
            table_info = {}
            schema_name = 'public' if self.expected_dialect_str == "POSTGRESQL" else ''
            with self.database.snapshot() as snapshot:
                type_col = "spanner_type" if self.expected_dialect_str == "GOOGLESQL" else "data_type"
                query = (
                    f"SELECT table_name, column_name, {type_col} "
                    f"FROM information_schema.columns "
                    f"WHERE table_schema = '{schema_name}' "
                    f"AND (UPPER(is_generated) != 'ALWAYS' OR is_generated IS NULL) "
                    f"AND LOWER(column_name) NOT IN ('_row_id', 'surrogate_id') "
                    f"ORDER BY table_name, ordinal_position"
                )
                res = snapshot.execute_sql(query, timeout=self.query_timeout)
                for row in res:
                    t_name, c_name, d_type = row[0], row[1], row[2]
                    if t_name not in table_info:
                        table_info[t_name] = {
                            "columns": [],
                            "json_indices": [],
                            "timestamp_indices": [],
                            "date_indices": [],
                            "int_indices": [],
                            "float_indices": [],
                            "numeric_indices": [],
                            "bool_indices": []}
                    idx = len(table_info[t_name]["columns"])
                    table_info[t_name]["columns"].append(c_name)
                    if d_type:
                        dt = d_type.lower()
                        if "json" in dt:
                            table_info[t_name]["json_indices"].append(idx)
                        elif "timestamp" in dt:
                            table_info[t_name]["timestamp_indices"].append(idx)
                        elif "date" in dt:
                            table_info[t_name]["date_indices"].append(idx)
                        elif "int" in dt:
                            table_info[t_name]["int_indices"].append(idx)
                        elif "numeric" in dt:
                            table_info[t_name]["numeric_indices"].append(idx)
                        elif "float" in dt or "double" in dt:
                            table_info[t_name]["float_indices"].append(idx)
                        elif "bool" in dt:
                            table_info[t_name]["bool_indices"].append(idx)

            for table_name, rows in data.items():
                info = table_info.get(table_name)
                if not info:
                    for k, v in table_info.items():
                        if k.lower() == table_name.lower():
                            info = v
                            break
                if not info:
                    continue
                columns = info["columns"]
                processed_rows = []
                for row in rows:
                    p_row = list(row)
                    for i in range(len(p_row)):
                        v = p_row[i]
                        if isinstance(v, str):
                            vs = v.strip()
                            if vs.startswith("'") and vs.endswith("'"):
                                vs = vs[1:-1]
                            if vs.lower() in ("", "null"):
                                p_row[i] = None
                            else:
                                p_row[i] = vs
                    for idx in info["int_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            try:
                                p_row[idx] = int(p_row[idx])
                            except BaseException:
                                pass
                    for idx in info["float_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            try:
                                p_row[idx] = float(p_row[idx])
                            except BaseException:
                                pass
                    for idx in info["numeric_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            try:
                                p_row[idx] = Decimal(str(p_row[idx]))
                            except BaseException:
                                pass
                    for idx in info["bool_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            bs = str(p_row[idx]).lower()
                            p_row[idx] = bs in ('t', 'true', '1', 'yes')
                    for idx in info["timestamp_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            try:
                                dt = parse_date(p_row[idx])
                                if not dt.tzinfo:
                                    dt = dt.replace(tzinfo=timezone.utc)
                                p_row[idx] = dt
                            except BaseException:
                                pass
                    for idx in info["date_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            try:
                                p_row[idx] = parse_date(p_row[idx]).date()
                            except BaseException:
                                pass
                    for idx in info["json_indices"]:
                        if idx < len(p_row) and p_row[idx]:
                            try:
                                parsed = json.loads(p_row[idx])
                                p_row[idx] = json.dumps(
                                    parsed) if self.expected_dialect_str == "POSTGRESQL" else spanner.Json(parsed)
                            except BaseException:
                                pass
                    processed_rows.append(p_row)

                batch_size = 500
                for i in range(0, len(processed_rows), batch_size):
                    batch = processed_rows[i:i + batch_size]
                    with self.database.batch() as b:
                        b.insert(table=table_name,
                                 columns=columns, values=batch)
        except Exception as e:
            raise RuntimeError(f"Could not insert data into Spanner: {e}")

    def create_tmp_users(self, dql_user, dml_user, tmp_password):
        pass

    def delete_tmp_user(self, username):
        pass
