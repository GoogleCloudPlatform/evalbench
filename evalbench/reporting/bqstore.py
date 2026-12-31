from collections.abc import Iterator, Sequence
import json
import logging
import re
import time
from typing import Any
import urllib.parse
import uuid

from google.api_core.exceptions import (
    Conflict,
    NotFound,
    PreconditionFailed,
)
from google.cloud import bigquery
from google.cloud.bigquery import retry as bq_retry
import pandas as pd
from reporting.report import Reporter, STORETYPE
from reporting.runstats import _SUITE_COLUMNS
import requests
from util.gcp import get_gcp_project
from util.redaction import REDACTED_PRIVATE_KEY, compact_json, redact_field

try:
    import google.colab  # type: ignore
    from IPython.display import display, HTML  # type: ignore

    _IN_COLAB = True
except ImportError:
    _IN_COLAB = False

_DEFAULT_CHUNK_SIZE = 500
# BigQuery tabledata.insertAll caps each HTTP request at 10 MB; flush below 8 MiB
# so large multi-turn conversation_history rows stay well below the wire cap.
_MAX_STREAMING_REQUEST_BYTES = 8 * 1024 * 1024
# Per-row insertAll JSON wrapper: {"json": <row>, "insertId": "<uuid4>"},
_INSERT_ROW_WRAPPER_OVERHEAD_BYTES = 64
_TRUNCATION_SUFFIX = "... [truncated for BigQuery streaming size limit]"
_MAX_SCHEMA_UPDATE_RETRIES = 5
# Per-attempt HTTP request timeout passed to insert_rows_json() so stalled
# sockets time out into retry instead of hanging indefinitely.
_STREAMING_REQUEST_TIMEOUT_SECONDS = 30.0


def _should_retry_streaming_transport(exc: Exception) -> bool:
    """Delegates to BigQuery's retry predicate while never retrying SSLError.

    Older google-cloud-bigquery releases (including 3.40.1) match SSLError via
    its requests.exceptions.ConnectionError base class, even though
    insert_rows_json treats SSLError as a non-retryable request failure.
    """
    if isinstance(exc, requests.exceptions.SSLError):
        return False
    return bq_retry.DEFAULT_RETRY._predicate(exc)


# Delegate HTTP/transport retries to google-cloud-bigquery's built-in retry
# policy (covers rateLimitExceeded including 403, backendError, internalError,
# badGateway, 429/500/502/503, requests/TransportError, excluding SSLError),
# bounded to 120s so outer schema-lag retries never stack multiple 600s waits.
_STREAMING_TRANSPORT_RETRY = bq_retry.DEFAULT_RETRY.with_predicate(
    _should_retry_streaming_transport
).with_deadline(120.0)
# BigQuery insertAll metadata cache can lag after create_table or update_table;
# total backoff budget is 120s (2 + 4 + 8 + 16 + 30 + 30 + 30).
_STREAMING_RETRY_DELAYS = (2, 4, 8, 16, 30, 30, 30)
_NO_SUCH_FIELD_RE = re.compile(r"no such field:\s*([^\s,;:]+)", re.IGNORECASE)
_ARRAY_INDEX_RE = re.compile(r"\[\d+\]")
_SUMMARY_AND_SCORES_INT_COLS = frozenset({
    "metric_score",
    "totalLatencyMs",
    "total_results_count",
    "correct_results_count",
})
_SUMMARY_AND_SCORES_INT_COLS_LOWER = frozenset(
    col.lower() for col in _SUMMARY_AND_SCORES_INT_COLS
)
_SUITE_COLUMNS_LOWER = frozenset(col.lower() for col in _SUITE_COLUMNS)
_TRANSIENT_ROW_ERROR_REASONS = frozenset({
    "backendError",
    "internalError",
    "rateLimitExceeded",
    "timeout",
})

