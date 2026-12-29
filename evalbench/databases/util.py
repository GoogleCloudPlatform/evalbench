from google.cloud import secretmanager_v1
from typing import Any, Optional, Tuple
import sqlglot
from sqlglot import Dialect, TokenType, exp
from sqlglot.dialects.bigquery import BigQuery as _BigQueryDialect
from sqlglot.dialects.mysql import MySQL as _MySQLDialect
from sqlglot.dialects.sqlite import SQLite as _SQLiteDialect
import sqlparse
import logging
import hashlib
import json
import pickle
import redis
import re
from dataclasses import dataclass, field
from util.gcp import validate_gcp_location, validate_gcp_project_id
from util.safe_pickle import safe_pickle_loads
from util.secretauth import (
    PURPOSE_DB,
    PURPOSE_MODEL,
    check_secret_access,
    is_valid_secret_manager_path,
)

# Cloud SQL instance IDs start with a lowercase letter and use lowercase
# letters, digits, or hyphens (up to 98 characters).
_CLOUD_SQL_INSTANCE_RE = re.compile(r"\A[a-z][a-z0-9-]{0,97}\Z", re.ASCII)

# CLIENT is initialized lazily to avoid blocking network calls during module import,
# which can cause hangs in restricted environments like Cloud Build.
CLIENT = None


def get_client():
    global CLIENT
    if CLIENT is None:
        CLIENT = secretmanager_v1.SecretManagerServiceClient()
    return CLIENT


@dataclass
class Column:
    name: str
    type: str
    is_nullable: bool = True
    description: str = ""


@dataclass
class Table:
    name: str
    columns: list[Column] = field(default_factory=list)
    constraints: list[str] = field(default_factory=list)


@dataclass
class View:
    columns: list[Column] = field(default_factory=list)


@dataclass
class DatabaseSchema:
    name: str
    tables: list[Table] = field(default_factory=list)
    views: list[View] = field(default_factory=list)


def is_cloud_sql_connection_name(db_path: Any) -> bool:
    """Returns True if `db_path` is a valid Cloud SQL `project:region:instance`.

    Uses `rsplit(":", 2)` so domain-scoped project IDs such as
    `example.com:my-project:us-central1:my-instance` parse cleanly.
    """
    if not isinstance(db_path, str):
        return False
    parts = db_path.rsplit(":", 2)
    if len(parts) != 3:
        return False
    project, region, instance = parts
    try:
        validate_gcp_project_id(project)
        validate_gcp_location(region)
    except ValueError:
        return False
    return bool(_CLOUD_SQL_INSTANCE_RE.fullmatch(instance))


def _is_db_secret_path(secret: Any) -> bool:
    return is_valid_secret_manager_path(secret)


def access_secret(secret_path: str, *, purpose: str = PURPOSE_DB) -> str:
    """Returns the decoded UTF-8 payload of a Secret Manager version.

    Validates the Secret Manager resource path strictly and enforces the
    purpose-split allowlist when restricted mode is enabled.
    """
    validated_path = check_secret_access(secret_path, purpose=purpose)
    request = secretmanager_v1.AccessSecretVersionRequest(name=validated_path)
    response = get_client().access_secret_version(request=request)
    return response.payload.data.decode("utf-8")


def get_db_secret(secret: Any, *, purpose: str = PURPOSE_DB) -> str:
    """Fetches a Secret Manager secret after strict path and policy checks."""
    if not _is_db_secret_path(secret):
        raise ValueError("Invalid Secret Manager resource path.")
    return access_secret(secret, purpose=purpose)


def get_model_secret(secret: Any) -> str:
    """Fetches a Secret Manager secret authorized for model configs."""
    return get_db_secret(secret, purpose=PURPOSE_MODEL)


def generate_ddl(data, db_name, comments_data=None):
    ddl_statements = []
    current_table = None
    if comments_data is None:
        comments_data = dict()

    for table_name, column_name, data_type in data:
        if table_name != current_table:
            if current_table is not None:
                ddl_statements.append(";\n")  # End previous table statement
            ddl_statements.append(f"CREATE TABLE {table_name} (\n")
            current_table = table_name

        column_comment = None
        if len(comments_data) > 0:
            try:
                column_comment = comments_data[db_name][table_name][column_name][
                    "column_description"
                ]
            except Exception as e:
                print(e)

        if column_comment is None:
            ddl_statements.append(f"    {column_name} {data_type},\n")
        else:
            ddl_statements.append(
                f"    {column_name} {data_type}, -- {column_comment} \n"
            )

    if current_table is not None:
        ddl_statements.append(");\n")  # End the last table statement

    return "".join(ddl_statements)


