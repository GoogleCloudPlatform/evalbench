"""Backend interface for running one eval case in one container."""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Optional
import re
import threading
import time

from container.config import ContainerizationConfig, WorkerPool
from container.spec import EvalCaseSpec

_GCS_URI_RE = re.compile(r"^gs://([A-Za-z0-9._-]+)/([^\s\x00-\x1f\x7f]+)$")


def is_valid_gcs_uri(uri: Any) -> bool:
    """Returns True if `uri` is a well-formed `gs://<bucket>/<object>` URI."""
    if not isinstance(uri, str):
        return False
    match = _GCS_URI_RE.fullmatch(uri)
    if not match:
        return False
    bucket, obj = match.groups()
    if bucket in (".", ".."):
        return False
    return all(part and part not in (".", "..") for part in obj.split("/"))


# The case runner brackets its JSON payload with these so the orchestrator can
# recover the result from container logs regardless of what else the harness,
# uv, or the agent printed. Each payload slice is prefixed with `RESULT_CHUNK`
# and kept well under CRI's 16 KiB partial-line split limit so `stderr` lines
# merged into pod logs by containerd can never corrupt the JSON.
RESULT_BEGIN = "===EVALBENCH_CASE_RESULT_BEGIN==="
RESULT_CHUNK = "===EVALBENCH_CASE_RESULT_CHUNK==="
RESULT_END = "===EVALBENCH_CASE_RESULT_END==="
RESULT_CHUNK_BYTES = 4096

_RESULT_BEGIN_LINE_RE = re.compile(
    rf"^{re.escape(RESULT_BEGIN)}\r?$", re.MULTILINE
)
_RESULT_END_LINE_RE = re.compile(
    rf"^{re.escape(RESULT_END)}\r?$", re.MULTILINE
)


@dataclass
class CaseResult:
    """What one containerized eval case produced."""

    case_id: str
    # Rows the in-container AgentEvaluator appended, in the same shape the
    # in-process path produces, so reporting is unchanged.
    agent_results: list = field(default_factory=list)
    scoring_results: list = field(default_factory=list)
    # Set when the case never produced a result (scheduling failure, deadline,
    # crash). `agent_results` is then empty.
    error: Optional[str] = None
    pool: Optional[str] = None
    container_ref: Optional[str] = None
    logs: str = ""
    # The agent CLI version the case ran, as resolved inside the container.
    agent_version: Optional[str] = None
    timed_out: bool = False
    # Set when the harness or the cluster failed the case, so callers do not
    # score it against the agent: "capacity" (no node could take the pod),
    # "startup" (the container could not start), "timeout", "cancelled" or
    # "infrastructure". None when the case itself reported the error.
    failure_category: Optional[str] = None
    # Where the case pod uploaded its sandbox home, when
    # `reporting.gcs_artifacts` is configured. Populated from succeeded pods;
    # failed Kubernetes Jobs ignore `RESULT_BEGIN` payloads, though the pod
    # still uploads its sandbox archive to GCS on caught crashes for debugging.
    artifact_uri: Optional[str] = None

    @property
    def ok(self) -> bool:
        return self.error is None

    @classmethod
    def from_payload(cls, case_id: str, payload: dict) -> "CaseResult":
        return cls(
            case_id=case_id,
            agent_results=payload.get("agent_results") or [],
            scoring_results=payload.get("scoring_results") or [],
            error=payload.get("error"),
            agent_version=payload.get("agent_version"),
            artifact_uri=payload.get("artifact_uri"),
        )


@dataclass
class CaseHandle:
    """Opaque reference to a submitted case, returned by `submit`."""

    case_id: str
    pool: str
    name: str
    backend_state: Any = None
    submitted_at: float = field(default_factory=time.monotonic)
    # Set when `wait` gave up on a case that may still be running (timeout,
    # fail-fast, cancellation). `cleanup` must then stop it regardless of
    # `keep_failed_jobs`, which only makes sense for a finished case.
    abandoned: bool = False
    # The settings of the run that submitted this case. A shared backend
    # serves runs whose settings differ, so `wait` and `cleanup` must read
    # timing and retention from here rather than from the backend.
    config: Optional[ContainerizationConfig] = field(default=None, repr=False)