_REPORT_QUERY = """
WITH all_runs_with_set_tag AS (
    SELECT
        job_id,
        database,
        REPLACE(REPLACE(REPLACE(dialects, '[', ''),']',''),'\\\'','') AS dialect,
        id,
        nl_prompt,
        trim(generated_sql) AS generated_sql,
        golden_sql AS golden_sqls,
        eval_query AS eval_sqls,
        CASE
            WHEN generated_error IS NOT NULL THEN generated_error
            ELSE generated_result
        END AS generated_result,
        CASE
            WHEN golden_error IS NOT NULL THEN golden_error
            ELSE golden_result
        END AS golden_result,
        eval_results AS generated_eval_result,
        golden_eval_results AS golden_eval_result,
        DATE(run_time) AS date_of_eval
    FROM __DATASET__.results
    WHERE job_id = @eval_id
)
SELECT
    *,
    comparator = @correctness_scorer AS is_correctness_score,
    '__PROJECT_ID__' AS project_id
FROM all_runs_with_set_tag AS eval
LEFT JOIN (
    SELECT
        id,
        job_id,
        score,
        COALESCE(dialects[SAFE_OFFSET(0)],'') AS dialect,
        database,
        comparator,
        IFNULL(comparison_logs, '') AS comparison_logs
    FROM __DATASET__.scores
) AS scores USING (job_id, id, dialect, database)
ORDER BY date_of_eval DESC;
"""


def _column_name(name) -> str:
    """Returns `name` as a column name that BigQuery accepts.

    A column name has only letters, digits, and underscores, and it does not
    start with a digit.
    """
    name = re.sub(r"[^A-Za-z0-9_]", "_", str(name))
    return f"_{name}" if name[:1].isdigit() else name


def _split_dataframe(df: pd.DataFrame, chunk_size: int) -> Iterator[pd.DataFrame]:
    """Splits a pandas DataFrame into chunks of a specified size."""
    num_chunks = len(df) // chunk_size + (len(df) % chunk_size > 0)
    for i in range(num_chunks):
        start = i * chunk_size
        end = (i + 1) * chunk_size
        yield df[start:end]


def _infer_schema(
    df: pd.DataFrame, store_type: STORETYPE | None = None
) -> list[bigquery.SchemaField]:
    """Infers BigQuery SchemaFields via pandas-gbq with EvalBench overrides."""
    # Lazy import so importing reporting.bqstore (via reporting/__init__.py on
    # every startup) does not load pandas-gbq unless creating a table or adding
    # columns. google-cloud-bigquery itself delegates to this helper in place
    # of its deprecated _pandas_helpers.dataframe_to_bq_schema.
    from pandas_gbq.schema.pandas_to_bigquery import (
        dataframe_to_bigquery_fields,
    )

    overrides: list[bigquery.SchemaField] = []
    if store_type in (STORETYPE.SUMMARY, STORETYPE.SCORES):
        overrides = [
            bigquery.SchemaField(str(col), "INTEGER")
            for col in df.columns
            if str(col).lower() in _SUMMARY_AND_SCORES_INT_COLS_LOWER
        ]

    fields = list(
        dataframe_to_bigquery_fields(
            df, override_bigquery_fields=overrides or None, index=False
        )
    )
    if store_type in (STORETYPE.SUMMARY, STORETYPE.SCORES):
        # Preserve legacy bqstore behavior: non-int float columns in SUMMARY /
        # SCORES are stored as STRING to avoid int/float schema lock conflicts.
        # Multi-trial suite stats stay floats so BigQuery SQL can aggregate them.
        # `score` is STRING even if the first batch has only ints, for example
        # the 0 of each failed judge, because later scores can be fractional.
        fields = [
            bigquery.SchemaField(f.name, "STRING")
            if (
                f.mode != "REPEATED"
                and f.field_type.upper() in ("FLOAT", "FLOAT64")
                and f.name.lower() not in _SUITE_COLUMNS_LOWER
            )
            or (store_type == STORETYPE.SCORES and f.name.lower() == "score")
            else f
            for f in fields
        ]
    return fields


def _element_field(field: bigquery.SchemaField) -> bigquery.SchemaField:
    """Returns the schema for one item of a repeated field."""
    return bigquery.SchemaField(
        field.name, field.field_type, mode="NULLABLE", fields=field.fields
    )


