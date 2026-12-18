from google.cloud import secretmanager_v1
from typing import Any, Optional, Tuple
import sqlparse
from sqlparse import tokens as sqlparse_tokens
import logging
import hashlib
import json
import pickle
import redis
import re
from dataclasses import dataclass, field
from util.safe_pickle import safe_pickle_loads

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


def _is_db_secret_path(secret: str) -> bool:
    pattern = r"^projects/[^/]+/secrets/[^/]+/versions/\d+$"
    return bool(re.match(pattern, secret))


def access_secret(secret_path: str) -> str:
    """Returns the decoded UTF-8 payload of a Secret Manager version.

    Caller is responsible for validating the resource path shape.
    """
    request = secretmanager_v1.AccessSecretVersionRequest(name=secret_path)
    response = get_client().access_secret_version(request=request)
    return response.payload.data.decode("utf-8")


def get_db_secret(secret):
    if not _is_db_secret_path(secret):
        raise ValueError(
            "secret manager path not parsable. Could not recover password for DB."
        )
    return access_secret(secret)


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

_ROLLBACK_DISALLOWED_KEYWORDS = frozenset({
    "ABORT",
    "COMMIT",
    "END",
    "ROLLBACK",
    "BEGIN",
    "START",
    "SAVEPOINT",
    "RELEASE",
    "PREPARE",
    "DEALLOCATE",
    "EXEC",
    "EXECUTE",
    "DO",
    "CALL",
    "IF",
    "WHILE",
    "XA",
    "LOCK",
    "UNLOCK",
    "USE",
    "CREATE",
    "ALTER",
    "DROP",
    "UNDROP",
    "TRUNCATE",
    "RENAME",
    "GRANT",
    "REVOKE",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "PRAGMA",
    "REINDEX",
    "ANALYZE",
    "OPTIMIZE",
    "REPAIR",
    "CACHE",
    "CHECK",
    "IMPORT",
    "INSTALL",
    "UNINSTALL",
    "FLUSH",
    "RESET",
    "EXPORT",
    "LOAD",
})

# Keywords disallowed even mid-statement at top level (outside literals,
# quoted identifiers, qualified `.col`, and `AS col`), closing semicolon-free
# multi-statement batches such as T-SQL on SQLServerDB.
_ROLLBACK_DISALLOWED_EMBEDDED_KEYWORDS = frozenset({
    "ABORT",
    "COMMIT",
    "ROLLBACK",
    "BEGIN",
    "SAVEPOINT",
    "PREPARE",
    "DEALLOCATE",
    "EXEC",
    "EXECUTE",
    "WHILE",
    "XA",
    "UNLOCK",
    "CREATE",
    "ALTER",
    "DROP",
    "UNDROP",
    "TRUNCATE",
    "RENAME",
    "GRANT",
    "REVOKE",
    "ATTACH",
    "DETACH",
    "VACUUM",
    "PRAGMA",
    "REINDEX",
    "ANALYZE",
    "OPTIMIZE",
    "REPAIR",
    "FLUSH",
})

# Context-sensitive keywords disallowed mid-statement only when paired with a
# statement-specific following keyword (avoids false positives on bare column
# names such as `SELECT start, check FROM metrics`).
_ROLLBACK_DISALLOWED_EMBEDDED_PAIRS = {
    "CACHE": frozenset({"INDEX"}),
    "CHECK": frozenset({"TABLE"}),
    "EXPORT": frozenset({"DATA"}),
    "IMPORT": frozenset({"TABLE"}),
    "INSTALL": frozenset({"PLUGIN", "COMPONENT"}),
    "LOAD": frozenset({"DATA", "XML", "INDEX"}),
    "LOCK": frozenset({"TABLE", "TABLES"}),
    "RELEASE": frozenset({"SAVEPOINT"}),
    "START": frozenset({"TRANSACTION", "REPLICA", "SLAVE"}),
    "UNINSTALL": frozenset({"PLUGIN", "COMPONENT"}),
}

_ROLLBACK_DISALLOWED_SET_TARGETS = frozenset({
    "AUTOCOMMIT",
    "IMPLICIT_TRANSACTIONS",
    "PASSWORD",
    "TRANSACTION",
})

_ROLLBACK_STATEMENT_STARTERS = frozenset({
    "SELECT",
    "WITH",
    "INSERT",
    "UPDATE",
    "DELETE",
    "MERGE",
    "REPLACE",
    "SHOW",
    "EXPLAIN",
    "DESCRIBE",
    "DESC",
    "VALUES",
})

_ROLLBACK_EXPR_PREDECESSORS = frozenset({
    "=",
    ",",
    "+",
    "-",
    "*",
    "/",
    "(",
    "||",
})