def unique_column_names(columns) -> list:
    """Returns the column names with a numeric suffix on each repeated name.

    Row._asdict(), dict(zip(columns, row)) and DataFrame.to_dict(orient="records")
    keep a single entry for a repeated column name (e.g. SELECT t1.name, t2.name),
    dropping the other values. Suffixing the repeats keeps every column in order.
    """
    taken = set(columns)
    seen = set()
    names = []
    for column in columns:
        name = column
        if name in seen:
            suffix = 1
            while f"{column}_{suffix}" in taken:
                suffix += 1
            name = f"{column}_{suffix}"
            taken.add(name)
        seen.add(name)
        names.append(name)
    return names


def rows_to_dicts(columns, rows) -> list[dict]:
    """Converts result rows to dicts, keeping columns that share a name."""
    names = unique_column_names(columns)
    return [dict(zip(names, row)) for row in rows]


# Prefix of every cached result key. Change it whenever the format of the cached
# rows changes, so results written by an older version are never read back.
# "rows-v2:" keeps the columns that share a name (see rows_to_dicts).
CACHE_KEY_PREFIX = "rows-v2:"

_SQLGLOT_DIALECT_ALIASES = {
    "alloydb": "postgres",
    "alloydb_omni": "postgres",
    "postgresql": "postgres",
    "spanner_pg": "postgres",
    "googlesql": "bigquery",
    "spanner": "bigquery",
    "spanner_gsql": "bigquery",
    "bigtable": "bigquery",
    "sqlserver": "tsql",
    "mssql": "tsql",
}

_ROLLBACK_READ_ONLY_STATEMENT_TYPES = (
    exp.Query,
    exp.Values,
    exp.Show,
    exp.Describe,
)

_ROLLBACK_DML_STATEMENT_TYPES = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
)

_ROLLBACK_DISALLOWED_DESCENDANT_TYPES = (
    exp.Alter,
    exp.Analyze,
    exp.Attach,
    exp.Cache,
    exp.Command,
    exp.Commit,
    exp.Copy,
    exp.Create,
    exp.Declare,
    exp.Detach,
    exp.Drop,
    exp.Export,
    exp.Grant,
    exp.Into,
    exp.Kill,
    exp.LoadData,
    exp.Pragma,
    exp.Refresh,
    exp.Revoke,
    exp.Rollback,
    exp.Set,
    exp.Transaction,
    exp.TruncateTable,
    exp.Use,
)

# Keywords that can start a semicolon-free statement (e.g. in T-SQL) and must
# not appear as unquoted implicit aliases (without an explicit `AS`).
_ROLLBACK_IMPLICIT_ALIAS_DISALLOWED_KEYWORDS = frozenset({
    "ABORT",
    "ALTER",
    "ATTACH",
    "BACKUP",
    "BEGIN",
    "CACHE",
    "CALL",
    "CHECK",
    "CHECKPOINT",
    "COMMIT",
    "CREATE",
    "DBCC",
    "DEALLOCATE",
    "DECLARE",
    "DENY",
    "DETACH",
    "DO",
    "DROP",
    "END",
    "EXEC",
    "EXECUTE",
    "EXPORT",
    "FLUSH",
    "GOTO",
    "GRANT",
    "IF",
    "IMPORT",
    "INSTALL",
    "KILL",
    "LOAD",
    "LOCK",
    "PRAGMA",
    "PREPARE",
    "PRINT",
    "RAISERROR",
    "RECONFIGURE",
    "REINDEX",
    "RELEASE",
    "RENAME",
    "RESET",
    "RESTORE",
    "RETURN",
    "REVOKE",
    "ROLLBACK",
    "SAVE",
    "SAVEPOINT",
    "SET",
    "SHUTDOWN",
    "START",
    "THROW",
    "TRAN",
    "TRANSACTION",
    "TRUNCATE",
    "UNDROP",
    "UNINSTALL",
    "UNLOCK",
    "USE",
    "VACUUM",
    "WAITFOR",
    "WHILE",
    "XA",
})