def _coerce_json_value(
    val: Any,
    field: bigquery.SchemaField | None,
    *,
    round_float_to_int: bool = False,
) -> Any:
    """Normalizes a pandas.to_json() value for BigQuery tabledata.insertAll."""
    if val is None:
        return None
    if field is not None and field.mode == "REPEATED":
        items = val if isinstance(val, list) else [val]
        elem_field = _element_field(field)
        return [
            v for e in items
            if (v := _coerce_json_value(e, elem_field)) is not None
        ]

    ftype = field.field_type.upper() if field is not None else "STRING"
    if ftype == "STRING":
        if isinstance(val, str):
            return val
        if isinstance(val, float):
            return str(int(val)) if val.is_integer() else str(val)
        return (
            json.dumps(val, allow_nan=False)
            if isinstance(val, (dict, list))
            else str(val)
        )

    # Empty strings in dtype="string" DataFrames represent NULL for non-STRING columns.
    if isinstance(val, str) and not val.strip():
        return None
    if ftype in ("INTEGER", "INT64") and isinstance(val, float):
        # Nullable pandas int columns widen to float64 (e.g. 1.0); convert exact
        # whole floats losslessly, and only round non-integral floats on the
        # legacy SUMMARY/SCORES integer columns.
        if val.is_integer():
            return int(val)
        if round_float_to_int:
            return int(round(val))
        return val
    if ftype == "DATETIME":
        try:
            ts = pd.Timestamp(val)
        except (TypeError, ValueError):
            return val
        if pd.isna(ts):
            return None
        if ts.tzinfo is not None:
            ts = ts.tz_convert("UTC").tz_localize(None)
        return ts.isoformat(timespec="microseconds")
    if ftype == "DATE" and isinstance(val, str) and "T" in val:
        return val.split("T", 1)[0]
    if ftype == "JSON" and not isinstance(val, str):
        return json.dumps(val, allow_nan=False)
    return val


def _redact_bq_field(
    name: str, value: Any, field: bigquery.SchemaField | None
) -> Any:
    """Preserves schema identifiers but redacts keys inside free-form JSON."""
    if field is None or value is None:
        return redact_field(name, value)
    if field.mode == "REPEATED" and isinstance(value, list):
        elem_field = _element_field(field)
        return [_redact_bq_field(name, item, elem_field) for item in value]
    field_type = field.field_type.upper()
    if field_type in ("RECORD", "STRUCT") and isinstance(value, dict):
        children = {f.name.lower(): f for f in field.fields}
        return {
            key: _redact_bq_field(key, item, children.get(key.lower()))
            for key, item in value.items()
        }
    # Nested JSON fields arrive as objects if the parent is a RECORD.
    if field_type == "JSON" and not isinstance(value, str):
        value = compact_json(value)
    redacted = redact_field(name, value)
    # insertAll expects JSON text even when a marker replaces the whole field.
    if field_type == "JSON" and redacted == REDACTED_PRIVATE_KEY:
        return json.dumps(redacted)
    return redacted


def _dataframe_to_json_rows(
    chunk: pd.DataFrame,
    schema: Sequence[bigquery.SchemaField],
    store_type: STORETYPE | None = None,
) -> list[dict[str, Any]]:
    """Converts a DataFrame chunk to BigQuery insertAll JSON dicts via pandas.to_json()."""
    schema_by_lower = {field.name.lower(): field for field in schema}
    round_int_cols = (
        _SUMMARY_AND_SCORES_INT_COLS_LOWER
        if store_type in (STORETYPE.SUMMARY, STORETYPE.SCORES)
        else frozenset()
    )
    # pandas.to_json() handles NumPy scalars, NaN/Inf/pd.NA/pd.NaT -> null
    # (including inside nested dicts/lists), exact 64-bit ints, and ISO dates.
    raw_rows = json.loads(
        chunk.to_json(
            orient="records",
            date_format="iso",
            date_unit="us",
            default_handler=str,
        )
    )
    rows: list[dict[str, Any]] = []
    for record in raw_rows:
        row: dict[str, Any] = {}
        for col, val in record.items():
            field = schema_by_lower.get(str(col).lower())
            target_col = field.name if field is not None else str(col)
            should_round = (
                field is not None
                and field.mode != "REPEATED"
                and field.name.lower() in round_int_cols
            )
            coerced = _coerce_json_value(
                val, field, round_float_to_int=should_round
            )
            if coerced is not None:
                row[target_col] = _redact_bq_field(target_col, coerced, field)
        rows.append(row)
    return rows


def _serialized_row_bytes(row: dict[str, Any]) -> int:
    """Returns approximate wire size of a row including insertAll wrapper."""
    return (
        len(json.dumps(row, allow_nan=False).encode("utf-8"))
        + _INSERT_ROW_WRAPPER_OVERHEAD_BYTES
    )


def _string_column_names(
    schema: Sequence[bigquery.SchemaField],
) -> frozenset[str]:
    """Returns non-repeated STRING column names safe to truncate on oversize."""
    return frozenset(
        f.name
        for f in schema
        if f.mode != "REPEATED" and f.field_type.upper() == "STRING"
    )


