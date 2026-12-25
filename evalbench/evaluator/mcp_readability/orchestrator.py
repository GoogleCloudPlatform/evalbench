"""Orchestrator for the MCP style-guide readability check.

Flow per endpoint:
  1. The tools generator fetches the endpoint's tools and renders the man-page
     markup.
  2. Applicable exceptions (waivers) are gathered.
  3. Every scorer declared under ``scorers:`` in the run config is invoked with
     the shared per-endpoint context; each contributes result-row columns and a
     binary summary score (see ``scorers.mcp_readability.scoring``).
  4. A result row is assembled from the base identity columns plus every
     scorer's contribution.

The orchestrator is scorer-agnostic: it instantiates whatever scorers the run
config declares (via ``scorers.mcp_readability.registry``) and merges their
contributions. Adding a new scorer (e.g. conformance testing) needs only a
registry entry and a run-config block -- no changes here.

Failure handling depends on what failed:

  - The run config is wrong. A malformed endpoint entry aborts the run before
    any endpoint is fetched. An endpoint that the tools generator rejects as not
    permitted or as an invalid config aborts the run when it is reached. Nothing
    is persisted.
  - An endpoint cannot be fetched or scored. The other endpoints still run and
    their rows are persisted. The failed endpoint gets no result row. It gets
    one score row per configured scorer with ``comparison_error`` set, and the
    run sets ``incomplete_reason``, so the job counts as failed after its
    results are stored.
  - Every endpoint fails. The first failure propagates and nothing is persisted.

Like the standard EvalBench orchestrators, :meth:`process` dumps the result rows
to a temp JSON and returns it as ``results_tf``; ``evalbench.py`` then hands that
to the shared reporters (CSV / BigQuery). The orchestrator performs no direct
CSV or BigQuery writes itself.
"""

import collections
import concurrent.futures
import contextvars
import datetime
import json
import logging
import re
import tempfile
import threading
from typing import NamedTuple

from evaluator.orchestrator import Orchestrator
from generators.models import get_generator
from generators.models.mcp_tools import (
    McpToolsInvalidConfigError,
    McpToolsNotPermittedError,
)
from scorers.mcp_readability.fingerprint import tool_fingerprints
from scorers.mcp_readability.registry import SCORER_REGISTRY
from scorers.mcp_readability.scoring import EndpointContext
from util.config import REDACTED, load_yaml_config, redact_secrets
from util.safepath import CONFINEMENT_ERRORS

from evaluator.mcp_readability import exceptions as exceptions_mod


# Allowed endpoint_type values (deployment channel / dashboard categorization).
# Validated at the start of evaluate(); an unknown value fails the run fast.
ALLOWED_ENDPOINT_TYPES = ("PROD", "AUTOPUSH", "STAGING", "DEV")


# Which kind of run produced a row. Declared by the pipeline that runs the eval
# -- see _run_tag. A run that does not say otherwise is ad-hoc.
DAILY_RUN_TAG = "daily"
DEFAULT_RUN_TAG = "adhoc"
RUN_TAGS = (DAILY_RUN_TAG, DEFAULT_RUN_TAG)


# Base identity columns present on every result row (``job_id`` is the shared
# framework column). Each configured scorer appends its own COLUMNS; the full,
# canonical schema for a run is ``self.columns``. Columns are prefixed
# ``mcp_readability_`` so rows coexist with other eval types in the shared
# ``<project>.evalbench.results`` table (``mcp_readability_score`` non-null is the
# readability-row discriminator). No per-endpoint status column: an endpoint that
# fails to fetch or score gets no result row, so every persisted row is
# successful.
BASE_COLUMNS = [
    "mcp_readability_product_name",
    "mcp_readability_source_url",
    "mcp_readability_endpoint_type",
    "mcp_readability_check_timestamp",
    # Unambiguous run ordering. The column above is naive local time, so rows
    # written from google3 and from OSS interleave wrongly when sorted by it.
    "mcp_readability_check_timestamp_utc",
    "mcp_readability_run_tag",
    # The exact tool surface this row was judged against, as a sha256 per tool.
    "mcp_readability_tool_fingerprints_json",
    "job_id",
]