_GRAPH_GQL_DISALLOWED_KEYWORDS = frozenset({
    "ABORT",
    "ALTER",
    "BEGIN",
    "CALL",
    "COMMIT",
    "CREATE",
    "DECLARE",
    "DELETE",
    "DO",
    "DROP",
    "EXEC",
    "EXECUTE",
    "EXPORT",
    "GRANT",
    "INSERT",
    "LOAD",
    "MERGE",
    "REVOKE",
    "ROLLBACK",
    "SET",
    "START",
    "TRUNCATE",
    "UPDATE",
})

_EXPLAIN_OPTION_RE = re.compile(
    r"^(?:"
    r"QUERY\s+PLAN\b"
    r"|ANALY[SZ]E\b"
    r"|VERBOSE\b"
    r"|COSTS\b"
    r"|SETTINGS\b"
    r"|BUFFERS\b"
    r"|TIMING\b"
    r"|SUMMARY\b"
    r"|EXTENDED\b"
    r"|PARTITIONS\b"
    r"|FORMAT\s*=?\s*[A-Za-z_][A-Za-z0-9_]*\b"
    r"|\([^;()]*\)"
    r")\s*",
    re.IGNORECASE,
)

_REPLACE_INTO_RE = re.compile(
    r"^(?:(?:LOW_PRIORITY|DELAYED)\s+)?INTO\b",
    re.IGNORECASE,
)


class _RollbackGoogleSQLParser(_BigQueryDialect.Parser):
    """BigQuery/Spanner parser adding read-only pipe operators & sequence syntax."""

    def _parse_pipe_drop(self, query: exp.Query) -> exp.Query:
        self._advance()
        if not self._parse_csv(self._parse_column):
            self.raise_error("Expected column list after pipe DROP.")
        return query

    def _parse_pipe_rename(self, query: exp.Query) -> exp.Query:
        self._advance()
        if not self._parse_csv(lambda: self._parse_alias(self._parse_column())):
            self.raise_error("Expected column rename list after pipe RENAME.")
        return query

    def _parse_pipe_set(self, query: exp.Query) -> exp.Query:
        self._advance()
        exprs = self._parse_csv(self._parse_equality)
        if not exprs:
            self.raise_error("Expected assignments after pipe SET.")
        if isinstance(query, exp.Select):
            for expr in exprs:
                if expr is not None:
                    query.append("expressions", expr)
        return query

    def _parse_get_next_sequence_value(self) -> exp.Anonymous:
        self._match_text_seq("SEQUENCE")
        arg = self._parse_column()
        return exp.Anonymous(
            this="GET_NEXT_SEQUENCE_VALUE",
            expressions=[arg] if arg else [],
        )

    PIPE_SYNTAX_TRANSFORM_PARSERS = {
        **_BigQueryDialect.Parser.PIPE_SYNTAX_TRANSFORM_PARSERS,
        "DROP": lambda self, query: self._parse_pipe_drop(query),
        "RENAME": lambda self, query: self._parse_pipe_rename(query),
        "SET": lambda self, query: self._parse_pipe_set(query),
    }

    FUNCTION_PARSERS = {
        **_BigQueryDialect.Parser.FUNCTION_PARSERS,
        "GET_NEXT_SEQUENCE_VALUE": lambda self: self._parse_get_next_sequence_value(),
    }


class _RollbackMySQLParser(_MySQLDialect.Parser):
    """MySQL parser supporting INSERT/REPLACE ... SET syntax in sqlglot 29."""

    def _parse_insert(self):
        insert = super()._parse_insert()
        if (
            isinstance(insert, exp.Insert)
            and insert.expression is None
            and self._match(TokenType.SET)
        ):
            assignments = self._parse_csv(self._parse_equality)
            if not assignments:
                self.raise_error("Expected assignments after INSERT ... SET.")
            insert.set("settings", assignments)
            if not insert.args.get("conflict"):
                conflict = self._parse_on_conflict()
                if conflict:
                    insert.set("conflict", conflict)
        return insert