def _truncate_str_to_json_bytes(
    val: str, target_json_bytes: int
) -> str | None:
    """Shrinks a STRING to its byte budget or the smallest marked preview."""
    # BigQuery STRING columns can hold JSON transcripts. Compact them before
    # discarding any content. Never cut through a JSON token on the wire.
    original_bytes = len(json.dumps(val))
    cur_bytes = original_bytes
    compact = None
    try:
        decoded = json.loads(val)
    except (ValueError, RecursionError):
        is_json = False
    else:
        is_json = True
        try:
            candidate = compact_json(decoded)
        except (ValueError, RecursionError):
            pass  # Keep the original text for the preview.
        else:
            # Escaped line separators and normalized numbers can cost more bytes.
            compact_bytes = len(json.dumps(candidate))
            if compact_bytes < original_bytes:
                if compact_bytes <= target_json_bytes:
                    return candidate
                compact = candidate
                cur_bytes = compact_bytes
                val = compact
            if isinstance(decoded, str):
                val = decoded

    def preview(cut: int) -> str:
        text = val[:cut] + _TRUNCATION_SUFFIX
        return compact_json(text) if is_json else text

    suffix = preview(0)
    min_bytes = len(json.dumps(suffix))
    if cur_bytes <= min_bytes:
        # Another column can supply the remaining savings.
        return compact
    budget = max(0, target_json_bytes - min_bytes)
    cut = min(len(val), int(len(val) * (budget / cur_bytes)))
    while cut > 0:
        candidate = preview(cut)
        cand_bytes = len(json.dumps(candidate))
        if cand_bytes <= target_json_bytes:
            return candidate
        overflow = cand_bytes - target_json_bytes
        step = max(1, int(overflow * (cut / max(1, cand_bytes - min_bytes))) + 1)
        cut = max(0, cut - step)
    return suffix


def _fit_row_to_limit(
    row: dict[str, Any],
    string_cols: frozenset[str],
    max_bytes: int,
    table: str,
) -> dict[str, Any] | None:
    """Fits a single row within `max_bytes` by truncating STRING columns.

    Returns the original row if already within budget, a copy with the largest
    non-repeated STRING columns truncated if needed, or None if the row still
    exceeds `max_bytes` (e.g. an oversized JSON/RECORD/REPEATED field).
    """
    original_bytes = _serialized_row_bytes(row)
    if original_bytes <= max_bytes:
        return row

    truncated = dict(row)
    truncated_cols: list[str] = []
    unshrinkable: set[str] = set()
    current_bytes = original_bytes

    while current_bytes > max_bytes:
        candidates = [
            (
                len(json.dumps(val, allow_nan=False).encode("utf-8")),
                col,
                val,
            )
            for col, val in truncated.items()
            if col in string_cols
            and col not in unshrinkable
            and isinstance(val, str)
        ]
        if not candidates:
            break
        val_bytes, col, val = max(candidates)
        target = val_bytes - (current_bytes - max_bytes)
        shrunk = _truncate_str_to_json_bytes(val, target)
        unshrinkable.add(col)
        if shrunk is None or len(json.dumps(shrunk)) >= val_bytes:
            continue
        truncated[col] = shrunk
        truncated_cols.append(col)
        current_bytes = _serialized_row_bytes(truncated)

    row_ident = (
        row.get("id")
        or row.get("eval_id")
        or row.get("scenario_id")
        or row.get("job_id")
    )
    if current_bytes > max_bytes:
        logging.error(
            "Skipping oversized BigQuery streaming row for %s "
            "(id=%s, bytes=%d, limit=%d) after truncating STRING columns %s.",
            table,
            row_ident,
            current_bytes,
            max_bytes,
            truncated_cols,
        )
        return None

    logging.warning(
        "Truncated oversized BigQuery streaming row for %s "
        "(id=%s, original_bytes=%d, truncated_bytes=%d, limit=%d, columns=%s).",
        table,
        row_ident,
        original_bytes,
        current_bytes,
        max_bytes,
        truncated_cols,
    )
    return truncated