class ContainerBackend(ABC):
    """Runs eval cases as containers on some compute substrate."""

    def __init__(self, config: ContainerizationConfig) -> None:
        # Settings the backend was created with. Only what the sharing key
        # covers (`backend`, `namespace`) is guaranteed to match every run it
        # serves; everything else must come from the run's own config.
        self.config = config

    def prepare(self, config: ContainerizationConfig) -> None:
        """Checks a run's settings before any of its cases are submitted.

        Raises on setup errors that would fail every case, so a run can fail
        up front with one clear error. Safe to call repeatedly.
        """

    @abstractmethod
    def submit(
        self,
        spec: EvalCaseSpec,
        pool: WorkerPool,
        deadline_seconds: int,
        config: Optional[ContainerizationConfig] = None,
    ) -> CaseHandle:
        """Starts the case. Returns as soon as it is accepted, not finished.

        `config` is the submitting run's settings (image, identity,
        resources, ...). A shared backend serves runs whose settings differ,
        so every case must be built from its own run's config. Defaults to
        the backend's own config.
        """

    @abstractmethod
    def wait(
        self,
        handle: CaseHandle,
        timeout_seconds: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> CaseResult:
        """Blocks until the case finishes, times out, or is cancelled."""

    @abstractmethod
    def cleanup(self, handle: CaseHandle, succeeded: bool) -> None:
        """Releases backend resources for a finished case."""

    def close(self) -> None:
        """Releases backend-wide resources. Safe to call more than once."""

    def __enter__(self) -> "ContainerBackend":
        return self

    def __exit__(self, exc_type, exc_value, exc_tb) -> None:
        self.close()


def get_backend(config: ContainerizationConfig) -> ContainerBackend:
    """Instantiates the backend named by `config.backend`."""
    if config.backend in ("gke", "k8s", "kubernetes"):
        # Imported lazily: the kubernetes client is only needed when the GKE
        # backend is actually selected.
        from container.k8s_backend import KubernetesJobBackend

        return KubernetesJobBackend(config)
    raise ValueError(
        f"Unknown containerization backend {config.backend!r}. Supported: gke."
    )


# Backends shared across concurrent eval sessions, keyed by
# "<backend>/<namespace>", with a refcount so the last session out closes it.
_SHARED_BACKENDS: dict[str, tuple[ContainerBackend, int]] = {}
_SHARED_BACKENDS_LOCK = threading.Lock()


def acquire_shared_backend(config: ContainerizationConfig) -> ContainerBackend:
    """Returns a process-wide backend for `config`, creating it if needed.

    Every concurrent `Eval` RPC builds its own evaluator, and a Kubernetes
    backend is not a cheap object: it loads cluster credentials and owns an
    HTTP connection pool to the API server. Hundreds of sessions each holding
    their own would multiply both. One per (backend, namespace) is safe to
    share because nothing run-specific lives on it: each run passes its own
    config to `submit`, and the `CaseHandle` carries it from there.

    The key deliberately does not cover the other settings. A second backend
    in the same namespace would run its own startup orphan sweep and delete
    the first one's in-flight Jobs.

    Every call must be paired with `release_shared_backend`.
    """
    key = f"{config.backend}/{config.namespace}"
    with _SHARED_BACKENDS_LOCK:
        existing = _SHARED_BACKENDS.get(key)
        if existing is not None:
            backend, refs = existing
            _SHARED_BACKENDS[key] = (backend, refs + 1)
            return backend
        backend = get_backend(config)
        _SHARED_BACKENDS[key] = (backend, 1)
        return backend


def release_shared_backend(backend: ContainerBackend) -> None:
    """Drops one reference taken by `acquire_shared_backend`.

    Closes the backend only once nothing else is using it, so one session
    finishing does not pull the API client out from under the sessions still
    polling their Jobs.
    """
    with _SHARED_BACKENDS_LOCK:
        for key, (candidate, refs) in list(_SHARED_BACKENDS.items()):
            if candidate is not backend:
                continue
            if refs > 1:
                _SHARED_BACKENDS[key] = (candidate, refs - 1)
                return
            del _SHARED_BACKENDS[key]
            break
        else:
            # Not shared (a test double, or an explicitly injected backend).
            return
    backend.close()


def reset_shared_backends() -> None:
    """Drops the shared-backend registry without closing. For tests."""
    with _SHARED_BACKENDS_LOCK:
        _SHARED_BACKENDS.clear()


def extract_result_payload(logs: str) -> Optional[dict]:
    """Pulls the sentinel-delimited JSON result out of container logs.

    Returns None when the markers are absent or the payload does not parse --
    both mean the case died before reporting, and the caller turns that into a
    `CaseResult` with an error.
    """
    import json

    # The case runner writes each marker on its own line and escapes `=` inside
    # the payload (see `case_runner._emit`), so line-anchored markers only match
    # standalone delimiter lines, never text embedded inside another log line.
    begin_matches = list(_RESULT_BEGIN_LINE_RE.finditer(logs))
    if not begin_matches:
        return None
    last_begin = begin_matches[-1]
    end_match = _RESULT_END_LINE_RE.search(logs, last_begin.end())
    if end_match is None:
        return None
    region = logs[last_begin.end():end_match.start()]
    chunks = [
        line[len(RESULT_CHUNK):]
        for line in region.splitlines()
        if line.startswith(RESULT_CHUNK)
    ]
    if chunks:
        try:
            payload = json.loads("".join(chunks))
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    # Backwards compatibility for unchunked payloads: parse the region directly
    # first, then tolerate interleaved stderr lines around a single-line JSON
    # object (which containerd can splice between RESULT_BEGIN and body).
    try:
        payload = json.loads(region.strip())
    except json.JSONDecodeError:
        for line in reversed(region.splitlines()):
            stripped = line.strip()
            if stripped.startswith("{") and stripped.endswith("}"):
                try:
                    candidate = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if (
                    isinstance(candidate, dict)
                    and "case_id" in candidate
                    and ("agent_results" in candidate or "error" in candidate)
                ):
                    return candidate
        return None
    return payload if isinstance(payload, dict) else None


def validate_result_payload(
    payload: dict, expected_case_id: str
) -> Optional[str]:
    """Checks a parsed result payload's shape and case identity.

    Returns an error description when the payload is malformed (e.g. an empty
    ``{}`` or a payload belonging to another case), or None when valid.
    """
    if "agent_results" not in payload and "error" not in payload:
        return "payload is missing both 'agent_results' and 'error'"
    reported_case_id = payload.get("case_id")
    if (
        reported_case_id is not None
        and str(reported_case_id) != str(expected_case_id)
    ):
        return (
            f"payload case_id {reported_case_id!r} does not match expected "
            f"{expected_case_id!r}"
        )
    for field_name in ("agent_results", "scoring_results"):
        val = payload.get(field_name)
        if val is not None and not isinstance(val, list):
            return f"payload {field_name!r} must be a list, got {type(val).__name__}"
    err = payload.get("error")
    if err is not None and not isinstance(err, str):
        return f"payload 'error' must be a string, got {type(err).__name__}"
    artifact_uri = payload.get("artifact_uri")
    if artifact_uri is not None and not is_valid_gcs_uri(artifact_uri):
        return (
            f"payload 'artifact_uri' must be a valid gs:// URI, "
            f"got {artifact_uri!r}"
        )
    for row in payload.get("agent_results") or []:
        if isinstance(row, dict) and row.get("artifact_uri") is not None:
            row_uri = row["artifact_uri"]
            if not is_valid_gcs_uri(row_uri):
                return (
                    f"payload row 'artifact_uri' must be a valid gs:// URI, "
                    f"got {row_uri!r}"
                )
    return None