class _RollbackSQLiteParser(_SQLiteDialect.Parser):
    """SQLite parser supporting UPDATE OR <conflict> clauses."""

    _CONFLICT_ACTIONS = ("ABORT", "FAIL", "IGNORE", "REPLACE")

    def _parse_update(self) -> exp.Update:
        if self._match(TokenType.OR):
            if not self._match_texts(self._CONFLICT_ACTIONS):
                self.raise_error("Expected conflict resolution after UPDATE OR.")
        return super()._parse_update()


def _normalize_rollback_dialect(dialect: Optional[str]) -> Optional[str]:
    if not dialect:
        return None
    key = dialect.strip().lower()
    if not key:
        return None
    return _SQLGLOT_DIALECT_ALIASES.get(key, key)


def _strip_explain_options(expr_text: str) -> str:
    remaining = expr_text.strip()
    while remaining:
        match = _EXPLAIN_OPTION_RE.match(remaining)
        if not match:
            break
        remaining = remaining[match.end():].lstrip()
    return remaining


def _validate_spanner_graph_query(tokens: list) -> Optional[str]:
    """Validates a single read-only Spanner Graph GQL query."""
    # Allow only trailing semicolons at the very end.
    trimmed = list(tokens)
    while trimmed and trimmed[-1].token_type == TokenType.SEMICOLON:
        trimmed.pop()
    if len(trimmed) < 2:
        return "Incomplete GRAPH query is not allowed when rollback=True."
    for tok in trimmed:
        if tok.token_type == TokenType.SEMICOLON:
            return "Multi-statement GRAPH queries are not allowed when rollback=True."
        if tok.token_type in (TokenType.STRING, TokenType.IDENTIFIER):
            continue
        upper = tok.text.upper()
        if upper in _GRAPH_GQL_DISALLOWED_KEYWORDS:
            return f"Keyword '{upper}' is not allowed in GRAPH query when rollback=True."
    return None


def _check_implicit_keyword_aliases(
    statements: list,
    tokens: list,
) -> Optional[str]:
    """Rejects unquoted implicit aliases (without `AS`) that match statement keywords."""
    alias_counts: dict[str, int] = {}
    for stmt in statements:
        if stmt is None:
            continue
        for node in stmt.find_all((exp.Alias, exp.TableAlias)):
            ident = node.args.get("alias") if isinstance(node, exp.Alias) else node.this
            if isinstance(ident, exp.Identifier) and not ident.quoted:
                upper = ident.this.upper()
                if upper in _ROLLBACK_IMPLICIT_ALIAS_DISALLOWED_KEYWORDS:
                    alias_counts[upper] = alias_counts.get(upper, 0) + 1

    if not alias_counts:
        return None

    as_counts: dict[str, int] = {}
    for idx in range(1, len(tokens)):
        prev_tok = tokens[idx - 1]
        curr_tok = tokens[idx]
        if (
            prev_tok.token_type == TokenType.ALIAS
            and curr_tok.token_type not in (TokenType.IDENTIFIER, TokenType.STRING)
        ):
            upper = curr_tok.text.upper()
            if upper in alias_counts:
                as_counts[upper] = as_counts.get(upper, 0) + 1

    for kw, count in alias_counts.items():
        if count > as_counts.get(kw, 0):
            return (
                f"Statement or implicit alias '{kw}' is not allowed when rollback=True."
            )
    return None


def _check_table_alias_string_columns(statements: list, tokens: list) -> Optional[str]:
    """Rejects T-SQL proc-call syntax misparsed as `TableAlias(columns=['...'])`."""
    has_table_alias_cols = any(
        isinstance(node, exp.TableAlias) and bool(node.columns)
        for stmt in statements
        if stmt is not None
        for node in stmt.find_all(exp.TableAlias)
    )
    if not has_table_alias_cols:
        return None
    # Detect `<unquoted_ident> ( <string_literal> ... )` following a table ref,
    # e.g. `SELECT * FROM t sp_executesql('COMMIT')`.
    for idx in range(len(tokens) - 2):
        tok = tokens[idx]
        if (
            tok.token_type not in (TokenType.STRING, TokenType.NUMBER)
            and tokens[idx + 1].token_type == TokenType.L_PAREN
            and tokens[idx + 2].token_type == TokenType.STRING
        ):
            # Only flag when the AST actually attached a TableAlias with this name.
            name_upper = tok.text.upper()
            for stmt in statements:
                if stmt is None:
                    continue
                for node in stmt.find_all(exp.TableAlias):
                    if (
                        node.columns
                        and isinstance(node.this, exp.Identifier)
                        and node.this.this.upper() == name_upper
                    ):
                        return (
                            f"Statement or call '{tok.text}' is not allowed when rollback=True."
                        )
    return None