def _fit_rows_with_positions(
    positions: Sequence[int],
    rows: Sequence[dict[str, Any]],
    schema: Sequence[bigquery.SchemaField],
    max_bytes: int,
    table: str,
    row_ids: Sequence[str] | None = None,
    skipped_rows: list[str] | None = None,
) -> tuple[list[int], list[dict[str, Any]], list[str]]:
    """Applies `_fit_row_to_limit` while keeping positions and row_ids aligned."""
    string_cols = _string_column_names(schema)
    kept_positions: list[int] = []
    kept_rows: list[dict[str, Any]] = []
    kept_row_ids: list[str] = []
    for idx, (pos, row) in enumerate(zip(positions, rows)):
        fitted = _fit_row_to_limit(row, string_cols, max_bytes, table)
        if fitted is None:
            if skipped_rows is not None:
                row_ident = (
                    row.get("id")
                    or row.get("eval_id")
                    or row.get("scenario_id")
                    or row.get("job_id")
                    or f"pos={pos}"
                )
                skipped_rows.append(
                    f"{row_ident} ({_serialized_row_bytes(row)} bytes)"
                )
            continue
        kept_positions.append(pos)
        kept_rows.append(fitted)
        if row_ids is not None:
            kept_row_ids.append(row_ids[idx])
    return kept_positions, kept_rows, kept_row_ids


def _iter_streaming_batches(
    rows: Sequence[dict[str, Any]],
    max_rows: int,
    max_bytes: int | None = None,
) -> Iterator[list[dict[str, Any]]]:
    """Splits JSON rows by both count and serialized byte size for insertAll."""
    if max_bytes is None:
        max_bytes = _MAX_STREAMING_REQUEST_BYTES
    batch: list[dict[str, Any]] = []
    batch_bytes = 0
    for row in rows:
        row_bytes = _serialized_row_bytes(row)
        if batch and (
            len(batch) >= max_rows or batch_bytes + row_bytes > max_bytes
        ):
            yield batch
            batch = []
            batch_bytes = 0
        batch.append(row)
        batch_bytes += row_bytes
    if batch:
        yield batch


def _extract_missing_field_paths(
    errors: Sequence[dict[str, Any]],
) -> list[str | None]:
    """Extracts field paths from 'no such field' insertAll row errors."""
    paths: list[str | None] = []
    for row_err in errors:
        for err in row_err.get("errors") or []:
            message = str(err.get("message") or "")
            if "no such field" not in message.lower():
                continue
            match = _NO_SUCH_FIELD_RE.search(message)
            msg_path = (
                _ARRAY_INDEX_RE.sub("", match.group(1)).strip("`\"'").rstrip(".")
                if match
                else ""
            )
            loc_raw = str(err.get("location") or "").strip()
            loc_path = (
                _ARRAY_INDEX_RE.sub("", loc_raw).strip("`\"'").rstrip(".")
                if loc_raw
                else ""
            )
            if loc_path and (
                not msg_path
                or loc_path.lower() == msg_path.lower()
                or loc_path.lower().endswith("." + msg_path.lower())
            ):
                paths.append(loc_path)
            elif msg_path:
                paths.append(msg_path)
            else:
                paths.append(None)
    return paths


def _schema_contains_field_path(
    schema: Sequence[bigquery.SchemaField], field_path: str
) -> bool:
    """Returns True when a dot-separated field path exists in `schema`."""
    parts = [part.lower() for part in field_path.split(".") if part]
    if not parts:
        return False
    current_fields = schema
    for part in parts:
        match = next(
            (f for f in current_fields if f.name.lower() == part), None
        )
        if match is None:
            return False
        current_fields = match.fields
    return True


def _has_schema_lag_error(errors: Sequence[dict[str, Any]]) -> bool:
    """Returns True when any insert_rows_json row error reports 'no such field'."""
    return bool(_extract_missing_field_paths(errors))


def _all_missing_fields_in_schema(
    errors: Sequence[dict[str, Any]], schema: Sequence[bigquery.SchemaField]
) -> bool:
    """Returns True only if every 'no such field' path exists in `schema`."""
    paths = _extract_missing_field_paths(errors)
    return bool(paths) and all(
        path is not None and _schema_contains_field_path(schema, path)
        for path in paths
    )


def _is_transient_insert_error(errors: Sequence[dict[str, Any]]) -> bool:
    """Returns True when insert_rows_json row errors are transient or schema-lag."""
    if not errors:
        return False
    saw_retryable = False
    for row_err in errors:
        item_errors = row_err.get("errors") or []
        if not item_errors:
            return False
        for err in item_errors:
            reason = str(err.get("reason") or "")
            message = str(err.get("message") or "").lower()
            if reason == "stopped":
                # BigQuery aborts sibling rows with reason="stopped" whenever
                # skip_invalid_rows=False and another row in the batch fails.
                continue
            if reason in _TRANSIENT_ROW_ERROR_REASONS:
                saw_retryable = True
                continue
            # tabledata.insertAll caches schemas briefly after create_table or
            # update_table and can report "no such field" for a few seconds.
            if "no such field" in message:
                saw_retryable = True
                continue
            return False
    return saw_retryable