def _validate_endpoint_type(value) -> str:
    """Normalize + validate an endpoint_type; raise on unknown (fail-fast)."""
    if value is None:
        raise ValueError("mcp_readability: endpoint_type is required")
    name = str(value).strip().upper()
    if name not in ALLOWED_ENDPOINT_TYPES:
        raise ValueError(
            f"mcp_readability: unknown endpoint_type {value!r}; "
            f"allowed: {', '.join(ALLOWED_ENDPOINT_TYPES)}"
        )
    return name


def _validate_endpoint(endpoint) -> str:
    """Validate one endpoints_config entry; return its normalized endpoint_type."""
    if not isinstance(endpoint, dict):
        raise McpToolsInvalidConfigError(
            "mcp_readability: each endpoint entry must be a mapping"
        )
    return _validate_endpoint_type(endpoint.get("endpoint_type"))


# The longest error text kept on a score row.
MAX_ERROR_TEXT_CHARS = 500

# The longest endpoint label and error line kept in incomplete_reason, which
# goes to the run log and to the gRPC status details.
_MAX_REASON_LABEL_CHARS = 100
_MAX_REASON_ERROR_CHARS = 300

# The query string of a URL. It can carry an API key. The pattern starts at
# "://" and not at the scheme: a pattern that starts with \w+ takes quadratic
# time on a long run of word characters, such as a base64 blob in an error.
_URL_QUERY_RE = re.compile(r"(://[^\s?#'\"]*)\?[^\s'\"]*")


# Errors that indicate a bad or disallowed run config rather than an endpoint
# health issue. Raised from _check_endpoint and re-raised in evaluate() to abort
# the run without storing partial results.
_ABORT_ERRORS = (*CONFINEMENT_ERRORS, McpToolsNotPermittedError, McpToolsInvalidConfigError)


def _redact_text(text: str) -> str:
    """Return text without the password or the query string of any URL in it."""
    text = _URL_QUERY_RE.sub(lambda m: m.group(1) + "?" + REDACTED, text)
    return redact_secrets(text)


def _redact_source_ref(source_ref) -> str:
    """Return an endpoint's source without its password or its query string.

    The source is a URL or a file path. A URL in an endpoints config needs no
    scheme, and _redact_text finds a query string only after a scheme.
    """
    base, query, _ = str(source_ref or "").partition("?")
    if "://" in base:
        base = redact_secrets(base)
    else:
        base = redact_secrets("://" + base)[3:]
    return base + query + REDACTED if query else base


def _error_text(error: BaseException) -> str:
    """Return ``<type>: <message>`` for an error, safe to persist.

    The text is redacted before it is cut, so a cut cannot split a URL in a way
    that hides its secret from the redaction.
    """
    text = _redact_text(f"{type(error).__name__}: {error}")
    if len(text) > MAX_ERROR_TEXT_CHARS:
        text = text[: MAX_ERROR_TEXT_CHARS - 3] + "..."
    return text


def _sort_key(product_name, source_ref) -> tuple[str, str]:
    """The order endpoints are reported in: product name, then source."""
    return (str(product_name or ""), str(source_ref or ""))


def _score_row(product_name, source_ref, comparator, score, logs, error) -> dict:
    """One (endpoint, scorer) row for the shared analyzer."""
    return {
        "id": product_name or _redact_source_ref(source_ref),
        "comparator": comparator,
        "score": score,
        "comparison_logs": logs,
        "comparison_error": error,
    }


class _EndpointFailure(NamedTuple):
    """An endpoint that could not be fetched or scored."""

    product_name: str
    source_ref: str
    error: Exception


def _incomplete_reason(failures: list[_EndpointFailure], total: int) -> str:
    """Say how many endpoints have no result row, and why.

    ``failures`` is not empty and is in report order, so the text is the same
    for the same failures on every run.
    """
    counts = collections.Counter(type(f.error).__name__ for f in failures)
    breakdown = ", ".join(
        f"{name}: {count}" for name, count in sorted(counts.items())
    )
    first = failures[0]
    label = (
        str(first.product_name or "")
        or _redact_source_ref(first.source_ref)
        or "unnamed endpoint"
    )
    first_msg_line = next(
        (
            line.strip()
            for line in _redact_text(str(first.error)).splitlines()
            if line.strip()
        ),
        "",
    )
    error_type = type(first.error).__name__
    first_line = (
        f"{error_type}: {first_msg_line}" if first_msg_line else error_type
    )
    return (
        f"{len(failures)} of {total} endpoint(s) failed and have no result row "
        f"({breakdown}). First: {label[:_MAX_REASON_LABEL_CHARS]}: "
        f"{first_line[:_MAX_REASON_ERROR_CHARS]}"
    )


