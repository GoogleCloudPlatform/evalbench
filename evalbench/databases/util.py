from google.cloud import secretmanager_v1
from typing import Any, Optional, Tuple
import sqlparse
from sqlparse import tokens as sqlparse_tokens
import logging
import hashlib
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
    "FLUSH",
    "RESET",
    "EXPORT",
    "LOAD",
})

_ROLLBACK_DISALLOWED_SET_TARGETS = frozenset({
    "AUTOCOMMIT",
    "IMPLICIT_TRANSACTIONS",
    "TRANSACTION",
})


def validate_rollback_query(query: Optional[str]) -> Optional[str]:
    """Rejects transaction-control, DDL, and session-escape SQL when rollback=True."""
    if not query or not query.strip():
        return None
    for statement in sqlparse.parse(query):
        all_tokens = list(statement.flatten())
        for tok in all_tokens:
            if (
                tok.ttype in sqlparse_tokens.Comment
                and tok.value.lstrip().startswith("/*!")
            ):
                return "Executable comments ('/*!') are not allowed when rollback=True."
        tokens = [
            tok for tok in all_tokens
            if not tok.is_whitespace and tok.ttype not in sqlparse_tokens.Comment
        ]
        idx = 0
        while idx < len(tokens) and tokens[idx].value in ("(", ";"):
            idx += 1
        if idx >= len(tokens):
            continue
        first_kw = tokens[idx].value.upper()
        if first_kw in _ROLLBACK_DISALLOWED_KEYWORDS:
            return (
                f"Statement '{first_kw}' is not allowed when rollback=True."
            )
        if first_kw == "SET":
            for tok in tokens[idx + 1:]:
                if tok.ttype in sqlparse_tokens.Literal:
                    continue
                ident = tok.value.upper().strip("`\"[]@")
                if ident in _ROLLBACK_DISALLOWED_SET_TARGETS:
                    return (
                        f"SET '{ident}' is not allowed when rollback=True."
                    )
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

    # Generate a hash of the query and the identity of the database
    query_hash = CACHE_KEY_PREFIX + hashlib.sha256((query + str(cache_scope)).encode()).hexdigest()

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