class BigQueryReporter(Reporter):
    def __init__(self, reporting_config, job_id, run_time):
        super().__init__(reporting_config, job_id, run_time)
        reporting_config = reporting_config or {}
        self.project_id = get_gcp_project(
            reporting_config.get("gcp_project_id"))
        self.location = reporting_config.get("dataset_location") or "US"
        self.client = bigquery.Client(project=self.project_id)
        self.dataset_id = reporting_config.get("dataset_id") or "evalbench"
        self.dataset_path = "{}.{}".format(self.project_id, self.dataset_id)
        self.configs_table = "{}.configs".format(self.dataset_path)
        self.results_table = "{}.results".format(self.dataset_path)
        self.scores_table = "{}.scores".format(self.dataset_path)
        self.summary_table = "{}.summary".format(self.dataset_path)
        self.run_stats_table = "{}.run_stats".format(self.dataset_path)

        # Make chunk size configurable, defaulting to 500
        self.chunk_size = int(reporting_config.get(
            "chunk_size") or _DEFAULT_CHUNK_SIZE)
        self._dataset_ensured = False
        self._tables: dict[str, bigquery.Table] = {}

    def _ensure_dataset(self) -> None:
        if self._dataset_ensured:
            return
        dataset = bigquery.Dataset(self.dataset_path)
        dataset.location = self.location
        self.client.create_dataset(dataset, exists_ok=True, timeout=30)
        self._dataset_ensured = True

    def _ensure_table_and_schema(
        self,
        table_id: str,
        df: pd.DataFrame,
        store_type: STORETYPE | None = None,
    ) -> bigquery.Table:
        """Ensures `table_id` exists and includes any new columns in `df`."""
        table_obj = self._tables.get(table_id)
        if table_obj is None:
            try:
                table_obj = self.client.get_table(table_id)
            except NotFound:
                schema = _infer_schema(df, store_type)
                table_obj = self.client.create_table(
                    bigquery.Table(table_id, schema=schema), exists_ok=True
                )
                if not table_obj.schema:
                    table_obj = self.client.get_table(table_id)

        existing_lower = {field.name.lower() for field in table_obj.schema}
        missing_cols = [
            col for col in df.columns if str(col).lower() not in existing_lower
        ]
        if missing_cols:
            for attempt in range(_MAX_SCHEMA_UPDATE_RETRIES):
                # Refresh before patching in case another worker added the field.
                table_obj = self.client.get_table(table_id)
                existing_lower = {
                    field.name.lower() for field in table_obj.schema
                }
                missing_cols = [
                    col for col in df.columns
                    if str(col).lower() not in existing_lower
                ]
                if not missing_cols:
                    break
                added_fields = _infer_schema(df[missing_cols], store_type)
                table_obj.schema = list(table_obj.schema) + added_fields
                try:
                    table_obj = self.client.update_table(table_obj, ["schema"])
                    break
                except (Conflict, PreconditionFailed):
                    if attempt == _MAX_SCHEMA_UPDATE_RETRIES - 1:
                        raise
                    time.sleep(0.5 * (2 ** attempt))

        self._tables[table_id] = table_obj
        return table_obj

    def _resolve_table_id(self, store_type: STORETYPE) -> str:
        if store_type == STORETYPE.CONFIGS:
            return self.configs_table
        if store_type == STORETYPE.EVALS:
            return self.results_table
        if store_type == STORETYPE.SCORES:
            return self.scores_table
        if store_type == STORETYPE.SUMMARY:
            return self.summary_table
        raise ValueError(f"Unsupported store type: {store_type}")

    def _refresh_schema(
        self,
        table_id: str,
        results: pd.DataFrame,
        store_type: STORETYPE | None,
        current_schema: list[bigquery.SchemaField],
        chunk: pd.DataFrame,
        pending_positions: list[int],
        pending_rows: list[dict[str, Any]],
        pending_row_ids: list[str],
        max_bytes: int,
        skipped_rows: list[str],
    ) -> tuple[
        list[bigquery.SchemaField],
        list[int],
        list[dict[str, Any]],
        list[str],
    ]:
        """Refreshes cached table schema and re-coerces pending rows if it changed."""
        self._tables.pop(table_id, None)
        refreshed = self._ensure_table_and_schema(table_id, results, store_type)
        refreshed_schema = list(refreshed.schema)
        if refreshed_schema != current_schema:
            current_schema = refreshed_schema
            recoerced = _dataframe_to_json_rows(
                chunk.iloc[pending_positions], current_schema, store_type
            )
            pending_positions, pending_rows, pending_row_ids = (
                _fit_rows_with_positions(
                    pending_positions,
                    recoerced,
                    current_schema,
                    max_bytes,
                    table_id,
                    row_ids=pending_row_ids,
                    skipped_rows=skipped_rows,
                )
            )
        return current_schema, pending_positions, pending_rows, pending_row_ids

    def store(self, results, type: STORETYPE):
        if results is None or results.empty:
            logging.info(f"No results to store for {type}")
            return
        table = self._resolve_table_id(type)
        self._stream(results, table, label=str(type), store_type=type)

    def store_run_stats(self, run_stats):
        if run_stats is None or run_stats.empty:
            logging.info("No results to store for run stats")
            return
        # The stats have one column for each metric of the job. A metric
        # name is not always a valid BigQuery column name.
        columns = [_column_name(name) for name in run_stats.columns]
        self._stream(
            run_stats.set_axis(columns, axis=1),
            self.run_stats_table,
            label="run stats",
        )

    def _stream(
        self,
        results: pd.DataFrame,
        table: str,
        label: str,
        store_type: STORETYPE | None = None,
    ) -> None:
        """Streams `results` rows into `table` via tabledata.insertAll."""
        if results is None or results.empty:
            logging.info(f"No results to store for {label}")
            return

        self._ensure_dataset()

        # Use BigQuery streaming inserts (tabledata.insertAll) instead of per-eval
        # load jobs so high-concurrency CI suites never exhaust BigQuery's hard
        # 1,500 load_job_per_table.long daily limit.
        max_bytes = _MAX_STREAMING_REQUEST_BYTES
        max_attempts = len(_STREAMING_RETRY_DELAYS) + 1
        skipped_rows: list[str] = []

        table_obj = self._ensure_table_and_schema(table, results, store_type)
        current_schema = list(table_obj.schema)

        for chunk in _split_dataframe(results, self.chunk_size):
            chunk_schema = current_schema
            raw_json_rows = _dataframe_to_json_rows(
                chunk, chunk_schema, store_type
            )
            fitted_positions, fitted_rows, _ = _fit_rows_with_positions(
                range(len(raw_json_rows)),
                raw_json_rows,
                chunk_schema,
                max_bytes,
                table,
                skipped_rows=skipped_rows,
            )
            chunk_offset = 0

            for batch in _iter_streaming_batches(
                fitted_rows, self.chunk_size, max_bytes=max_bytes
            ):
                batch_len = len(batch)
                pending_positions = list(
                    fitted_positions[chunk_offset:chunk_offset + batch_len]
                )
                chunk_offset += batch_len
                if current_schema != chunk_schema:
                    recoerced = _dataframe_to_json_rows(
                        chunk.iloc[pending_positions],
                        current_schema,
                        store_type,
                    )
                    pending_positions, pending_rows, _ = (
                        _fit_rows_with_positions(
                            pending_positions,
                            recoerced,
                            current_schema,
                            max_bytes,
                            table,
                            skipped_rows=skipped_rows,
                        )
                    )
                    if not pending_rows:
                        continue
                else:
                    pending_rows = batch
                pending_row_ids = [str(uuid.uuid4()) for _ in pending_rows]

                for attempt in range(max_attempts):
                    try:
                        errors = self.client.insert_rows_json(
                            table,
                            pending_rows,
                            row_ids=pending_row_ids,
                            retry=_STREAMING_TRANSPORT_RETRY,
                            timeout=_STREAMING_REQUEST_TIMEOUT_SECONDS,
                        )
                        if not errors:
                            break
                        if (
                            attempt < max_attempts - 1
                            and _is_transient_insert_error(errors)
                        ):
                            failed_indices = sorted({
                                err["index"]
                                for err in errors
                                if isinstance(err.get("index"), int)
                                and 0 <= err["index"] < len(pending_rows)
                            })
                            if failed_indices:
                                pending_positions = [
                                    pending_positions[i]
                                    for i in failed_indices
                                ]
                                pending_rows = [
                                    pending_rows[i] for i in failed_indices
                                ]
                                pending_row_ids = [
                                    pending_row_ids[i] for i in failed_indices
                                ]
                            if _has_schema_lag_error(errors):
                                (
                                    current_schema,
                                    pending_positions,
                                    pending_rows,
                                    pending_row_ids,
                                ) = self._refresh_schema(
                                    table,
                                    results,
                                    store_type,
                                    current_schema,
                                    chunk,
                                    pending_positions,
                                    pending_rows,
                                    pending_row_ids,
                                    max_bytes,
                                    skipped_rows,
                                )
                                if not pending_rows:
                                    break
                                # Only treat "no such field" as retryable schema
                                # lag when every reported field path actually
                                # exists in the refreshed server schema.
                                if not _all_missing_fields_in_schema(
                                    errors, current_schema
                                ):
                                    raise RuntimeError(
                                        f"BigQuery streaming insert into "
                                        f"{table} failed with missing field(s) "
                                        f"absent from table schema: "
                                        f"{errors[:3]}"
                                    )
                            delay = _STREAMING_RETRY_DELAYS[attempt]
                            logging.warning(
                                "BQ streaming write had transient/schema-lag "
                                f"errors: {errors[:2]}. Retrying in {delay}s... "
                                f"(Attempt {attempt + 1}/{max_attempts})"
                            )
                            time.sleep(delay)
                            continue
                        raise RuntimeError(
                            f"BigQuery streaming insert into {table} failed: "
                            f"{errors[:3]}"
                        )
                    except NotFound as e:
                        # DEFAULT_RETRY does not retry 404; handle propagation
                        # lag after create_table or concurrent table recreation.
                        if attempt == max_attempts - 1:
                            logging.error(
                                f"BQ write failed after {max_attempts} "
                                f"attempts: {e}"
                            )
                            raise
                        (
                            current_schema,
                            pending_positions,
                            pending_rows,
                            pending_row_ids,
                        ) = self._refresh_schema(
                            table,
                            results,
                            store_type,
                            current_schema,
                            chunk,
                            pending_positions,
                            pending_rows,
                            pending_row_ids,
                            max_bytes,
                            skipped_rows,
                        )
                        if not pending_rows:
                            break
                        delay = _STREAMING_RETRY_DELAYS[attempt]
                        logging.warning(
                            f"BQ table not yet visible for streaming: {e}. "
                            f"Retrying in {delay}s... "
                            f"(Attempt {attempt + 1}/{max_attempts})"
                        )
                        time.sleep(delay)

        if skipped_rows:
            raise RuntimeError(
                f"BigQuery streaming insert into {table} skipped "
                f"{len(skipped_rows)} oversized row(s) exceeding {max_bytes} "
                f"bytes after truncating STRING columns (all other rows were "
                f"written): {skipped_rows[:3]}"
            )

    def print_dashboard_links(self):
        report_date = self.run_time.strftime("%Y-%m-%d")
        report_name = f"{report_date} Evalbench Report (eval_id={self.job_id})"
        report_params = "{" + f'"eval_results.eval_id": "{self.job_id}"' + "}"
        report_query = _REPORT_QUERY.replace(
            "__PROJECT_ID__", self.project_id
        ).replace("__DATASET__", self.dataset_id)
        report_link = (
            "https://lookerstudio.google.com/reporting/create?"
            + "c.reportId=e7d7fc00-4268-45d6-b17b-160ca271a4d0"
            + "&ds.eval_results.connector=bigQuery"
            + "&ds.eval_results.type=CUSTOM_QUERY"
            + "&ds.eval_results.projectId="
            + urllib.parse.quote(self.project_id)
            + "&ds.eval_results.sql="
            + urllib.parse.quote(report_query)
            + "&ds.eval_results.billingProjectId="
            + urllib.parse.quote(self.project_id)
            + f"&r.reportName={urllib.parse.quote(report_name)}"
            + f"&params={urllib.parse.quote(report_params)}"
        )
        if _IN_COLAB:
            html_link = (
                "The evaluation report is now available on this "
                f"<a href=\"{report_link}\">Dashboard!</a>"
            )
            display(HTML(html_link))  # type: ignore
        else:
            print(
                "Results available at:\n"
                f"\033[1;34m{report_link}\033[0m\n---\n"
            )