def _validate_ast_statement(
    stmt: exp.Expression,
    dialect_norm: Optional[str],
    read_only: bool,
    depth: int,
) -> Optional[str]:
    if isinstance(stmt, exp.Command):
        cmd_name = (stmt.name or "").upper()
        expr_text = stmt.expression.name if isinstance(stmt.expression, exp.Expression) else ""
        if cmd_name == "EXPLAIN":
            if depth >= 3:
                return "Nested EXPLAIN depth limit exceeded when rollback=True."
            inner = _strip_explain_options(expr_text)
            if not inner:
                return "Empty EXPLAIN statement is not allowed when rollback=True."
            return _validate_rollback_query_impl(
                inner,
                dialect_norm=dialect_norm,
                read_only=read_only,
                depth=depth + 1,
            )
        if (
            cmd_name == "REPLACE"
            and not read_only
            and dialect_norm in ("mysql", "sqlite")
            and depth < 3
        ):
            stripped = expr_text.lstrip()
            match = _REPLACE_INTO_RE.match(stripped)
            if match:
                into_idx = stripped.upper().find("INTO")
                rewritten = "INSERT " + stripped[into_idx:]
                return _validate_rollback_query_impl(
                    rewritten,
                    dialect_norm=dialect_norm,
                    read_only=False,
                    depth=depth + 1,
                )
        return f"Statement '{cmd_name or 'COMMAND'}' is not allowed when rollback=True."

    if isinstance(stmt, exp.Describe):
        target = stmt.this
        if target is None or isinstance(target, (exp.Table, exp.Column)):
            return None
        return _validate_ast_statement(target, dialect_norm, read_only, depth + 1)

    allowed_types = (
        _ROLLBACK_READ_ONLY_STATEMENT_TYPES
        if read_only
        else _ROLLBACK_READ_ONLY_STATEMENT_TYPES + _ROLLBACK_DML_STATEMENT_TYPES
    )
    if not isinstance(stmt, allowed_types):
        return (
            f"Statement '{type(stmt).__name__.upper()}' is not allowed when rollback=True."
        )

    for node in stmt.walk():
        if isinstance(node, _ROLLBACK_DISALLOWED_DESCENDANT_TYPES):
            return (
                f"Statement or clause '{type(node).__name__.upper()}' is not allowed when rollback=True."
            )
        if read_only and isinstance(node, _ROLLBACK_DML_STATEMENT_TYPES):
            return (
                f"Write statement '{type(node).__name__.upper()}' is not allowed when rollback=True."
            )
    return None


def _validate_rollback_query_impl(
    query: Optional[str],
    dialect_norm: Optional[str],
    read_only: bool,
    depth: int,
    allow_graph: bool = False,
) -> Optional[str]:
    if not query or not query.strip():
        return None

    try:
        dialect_obj = Dialect.get_or_raise(dialect_norm)
        tokens = dialect_obj.tokenize(query)
    except Exception as exc:
        return f"Query could not be safely tokenized when rollback=True: {exc}"

    has_exec_comment = "/*!" in query
    if has_exec_comment:
        for tok in tokens:
            for comment in tok.comments:
                if comment.startswith("!"):
                    return "Executable comments ('/*!') are not allowed when rollback=True."

    if not tokens:
        if has_exec_comment:
            return "Executable comments ('/*!') are not allowed when rollback=True."
        return None

    if (
        allow_graph
        and tokens[0].token_type == TokenType.VAR
        and tokens[0].text.upper() == "GRAPH"
    ):
        return _validate_spanner_graph_query(tokens)

    try:
        if dialect_norm == "bigquery":
            parser = _RollbackGoogleSQLParser(
                error_level=sqlglot.ErrorLevel.RAISE, dialect=dialect_obj
            )
        elif dialect_norm == "mysql":
            parser = _RollbackMySQLParser(
                error_level=sqlglot.ErrorLevel.RAISE, dialect=dialect_obj
            )
        elif dialect_norm == "sqlite":
            parser = _RollbackSQLiteParser(
                error_level=sqlglot.ErrorLevel.RAISE, dialect=dialect_obj
            )
        else:
            parser = dialect_obj.parser(error_level=sqlglot.ErrorLevel.RAISE)
        statements = parser.parse(tokens, query)
    except Exception as exc:
        return f"Query could not be safely parsed when rollback=True: {exc}"

    non_empty = [
        stmt for stmt in statements
        if stmt is not None and not isinstance(stmt, exp.Semicolon)
    ]
    if not non_empty:
        return None

    for stmt in non_empty:
        error = _validate_ast_statement(stmt, dialect_norm, read_only, depth)
        if error:
            return error

    alias_error = _check_implicit_keyword_aliases(non_empty, tokens)
    if alias_error:
        return alias_error

    table_alias_error = _check_table_alias_string_columns(non_empty, tokens)
    if table_alias_error:
        return table_alias_error

    return None