def validate_rollback_query(query: Optional[str]) -> Optional[str]:
    """Rejects transaction-control, DDL, and session-escape SQL when rollback=True."""
    if not query or not query.strip():
        return None
    for statement in sqlparse.parse(query):
        tokens = []
        for tok in statement.flatten():
            if tok.ttype in sqlparse_tokens.Comment:
                if tok.value.lstrip().startswith("/*!"):
                    return "Executable comments ('/*!') are not allowed when rollback=True."
                continue
            if tok.is_whitespace:
                continue
            tokens.append(tok)

        at_stmt_start = True
        paren_depth = 0
        case_depth = 0
        in_set = False
        in_update_dml = False
        seen_update_set = False
        seen_conflict = False

        for i, tok in enumerate(tokens):
            val = tok.value
            if val == ";":
                at_stmt_start = True
                paren_depth = 0
                case_depth = 0
                in_set = False
                in_update_dml = False
                seen_update_set = False
                seen_conflict = False
                continue

            if at_stmt_start and val == "(":
                continue

            if val == "(":
                paren_depth += 1
                continue
            if val == ")":
                paren_depth = max(0, paren_depth - 1)
                continue

            # sqlparse classifies double-quoted identifiers as Literal.String.Symbol.
            is_double_quoted = tok.ttype == sqlparse_tokens.Literal.String.Symbol
            is_literal = (
                tok.ttype in sqlparse_tokens.Literal and not is_double_quoted
            )
            if is_literal:
                at_stmt_start = False
                continue

            is_quoted_ident = is_double_quoted or (
                bool(val) and val[0] in ("`", "[", '"', "'")
            )
            is_qualified = (
                i >= 2
                and tokens[i - 1].value == "."
                and (
                    tokens[i - 2].ttype not in sqlparse_tokens.Literal
                    or tokens[i - 2].ttype == sqlparse_tokens.Literal.String.Symbol
                )
            )
            prev_kw = tokens[i - 1].value.upper() if i > 0 else ""
            next_kw = (
                tokens[i + 1].value.upper() if i + 1 < len(tokens) else ""
            )
            is_alias = prev_kw == "AS"
            kw = val.upper()

            if at_stmt_start:
                at_stmt_start = False
                if not is_quoted_ident and kw in _ROLLBACK_DISALLOWED_KEYWORDS:
                    return (
                        f"Statement '{kw}' is not allowed when rollback=True."
                    )
                if not is_quoted_ident and kw == "SET":
                    in_set = True
                elif not is_quoted_ident and kw == "UPDATE":
                    in_update_dml = True
                continue

            if not is_quoted_ident and not is_qualified and not is_alias:
                if kw == "CASE":
                    case_depth += 1
                    continue
                if kw == "END":
                    if case_depth > 0:
                        case_depth -= 1
                        continue
                    if paren_depth == 0:
                        return "Statement 'END' is not allowed when rollback=True."
                    continue

            if paren_depth > 0:
                continue

            is_stmt_starter = (
                not is_quoted_ident
                and not is_qualified
                and not is_alias
                and kw in _ROLLBACK_STATEMENT_STARTERS
                and next_kw != "("
                and prev_kw not in _ROLLBACK_EXPR_PREDECESSORS
            )
            if in_set and is_stmt_starter:
                in_set = False

            if in_set:
                if (
                    not is_quoted_ident
                    and not is_qualified
                    and kw == "DEFAULT"
                    and next_kw == "ROLE"
                ):
                    return (
                        "SET 'DEFAULT ROLE' is not allowed when rollback=True."
                    )
                ident = kw.strip("`\"[]@")
                if ident in _ROLLBACK_DISALLOWED_SET_TARGETS:
                    return (
                        f"SET '{ident}' is not allowed when rollback=True."
                    )

            if is_quoted_ident or is_qualified or is_alias:
                continue

            if kw == "CONFLICT" and prev_kw == "ON":
                seen_conflict = True
                continue

            if kw == "UPDATE" and prev_kw not in ("FOR", "OF", "KEY"):
                in_set = False
                in_update_dml = True
                seen_update_set = False
                continue

            if is_stmt_starter:
                in_update_dml = False
                seen_update_set = False
                seen_conflict = False
                continue

            if kw in _ROLLBACK_DISALLOWED_EMBEDDED_KEYWORDS:
                return (
                    f"Statement '{kw}' is not allowed when rollback=True."
                )
            if (
                kw in _ROLLBACK_DISALLOWED_EMBEDDED_PAIRS
                and next_kw in _ROLLBACK_DISALLOWED_EMBEDDED_PAIRS[kw]
            ):
                return (
                    f"Statement '{kw} {next_kw}' is not allowed when rollback=True."
                )
            if kw == "USE" and next_kw not in ("INDEX", "KEY", "FROM", ",", ")"):
                return "Statement 'USE' is not allowed when rollback=True."
            if kw == "IF" and next_kw != "(":
                return "Statement 'IF' is not allowed when rollback=True."
            if kw == "DO":
                if seen_conflict:
                    seen_conflict = False
                else:
                    return "Statement 'DO' is not allowed when rollback=True."
            if kw == "SET":
                if in_update_dml and not seen_update_set:
                    seen_update_set = True
                elif (
                    prev_kw not in ("CHARACTER", "FROM", "JOIN")
                    and next_kw not in ("FROM", ",", ")")
                ):
                    in_set = True
    return None


def validate_rollback_queries(*queries: Optional[str]) -> Optional[str]:
    """Validates one or more SQL query strings for rollback=True execution."""
    for query in queries:
        error = validate_rollback_query(query)
        if error:
            return error
    return None


def with_cache_execute(
    query: str,
    cache_scope,
    execution_method,
    cache_client: Any,
    rollback: bool = False,
) -> Tuple[Any, Any, Any]:
    if rollback:
        error = validate_rollback_query(query)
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