def _run_tag(config) -> str:
    """Normalize + validate the run config's ``run_tag``; default to ad-hoc."""
    value = str(config.get("run_tag") or "").strip().lower()
    if not value:
        return DEFAULT_RUN_TAG
    if value not in RUN_TAGS:
        raise ValueError(
            f"mcp_readability: unknown run_tag {value!r}; "
            f"allowed: {', '.join(RUN_TAGS)}"
        )
    return value


class McpReadabilityOrchestrator(Orchestrator):
    """Checks a list of MCP endpoints against an MCP tool style guide."""

    # A run with a failed endpoint stores the other endpoints' results and then
    # counts as failed, on the Eval RPC as on the command line.
    fails_rpc_when_incomplete = True

    def __init__(self, config, db_configs, setup_config, report_progress=False):
        super().__init__(config, db_configs, setup_config, report_progress)

        runner_config = config.get("runners", {}) or {}
        self.endpoint_runners = runner_config.get("endpoint_runners", 4)

        # Load endpoints (a flat list; no shared defaults block).
        endpoints_config = config.get("endpoints_config")
        if not endpoints_config:
            raise ValueError("mcp_readability requires 'endpoints_config'")
        parsed = load_yaml_config(endpoints_config) or {}
        if not isinstance(parsed, dict):
            raise McpToolsInvalidConfigError(
                "mcp_readability: endpoints_config must be a mapping"
            )
        raw_endpoints = parsed.get("endpoints")
        if raw_endpoints is None:
            self.endpoints = []
        elif not isinstance(raw_endpoints, list):
            raise McpToolsInvalidConfigError(
                "mcp_readability: 'endpoints' must be a list"
            )
        else:
            self.endpoints = raw_endpoints
        if not self.endpoints:
            logging.warning(
                "mcp_readability: no endpoints found in %s", endpoints_config
            )

        # Exceptions (waivers).
        self.all_exceptions = exceptions_mod.load_exceptions(
            config.get("exceptions_config")
        )

        self.run_tag = _run_tag(config)

        # Optional endpoint_type filter (validated against the allowed set).
        type_filter = config.get("endpoint_types") or []
        self.endpoint_type_filter = {
            _validate_endpoint_type(t) for t in type_filter
        }

        # Shared model registry for get_generator (lock + cache): get_generator
        # memoizes instantiated model clients here (guarded by the lock) so
        # repeated calls -- e.g. across scorers and endpoint threads -- reuse the
        # same client instead of re-instantiating one per call.
        self.global_models = {
            "lock": threading.Lock(),
            "registered_models": {},
        }

        # Tools generator (the "system under test" fetcher).
        tools_generator_config = config.get("tools_generator_config")
        if not tools_generator_config:
            raise ValueError("mcp_readability requires 'tools_generator_config'")
        self.tools_generator = get_generator(
            self.global_models, tools_generator_config
        )

        # Plug-and-play scorers: instantiate exactly what the run config declares.
        # Each scorer owns and validates its own config block (token_budget for
        # metrics; model_config + style_guide for the LLM judge).
        scorers_config = config.get("scorers") or {}
        if not scorers_config:
            raise ValueError("mcp_readability requires a 'scorers' block")
        self.scorers = []
        for name, scorer_config in scorers_config.items():
            scorer_cls = SCORER_REGISTRY.get(name)
            if scorer_cls is None:
                raise ValueError(
                    f"mcp_readability: unknown scorer {name!r}; "
                    f"known: {', '.join(sorted(SCORER_REGISTRY))}"
                )
            self.scorers.append(
                scorer_cls(scorer_config or {}, self.global_models)
            )

        # Full canonical result schema for this run: base identity columns plus
        # every configured scorer's columns.
        self.columns = list(BASE_COLUMNS)
        for scorer in self.scorers:
            self.columns.extend(scorer.COLUMNS)

        self.rows = []
        self.score_rows = []
        # Set by evaluate() when some endpoints failed and the others did not.
        self.incomplete_reason = None

    # ------------------------------------------------------------------
    # Public lifecycle
    # ------------------------------------------------------------------
    def evaluate(self, dataset=None):
        """Run the readability check for every (filtered) endpoint."""
        self.rows = []
        self.score_rows = []
        self.incomplete_reason = None

        # Every entry is validated here, before any endpoint is fetched.
        endpoints = self._filtered_endpoints()
        if not endpoints:
            logging.warning(
                "mcp_readability: no endpoints to check after filtering."
            )
            return

        # Pre-sort into report order once so outputs and the re-raised error do
        # not depend on which endpoint finished first.
        endpoints = sorted(
            endpoints, key=lambda ep: _sort_key(*self._endpoint_names(ep))
        )

        workers = max(1, int(self.endpoint_runners))
        outcomes: list = [None] * len(endpoints)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
            futures = {
                pool.submit(
                    contextvars.copy_context().run, self._check_endpoint, ep
                ): (i, ep)
                for i, ep in enumerate(endpoints)
            }
            for future in concurrent.futures.as_completed(futures):
                idx, ep = futures[future]
                product_name, source_ref = self._endpoint_names(ep)
                try:
                    outcomes[idx] = future.result()
                except _ABORT_ERRORS:
                    # The run config asked for something that is not allowed
                    # or not valid. That is not an endpoint's health: abort.
                    for pending in futures:
                        pending.cancel()
                    raise
                except Exception as e:
                    outcomes[idx] = _EndpointFailure(
                        product_name, source_ref, e
                    )

        failures = [o for o in outcomes if isinstance(o, _EndpointFailure)]
        if len(failures) == len(endpoints):
            # Nothing to store, and likely one cause for all of them.
            raise failures[0].error

        for outcome in outcomes:
            if isinstance(outcome, _EndpointFailure):
                self.score_rows.extend(self._error_score_rows(outcome))
            else:
                row, score_rows = outcome
                self.rows.append(row)
                self.score_rows.extend(score_rows)

        if failures:
            self.incomplete_reason = _incomplete_reason(
                failures, len(endpoints)
            )
            logging.error("mcp_readability: %s", self.incomplete_reason)
        if self.report_progress:
            logging.info(
                "mcp_readability: checked %d endpoints.", len(self.rows)
            )

    def _error_score_rows(self, failure: _EndpointFailure) -> list[dict]:
        """Build one error score row per configured scorer for a failed endpoint."""
        error = _error_text(failure.error)
        return [
            _score_row(
                failure.product_name,
                failure.source_ref,
                scorer.name,
                0,
                "",
                error,
            )
            for scorer in self.scorers
        ]

    def process(self):
        """Dump result + score rows to temp JSONs and return them.

        Matches the standard orchestrator contract so ``evalbench.py`` + the
        shared reporters handle the CSV / BigQuery writes with no special casing:

        - ``results_tf`` holds the full readability row of each endpoint that
          was fetched and scored (drives the evals output). A failed endpoint
          has no row here.
        - ``scores_tf`` holds one score row per (endpoint, scorer) so the shared
          analyzer aggregates a pass rate for each scorer key declared under
          ``scorers:`` (drives the scores / summary output). A failed endpoint
          has its rows here, with ``comparison_error`` set and a score of 0.
        """
        results_tf = self._dump_temp_json(self.rows)
        scores_tf = self._dump_temp_json(self.score_rows)
        return (self.job_id, self.run_time, results_tf, scores_tf, None)

    # ------------------------------------------------------------------
    # Per-endpoint work
    # ------------------------------------------------------------------
    def _check_endpoint(self, endpoint: dict):
        """Fetch + score one endpoint. Returns ``(row, score_rows)``.

        Any failure is logged here and propagates. :meth:`evaluate` decides
        whether it aborts the run or is recorded for this endpoint only.
        """
        endpoint_type = _validate_endpoint(endpoint)
        product_name, endpoint_url = self._endpoint_names(endpoint)

        row = self._base_row(product_name, endpoint_url, endpoint_type)
        row["mcp_readability_run_tag"] = self.run_tag
        row["job_id"] = self.job_id

        try:
            # 1. Fetch tools + render man-page markup.
            tools, man_page = self.tools_generator.fetch_tools(endpoint)

            # 2. Fingerprint the tool surface this run was judged against.
            row["mcp_readability_tool_fingerprints_json"] = json.dumps(
                tool_fingerprints(tools), sort_keys=True
            )

            # 3. Exceptions (waivers) for this endpoint.
            applicable = exceptions_mod.applicable_exceptions(
                endpoint, self.all_exceptions
            )

            # 4. Run every configured scorer against the shared context.
            context = EndpointContext(
                product_name=product_name,
                endpoint=endpoint,
                tools=tools,
                man_page=man_page,
                exceptions=applicable,
            )
            score_rows = []
            for scorer in self.scorers:
                contribution = scorer.run(context)
                row.update(contribution.row_fields)
                score_rows.append(
                    _score_row(
                        product_name,
                        endpoint_url,
                        scorer.name,
                        contribution.score,
                        contribution.logs,
                        None,
                    )
                )
        except _ABORT_ERRORS as e:
            logging.warning(
                "mcp_readability: rejected endpoint %s (%s): %s",
                product_name,
                _redact_source_ref(endpoint_url),
                _redact_text(str(e)),
            )
            raise
        except Exception:
            logging.exception(
                "mcp_readability: check failed for %s (%s); "
                "the other endpoints still run.",
                product_name,
                _redact_source_ref(endpoint_url),
            )
            raise

        return row, score_rows

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------
    @classmethod
    def _endpoint_names(cls, endpoint: dict) -> tuple[str, str]:
        """The product name and source an endpoint is reported under."""
        return endpoint.get("product_name", ""), cls._endpoint_ref(endpoint)

    @staticmethod
    def _endpoint_ref(endpoint: dict) -> str:
        """A stable human-readable reference for an endpoint's tool source.

        Reported as ``mcp_readability_source_url``, and used as the sort key and
        the score-row id. Falls back to the file ``path`` for offline sources
        (which have no ``url``) so distinct endpoints don't collapse to "".
        """
        src = endpoint.get("tools_source")
        if not isinstance(src, dict):
            return ""
        url = src.get("url")
        if isinstance(url, str) and url:
            return url
        path = src.get("path")
        if isinstance(path, str) and path:
            return path
        return ""

    @staticmethod
    def _dump_temp_json(rows) -> str:
        with tempfile.NamedTemporaryFile(
            mode="w", delete=False, suffix=".json"
        ) as f:
            json.dump(rows, f, sort_keys=True, indent=4, default=str)
            return f.name

    def _filtered_endpoints(self) -> list[dict]:
        """Validate every entry, then keep those the endpoint_types filter allows.

        An entry the filter excludes is validated too, so a malformed entry
        fails the run whether or not a filter is set.
        """
        typed = [(ep, _validate_endpoint(ep)) for ep in self.endpoints]
        if not self.endpoint_type_filter:
            return [ep for ep, _ in typed]
        return [
            ep
            for ep, endpoint_type in typed
            if endpoint_type in self.endpoint_type_filter
        ]

    @staticmethod
    def _base_row(product_name, endpoint_url, endpoint_type) -> dict:
        return {
            "mcp_readability_product_name": product_name,
            "mcp_readability_source_url": endpoint_url,
            "mcp_readability_endpoint_type": endpoint_type,
            "mcp_readability_check_timestamp": (
                datetime.datetime.now().isoformat()
            ),
            "mcp_readability_check_timestamp_utc": (
                datetime.datetime.now(datetime.timezone.utc).isoformat()
            ),
            # Run-level, like job_id: filled in by the caller.
            "mcp_readability_run_tag": "",
            # Filled in once the tools have been fetched.
            "mcp_readability_tool_fingerprints_json": "",
            "job_id": "",
        }