def validate_rollback_query(
    query: Optional[str],
    dialect: Optional[str] = None,
    read_only: bool = False,
) -> Optional[str]:
    """Validates SQL via a dialect-aware AST allowlist when rollback=True."""
    raw_dialect = dialect.strip().lower() if dialect else None
    dialect_norm = _normalize_rollback_dialect(dialect)
    return _validate_rollback_query_impl(
        query,
        dialect_norm=dialect_norm,
        read_only=read_only,
        depth=0,
        allow_graph=raw_dialect in ("spanner", "spanner_gsql"),
    )


def validate_rollback_queries(
    *queries: Optional[str],
    dialect: Optional[str] = None,
    read_only: bool = False,
) -> Optional[str]:
    """Validates one or more SQL query strings for rollback=True execution."""
    for query in queries:
        error = validate_rollback_query(
            query, dialect=dialect, read_only=read_only
        )
        if error:
            return error
    return None


def with_cache_execute(
    query: str,
    cache_scope,
    execution_method,
    cache_client: Any,
    rollback: bool = False,
    dialect: Optional[str] = None,
) -> Tuple[Any, Any, Any]:
    if rollback:
        error = validate_rollback_query(query, dialect=dialect)
        if error:
            return [], None, error

    try:
        # Format the query for consistency
        query = sqlparse.format(query, reindent=True, keyword_case="upper")
    except Exception as e:
        logging.warning(f"Failed to format query: {query} with error: {e}")

    # Generate a structured hash of the query and database identity so query
    # text and scope fields cannot collide across boundaries.
    if isinstance(cache_scope, (tuple, list)):
        scope_payload = [str(part) for part in cache_scope]
    else:
        scope_payload = str(cache_scope)
    key_payload = json.dumps([query, scope_payload], separators=(",", ":"))
    query_hash = (
        CACHE_KEY_PREFIX
        + hashlib.sha256(key_payload.encode("utf-8")).hexdigest()
    )

    # Attempt to retrieve from cache
    try:
        cached_result = cache_client.get(query_hash)
        if cached_result:
            logging.debug(f"Using cached result for query: {query}")
            return safe_pickle_loads(cached_result), None, None
    except Exception as e:
        logging.warning(f"Failed to retrieve query from cache: {e}")

    # Execute the query using the internal execute method
    if rollback:
        result, _, error = execution_method(query, rollback=True)
    else:
        result, _, error = execution_method(query)

    # If successful, store the result in the cache
    if not error:
        try:
            cache_client.set(query_hash, pickle.dumps(result))
            logging.debug(f"Cached result for query: {query}")
        except Exception as e:
            logging.warning(f"Failed to cache query result: {e}")

    return result, None, error


def get_cache_client(config):
    cache_client = None
    if config.get("redis_host", None):
        try:
            redis_host = config["redis_host"]
            redis_port = config.get("redis_port", 6379)
            redis_db_id = config.get("redis_db_id", 0)
            logging.info(
                f"Found Redis config in db_config. redis_host: {redis_host} redis_port: {redis_port} redis_db_id: {redis_db_id}"
            )
            cache_client = redis.StrictRedis(
                host=redis_host, port=redis_port, db=redis_db_id
            )
        except Exception as e:
            logging.warning(
                f"redis_host is found in db_config but failed to connect: {e}"
            )
    return cache_client
