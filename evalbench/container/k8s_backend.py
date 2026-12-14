"""Runs each eval case as a Kubernetes Job pinned to a worker (node) pool.

The orchestrator pod stays where it is; every eval case becomes a short-lived
Job whose pod is placed on one of the dedicated worker pools created by
`evalbench_service/k8s/worker_pools.sh`. The case spec travels as a ConfigMap
mounted into the pod, and the result travels back through the pod's logs as a
sentinel-delimited JSON blob -- the cluster's PVC is ReadWriteOnce, so a shared
filesystem is not available across nodes.

Object lifetimes are left to the Kubernetes garbage collector wherever
possible, so nothing leaks when this process dies mid-run:

    eval server Pod  --owns-->  case Job  --owns-->  case ConfigMap
                                          --owns-->  case Pod
"""

from typing import NamedTuple, Optional
import logging
import os
import secrets
import socket
import threading
import time

from container.backend import (
    CaseHandle,
    CaseResult,
    ContainerBackend,
    RESULT_BEGIN,
    RESULT_END,
    extract_result_payload,
    validate_result_payload,
)
from container.config import (
    ContainerizationConfig,
    DEFAULT_UNSCHEDULABLE_GRACE_SECONDS,
    WorkerPool,
    clamp_poll_interval,
)
from container.spec import CASE_DIR, EvalCaseSpec, sanitize_case_id

# Kubernetes object names are DNS-1123 labels: 63 chars max.
_MAX_NAME_LEN = 63
_NAME_PREFIX = "ebcase"

# ConfigMaps are capped at 1 MiB; warn well before the API rejects the create.
_CONFIGMAP_WARN_BYTES = 700 * 1024
_CONFIGMAP_MAX_BYTES = 1024 * 1024

_APP_LABEL = "evalbench-eval-case"
_DISPATCHER_LABEL = "evalbench.io/dispatcher"
_CONTAINER_NAME = "eval-case"

# Container waiting reasons that will not fix themselves. Without these a case
# with a typo'd image or a missing Secret key sits Pending until its
# `activeDeadlineSeconds` -- by default the case timeout plus ten minutes.
_FAIL_NOW_REASONS = frozenset({
    "InvalidImageName",
    "ErrImageNeverPull",
    "CreateContainerConfigError",
})
# Reasons that are usually transient but become fatal if they persist past
# `image_pull_grace_seconds`. ContainerCreating covers a Secret volume that
# never mounts (FailedMount surfaces only as an event, not a waiting reason).
_FAIL_AFTER_GRACE_REASONS = frozenset({
    "ErrImagePull",
    "ImagePullBackOff",
    "ContainerCreating",
})

# Concurrent sessions share one backend, and each case thread makes a handful
# of calls around submit and collect. The client's default pool is cpu_count*5
# connections; at hundreds of cases that churns connections and logs
# "Connection pool is full, discarding connection".
_CONNECTION_POOL_SIZE = 64

# (connect, read) timeouts in seconds for Kubernetes API calls so a hung TCP
# connection cannot block every case waiter holding the shared refresh lock.
_API_REQUEST_TIMEOUT = (10, 30)
_LOG_REQUEST_TIMEOUT = (10, 60)

# Short grace period for case pods: case_runner exits immediately on SIGTERM,
# and this caps how long kubelet waits if a pod is killed during startup.
_TERMINATION_GRACE_PERIOD_SECONDS = 5

_SA_NAMESPACE_FILE = "/var/run/secrets/kubernetes.io/serviceaccount/namespace"
_ALLOW_LOCAL_KUBECONFIG_ENV = "EVALBENCH_ALLOW_LOCAL_KUBECONFIG"


def _transient_api_errors() -> tuple:
    from kubernetes.client.rest import ApiException
    import urllib3

    return (ApiException, urllib3.exceptions.HTTPError, OSError)


def _format_api_error(exc: BaseException) -> str:
    reason = getattr(exc, "reason", None)
    if reason:
        return str(reason)
    return f"{type(exc).__name__}: {exc}"


def _read_incluster_namespace(path: str = _SA_NAMESPACE_FILE) -> Optional[str]:
    try:
        with open(path, encoding="utf-8") as f:
            return f.read().strip() or None
    except OSError:
        return None


def _job_failure_condition(job):
    """The condition that says why a Job failed, or None.

    `Failed` is the terminal condition. From Kubernetes 1.31 it is added only
    after every pod of the Job has terminated; `FailureTarget` carries the
    same reason from the moment the Job controller decides to fail the Job.
    """
    status = getattr(job, "status", None)
    found = {}
    for condition in (getattr(status, "conditions", None) or []):
        if condition.status == "True":
            found[condition.type] = condition
    return found.get("Failed") or found.get("FailureTarget")


class _StartFailure(NamedTuple):
    """Why a case pod will not start, and which kind of failure that is."""

    # "capacity": no node could take the pod. "startup": the pod was placed
    # but its container cannot start (image, config, volume).
    category: str
    reason: str


class _ClusterView:
    """One LIST of case Jobs and one of case Pods per poll, shared by every case.

    Polling each Job individually costs one API call per in-flight case per
    poll interval -- at 300 concurrent cases and a 5 s interval, 60 QPS against
    the control plane, rising linearly with the fan-out. Here the first waiter
    whose snapshot has gone stale refreshes it for everyone ("single flight"),
    so the cost is two LISTs per interval regardless of how many cases are
    running.
    """

    def __init__(self, batch, core, namespace: str, label_selector: str):
        self._batch = batch
        self._core = core
        self._namespace = namespace
        self._selector = label_selector
        self._refresh_lock = threading.Lock()
        self._changed = threading.Condition()
        self._jobs: dict = {}
        self._pods: dict = {}
        # Monotonic start time of the snapshot currently held. A Job created
        # before this instant must appear in it; one that does not is gone.
        self._snapshot_started: Optional[float] = None
        # Start of the last LIST attempt, successful or not; paces retries.
        self._last_attempt: Optional[float] = None
        # job name -> monotonic time a slow-start waiting reason was first seen.
        self._waiting_since: dict[str, float] = {}
        # job name -> monotonic time PodScheduled=False/Unschedulable was first seen.
        self._unschedulable_since: dict[str, float] = {}

    def refresh_if_stale(self, max_age: float) -> None:
        with self._refresh_lock:
            last = self._last_attempt
            if last is not None and time.monotonic() - last < max_age:
                return

            started = time.monotonic()
            self._last_attempt = started
            try:
                jobs = self._batch.list_namespaced_job(
                    namespace=self._namespace,
                    label_selector=self._selector,
                    _request_timeout=_API_REQUEST_TIMEOUT,
                )
                pods = self._core.list_namespaced_pod(
                    namespace=self._namespace,
                    label_selector=self._selector,
                    _request_timeout=_API_REQUEST_TIMEOUT,
                )
            except _transient_api_errors() as e:
                # Keep the stale snapshot and back off for one interval rather
                # than hammering a struggling API server; case deadlines still
                # bound how long a case can wait.
                logging.warning(
                    "k8s: listing case jobs failed (%s); retrying next poll",
                    _format_api_error(e))
                return

            pods_by_job: dict = {}
            for pod in pods.items:
                job_name = (pod.metadata.labels or {}).get("job-name")
                if job_name:
                    # backoffLimit is 0, so there is at most one pod per Job.
                    pods_by_job[job_name] = pod
            with self._changed:
                self._jobs = {job.metadata.name: job for job in jobs.items}
                self._pods = pods_by_job
                self._snapshot_started = started
                self._changed.notify_all()

    def wait_for_refresh(self, timeout: float) -> None:
        with self._changed:
            self._changed.wait(timeout=max(timeout, 0.0))

    def observe(
        self,
        handle: CaseHandle,
        pull_grace: float,
        unschedulable_grace: float = DEFAULT_UNSCHEDULABLE_GRACE_SECONDS,
    ) -> tuple[str, Optional[object], Optional[object], Optional[_StartFailure]]:
        """Returns (state, job, pod, start_failure) for a case from the snapshot.

        state is one of "unknown" (no snapshot taken since submit), "running",
        "succeeded", "failed", or "missing".
        """
        with self._changed:
            started = self._snapshot_started
            job = self._jobs.get(handle.name)
            pod = self._pods.get(handle.name)

        if started is None or started < handle.submitted_at:
            return "unknown", job, pod, None
        if job is None:
            return "missing", None, pod, None

        state = _job_state(job)
        if state != "running":
            self.forget(handle.name)
            return state, job, pod, None
        return (
            "running",
            job,
            pod,
            self._start_failure(
                handle.name, pod, pull_grace, unschedulable_grace),
        )

    def _start_failure(
        self,
        name: str,
        pod,
        pull_grace: float,
        unschedulable_grace: float,
    ) -> Optional[_StartFailure]:
        if pod is None or pod.status is None:
            return None
        for cs in pod.status.container_statuses or []:
            waiting = cs.state.waiting if cs.state else None
            reason = getattr(waiting, "reason", None)
            if reason in _FAIL_NOW_REASONS:
                return _StartFailure(
                    "startup",
                    f"{reason}: {getattr(waiting, 'message', '') or ''}".strip())
            if reason in _FAIL_AFTER_GRACE_REASONS:
                self._unschedulable_since.pop(name, None)
                first_seen = self._waiting_since.setdefault(name, time.monotonic())
                if time.monotonic() - first_seen >= pull_grace:
                    return _StartFailure("startup", (
                        f"{reason} for over {pull_grace:.0f}s: "
                        f"{getattr(waiting, 'message', '') or ''}"
                    ).strip())
                return None
        self._waiting_since.pop(name, None)

        for cond in pod.status.conditions or []:
            if (
                cond.type == "PodScheduled"
                and cond.status == "False"
                and cond.reason == "Unschedulable"
            ):
                first_seen = self._unschedulable_since.setdefault(
                    name, time.monotonic())
                if time.monotonic() - first_seen >= unschedulable_grace:
                    return _StartFailure("capacity", (
                        f"Unschedulable for over {unschedulable_grace:.0f}s: "
                        f"{getattr(cond, 'message', '') or ''}"
                    ).strip())
                return None
        self._unschedulable_since.pop(name, None)
        return None

    def forget(self, name: str) -> None:
        self._waiting_since.pop(name, None)
        self._unschedulable_since.pop(name, None)


def _job_state(job) -> str:
    status = job.status
    if status is None:
        return "running"
    # Fail closed: check failure counters and conditions before success so a
    # Job that reported any failure is never treated as succeeded.
    if status.failed:
        return "failed"
    saw_complete = False
    saw_failure_target = False
    for condition in status.conditions or []:
        if condition.status != "True":
            continue
        if condition.type == "Failed":
            return "failed"
        if condition.type == "FailureTarget":
            saw_failure_target = True
        if condition.type == "Complete":
            saw_complete = True
    if saw_failure_target:
        # Job controller decided to fail the Job; wait for terminal `Failed`
        # rather than ever reporting `"succeeded"`.
        return "running"
    if status.succeeded or saw_complete:
        return "succeeded"
    return "running"


def _last_non_sentinel_log_line(logs: str, max_chars: int = 300) -> str:
    """Returns the last non-empty log line outside RESULT_BEGIN..RESULT_END."""
    if not logs:
        return ""
    in_sentinel = False
    last_line = ""
    for raw_line in logs.splitlines():
        stripped = raw_line.strip()
        if not stripped:
            continue
        if stripped == RESULT_BEGIN:
            in_sentinel = True
            continue
        if stripped == RESULT_END:
            in_sentinel = False
            continue
        if in_sentinel or RESULT_BEGIN in stripped or RESULT_END in stripped:
            continue
        last_line = stripped
    return last_line[:max_chars]


def _nonzero_container_exit(pod) -> Optional[int]:
    """Returns the case container's non-zero exit code if terminated, else None."""
    status = getattr(pod, "status", None)
    for cs in getattr(status, "container_statuses", None) or []:
        if getattr(cs, "name", None) and cs.name != _CONTAINER_NAME:
            continue
        state = getattr(cs, "state", None)
        terminated = getattr(state, "terminated", None) if state else None
        exit_code = getattr(terminated, "exit_code", None) if terminated else None
        if exit_code is not None and exit_code != 0:
            return int(exit_code)
    return None


class KubernetesJobBackend(ContainerBackend):
    """Submits eval cases as Jobs and collects their results from pod logs."""

    def __init__(self, config: ContainerizationConfig) -> None:
        super().__init__(config)
        from kubernetes import client, config as k8s_config
        from kubernetes.config.config_exception import ConfigException

        try:
            k8s_config.load_incluster_config()
            self._in_cluster = True
            logging.info("k8s: using in-cluster credentials")
        except ConfigException as e:
            if os.environ.get(_ALLOW_LOCAL_KUBECONFIG_ENV, "").lower() not in (
                "1", "true", "yes"
            ):
                raise ValueError(
                    "In-cluster Kubernetes credentials were not found. "
                    "Refusing to fall back to local kubeconfig automatically "
                    "(it may target a production cluster). Set "
                    f"{_ALLOW_LOCAL_KUBECONFIG_ENV}=1 to opt in."
                ) from e
            k8s_config.load_kube_config()
            self._in_cluster = False
            logging.info("k8s: using local kubeconfig")

        configuration = client.Configuration.get_default_copy()
        configuration.connection_pool_maxsize = _CONNECTION_POOL_SIZE
        self._api_client = client.ApiClient(configuration)

        self._k8s = client
        self._batch = client.BatchV1Api(self._api_client)
        self._core = client.CoreV1Api(self._api_client)
        self._counter = 0
        self._counter_lock = threading.Lock()
        self._closed = False

        # The server pod, when known, owns every case Job (see module doc).
        # POD_NAME / POD_UID / POD_NAMESPACE come from the Deployment's
        # downward API.
        self._server_pod_name = os.environ.get("POD_NAME") or None
        self._server_pod_uid = os.environ.get("POD_UID") or None
        self._server_pod_namespace = (
            os.environ.get("POD_NAMESPACE")
            or (_read_incluster_namespace() if self._in_cluster else None)
        )
        # In-cluster, the pod name is unique per pod and stable across
        # supervisord restarts, so orphan sweep reaps only this pod's previous
        # process. Outside the cluster, multiple local runs share a hostname,
        # so append a per-process suffix to keep them from sweeping each other.
        if self._in_cluster:
            self._dispatcher_id = sanitize_case_id(
                self._server_pod_name or socket.gethostname(), max_len=63)
        else:
            suffix = f"{os.getpid()}-{secrets.token_hex(3)}"
            host_budget = _MAX_NAME_LEN - 1 - len(suffix)
            host_slug = sanitize_case_id(
                socket.gethostname(), max_len=max(1, host_budget))
            self._dispatcher_id = f"{host_slug}-{suffix}"

        self._selector = (
            f"app={_APP_LABEL},{_DISPATCHER_LABEL}={self._dispatcher_id}")

        # One backend serves every run in its namespace, and runs may differ
        # in image, service account and the rest. What is the same for all of
        # them is resolved once; what is per run is checked once per value.
        self._run_settings_lock = threading.Lock()
        self._self_image: Optional[str] = None
        self._verified_service_accounts: set[str] = set()
        self._verified_list_access = False
        self._warned_mutable_images: set[str] = set()
        self._warned_no_owner_ref = False

        self._view = _ClusterView(
            self._batch, self._core, config.namespace, self._selector)
        self.prepare(config)
        self.image = self.image_for(config)
        self._sweep_orphans()

    # -- startup ---------------------------------------------------------

    def prepare(self, config: ContainerizationConfig) -> None:
        """Fails a run up front on setup errors that would fail every case."""
        self.image_for(config)
        self._ensure_service_account(config.service_account)
        self._ensure_list_access()

    def image_for(self, config: ContainerizationConfig) -> str:
        """The image a run's case pods use, pinned to a digest when possible.

        By default that is the eval server's own image. Pinning it matters
        twice over: every case in a run gets byte-identical code even if
        `:latest` is pushed mid-run, and the case runner always understands
        the spec format of the orchestrator that wrote the spec.
        """
        if not config.uses_self_image:
            if "@sha256:" not in config.image:
                with self._run_settings_lock:
                    first_time = config.image not in self._warned_mutable_images
                    self._warned_mutable_images.add(config.image)
                if first_time:
                    logging.warning(
                        "k8s: case image %s is a mutable tag; cases in one "
                        "run can land on different builds if it is pushed "
                        "mid-run. Leave `containerization.image` unset to pin "
                        "to the eval server's own digest.", config.image)
            return config.image
        with self._run_settings_lock:
            if self._self_image is None:
                self._self_image = self._resolve_self_image()
            return self._self_image

    def _resolve_self_image(self) -> str:
        """Reads the eval server's own image digest from its pod."""
        from kubernetes.client.rest import ApiException

        pod_name = self._server_pod_name or socket.gethostname()
        try:
            pod = self._core.read_namespaced_pod(
                name=pod_name,
                namespace=self.config.namespace,
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except ApiException as e:
            raise ValueError(
                f"containerization.image is unset, which means 'run cases on "
                f"the eval server's own image', but this process could not "
                f"read its own pod {self.config.namespace}/{pod_name} "
                f"({e.reason}). Outside the cluster, set "
                f"`containerization.image` explicitly.") from e

        wanted = os.environ.get("EVALBENCH_SERVER_CONTAINER", "evalbench-eval")
        statuses = list(pod.status.container_statuses or [])
        chosen = next((cs for cs in statuses if cs.name == wanted), None)
        if chosen is None and len(statuses) == 1:
            chosen = statuses[0]
        if chosen is None:
            names = [cs.name for cs in statuses]
            if names:
                raise ValueError(
                    f"Pod {pod_name} has multiple containers ({names}) and "
                    f"none matches EVALBENCH_SERVER_CONTAINER={wanted!r}; "
                    f"refusing to guess (could pick a sidecar). Set "
                    f"EVALBENCH_SERVER_CONTAINER or `containerization.image`.")
            raise ValueError(
                f"Pod {pod_name} reports no container statuses; cannot "
                f"resolve the eval server image. Set `containerization.image`.")

        image_id = (chosen.image_id or "").split("://", 1)[-1]
        if "@sha256:" in image_id:
            logging.info("k8s: case pods will run the server image %s", image_id)
            return image_id
        logging.warning(
            "k8s: could not resolve a digest for container %s (imageID=%r); "
            "falling back to its tag %s", chosen.name, chosen.image_id,
            chosen.image)
        return chosen.image

    def _ensure_service_account(self, name: str) -> None:
        """Checks a case service account exists, once per name."""
        from kubernetes.client.rest import ApiException

        with self._run_settings_lock:
            if name in self._verified_service_accounts:
                return
        try:
            self._core.read_namespaced_service_account(
                name=name,
                namespace=self.config.namespace,
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except ApiException as e:
            if e.status == 404:
                raise ValueError(
                    f"Case service account {self.config.namespace}/{name} "
                    f"does not exist; every case Job would fail to create its "
                    f"pod. Create it with "
                    f"`evalbench_service/k8s/worker_pools.sh create`.") from e
            # 403: older RBAC without serviceaccounts/get. Not fatal, and not
            # worth re-asking for every case.
            logging.warning(
                "k8s: could not verify case service account %s (%s)",
                name, e.reason)
        with self._run_settings_lock:
            self._verified_service_accounts.add(name)

    def _ensure_list_access(self) -> None:
        """Fails up front on RBAC 403 for Jobs/Pods LIST instead of timing out."""
        from kubernetes.client.rest import ApiException

        with self._run_settings_lock:
            if self._verified_list_access:
                return
        checks = (
            ("jobs", self._batch.list_namespaced_job),
            ("pods", self._core.list_namespaced_pod),
        )
        for resource, list_fn in checks:
            try:
                list_fn(
                    namespace=self.config.namespace,
                    label_selector=self._selector,
                    limit=1,
                    _request_timeout=_API_REQUEST_TIMEOUT,
                )
            except ApiException as e:
                if e.status in (401, 403):
                    raise ValueError(
                        f"Dispatcher cannot list {resource} in namespace "
                        f"{self.config.namespace!r} ({e.status} {e.reason}); "
                        f"cases would appear to hang until timeout. Apply "
                        f"evalbench_service/k8s/worker_rbac.yaml."
                    ) from e
                logging.warning(
                    "k8s: could not verify %s LIST access (%s)",
                    resource, _format_api_error(e))
                return
            except _transient_api_errors() as e:
                logging.warning(
                    "k8s: could not verify %s LIST access (%s)",
                    resource, _format_api_error(e))
                return
        with self._run_settings_lock:
            self._verified_list_access = True

    def _sweep_orphans(self) -> None:
        """Deletes unfinished case Jobs and ownerless ConfigMaps left behind.

        A fresh backend has submitted nothing, so any still-running Job with
        this dispatcher's label belongs to an earlier process in the same pod
        (supervisord restarts the server in place; the pod -- and so the
        ownerReference GC -- survives that). Ownerless ConfigMaps can also
        survive if a process died between ConfigMap create and the adoption
        patch (or if that patch failed).
        """
        surviving_jobs: Optional[set[str]] = None
        try:
            jobs = self._batch.list_namespaced_job(
                namespace=self.config.namespace,
                label_selector=self._selector,
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except _transient_api_errors() as e:
            logging.warning(
                "k8s: orphan job sweep skipped: %s", _format_api_error(e))
        else:
            orphans = [
                j.metadata.name for j in jobs.items
                if _job_state(j) == "running"
            ]
            orphan_set = set(orphans)
            surviving_jobs = {
                j.metadata.name for j in jobs.items
                if j.metadata.name not in orphan_set
            }
            if orphans:
                logging.warning(
                    "k8s: deleting %d orphaned case job(s) from a previous "
                    "eval server process: %s", len(orphans), orphans)
                for name in orphans:
                    self._delete_job(name)

        if surviving_jobs is None:
            return
        try:
            configmaps = self._core.list_namespaced_config_map(
                namespace=self.config.namespace,
                label_selector=self._selector,
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except _transient_api_errors() as e:
            if getattr(e, "status", None) == 403:
                logging.warning(
                    "k8s: ownerless configmap sweep skipped: the dispatcher's "
                    "Role does not allow `list` on configmaps")
            else:
                logging.warning(
                    "k8s: ownerless configmap sweep skipped: %s",
                    _format_api_error(e))
            return
        orphan_cms = [
            cm.metadata.name for cm in configmaps.items
            if not (cm.metadata.owner_references or [])
            and cm.metadata.name not in surviving_jobs
        ]
        if orphan_cms:
            logging.warning(
                "k8s: deleting %d ownerless case configmap(s): %s",
                len(orphan_cms), orphan_cms)
            for name in orphan_cms:
                self._delete_configmap(name)

    # -- submission ------------------------------------------------------

    def submit(
        self,
        spec: EvalCaseSpec,
        pool: WorkerPool,
        deadline_seconds: int,
        config: Optional[ContainerizationConfig] = None,
    ) -> CaseHandle:
        cfg = config or self.config
        if cfg.namespace != self.config.namespace:
            # The sharing key guarantees this; a mismatch is a caller bug that
            # would put the case where this backend's view never looks.
            raise ValueError(
                f"Case for namespace {cfg.namespace!r} submitted to the "
                f"backend for {self.config.namespace!r}")
        self.prepare(cfg)
        name = self._object_name(spec)
        self._create_configmap(name, spec)
        try:
            job = self._create_job(name, spec, pool, deadline_seconds, cfg)
        except Exception:
            # A create that timed out may still have been accepted, and
            # nothing would ever track that Job. Deleting one that was never
            # created is a harmless 404.
            self._delete_job(name)
            # Never strand a ConfigMap whose Job failed to create: nothing else
            # will ever garbage-collect it.
            self._delete_configmap(name)
            raise
        self._adopt_configmap(name, job)
        logging.info(
            "k8s: submitted case %s as job %s on worker pool %s "
            "(deadline %ss)", spec.case_id, name, pool.name, deadline_seconds)
        return CaseHandle(
            case_id=spec.case_id, pool=pool.name, name=name, config=cfg)

    def _object_name(self, spec: EvalCaseSpec) -> str:
        with self._counter_lock:
            self._counter += 1
            index = self._counter
        job_slug = sanitize_case_id(spec.job_id, max_len=8)
        suffix = f"-{job_slug}-{index}"
        budget = _MAX_NAME_LEN - len(_NAME_PREFIX) - 1 - len(suffix)
        case_slug = sanitize_case_id(spec.case_id, max_len=max(1, budget))
        return f"{_NAME_PREFIX}-{case_slug}{suffix}"

    def _labels(self, spec: EvalCaseSpec, pool: Optional[str] = None) -> dict:
        labels = {
            "app": _APP_LABEL,
            _DISPATCHER_LABEL: self._dispatcher_id,
            "evalbench.io/job-id": sanitize_case_id(spec.job_id, max_len=63),
            "evalbench.io/case-id": sanitize_case_id(spec.case_id, max_len=63),
        }
        if pool:
            labels["evalbench.io/worker-pool"] = sanitize_case_id(pool, max_len=63)
        return labels

    def _create_configmap(self, name: str, spec: EvalCaseSpec) -> None:
        size = spec.size_bytes
        if size > _CONFIGMAP_MAX_BYTES:
            raise ValueError(
                f"Eval case {spec.case_id} serializes to {size} bytes, over the "
                f"{_CONFIGMAP_MAX_BYTES}-byte ConfigMap limit. Trim the "
                f"scenario, or bake its large inputs into the case image."
            )
        if size > _CONFIGMAP_WARN_BYTES:
            logging.warning(
                "k8s: case %s spec is %d bytes, close to the 1 MiB ConfigMap "
                "limit", spec.case_id, size)

        body = self._k8s.V1ConfigMap(
            metadata=self._k8s.V1ObjectMeta(
                name=name,
                namespace=self.config.namespace,
                labels=self._labels(spec),
            ),
            data=spec.to_files(),
        )
        self._core.create_namespaced_config_map(
            namespace=self.config.namespace,
            body=body,
            _request_timeout=_API_REQUEST_TIMEOUT,
        )

    def _adopt_configmap(self, name: str, job) -> None:
        """Makes the Job own its ConfigMap, so the TTL controller reaps both.

        Without this the Job's `ttlSecondsAfterFinished` deletes the Job but
        not the ConfigMap, and every kept-for-inspection failure leaks one.
        The ConfigMap has to exist before the Job (the pod mounts it), hence
        the patch after the fact rather than setting it at create time.
        """
        uid = getattr(getattr(job, "metadata", None), "uid", None)
        if not uid:
            return
        try:
            self._core.patch_namespaced_config_map(
                name=name,
                namespace=self.config.namespace,
                body={"metadata": {"ownerReferences": [{
                    "apiVersion": "batch/v1",
                    "kind": "Job",
                    "name": name,
                    "uid": uid,
                    "blockOwnerDeletion": False,
                }]}},
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except _transient_api_errors() as e:
            logging.warning(
                "k8s: could not attach configmap %s to its job (%s); it will "
                "only be deleted by explicit cleanup",
                name, _format_api_error(e))

    def _warn_no_owner_ref_once(self, message: str, *args) -> None:
        with self._run_settings_lock:
            if self._warned_no_owner_ref:
                return
            self._warned_no_owner_ref = True
        logging.warning(message, *args)

    def _owner_references(self, cfg: ContainerizationConfig) -> Optional[list]:
        if not cfg.bind_to_server_pod:
            return None
        if not (self._server_pod_name and self._server_pod_uid):
            self._warn_no_owner_ref_once(
                "k8s: POD_NAME/POD_UID not set; case Jobs will not carry an "
                "ownerReference to the eval server pod and rely on TTL alone.")
            return None
        if self._server_pod_namespace != cfg.namespace:
            self._warn_no_owner_ref_once(
                "k8s: server pod namespace (%r) does not match job namespace "
                "(%r); skipping ownerReference so Kubernetes GC does not "
                "immediately delete cross-namespace Jobs.",
                self._server_pod_namespace, cfg.namespace)
            return None
        return [self._k8s.V1OwnerReference(
            api_version="v1",
            kind="Pod",
            name=self._server_pod_name,
            uid=self._server_pod_uid,
            # Needs no extra RBAC, and the server pod's deletion should not
            # wait on its cases anyway.
            block_owner_deletion=False,
            controller=False,
        )]

    def _create_job(
        self,
        name: str,
        spec: EvalCaseSpec,
        pool: WorkerPool,
        deadline_seconds: int,
        cfg: ContainerizationConfig,
    ):
        client = self._k8s
        image = self.image_for(cfg)

        volume_mounts = [
            client.V1VolumeMount(name="case-spec", mount_path=CASE_DIR, read_only=True),
            client.V1VolumeMount(name="tmp", mount_path="/tmp"),
        ]
        volumes = [
            client.V1Volume(
                name="case-spec",
                config_map=client.V1ConfigMapVolumeSource(name=name),
            ),
            client.V1Volume(name="tmp", empty_dir=client.V1EmptyDirVolumeSource()),
        ]
        used_vol_names = {"case-spec", "tmp"}
        for secret in cfg.secrets:
            base_slug = sanitize_case_id(secret.name, max_len=40)
            vol_name = f"secret-{base_slug}"
            suffix = 1
            while vol_name in used_vol_names:
                suffix_str = f"-{suffix}"
                slug = sanitize_case_id(
                    secret.name, max_len=40 - len(suffix_str))
                vol_name = f"secret-{slug}{suffix_str}"
                suffix += 1
            used_vol_names.add(vol_name)
            volume_mounts.append(
                client.V1VolumeMount(
                    name=vol_name,
                    mount_path=secret.mount_path,
                    read_only=secret.read_only,
                )
            )
            volumes.append(
                client.V1Volume(
                    name=vol_name,
                    secret=client.V1SecretVolumeSource(
                        secret_name=secret.name,
                        default_mode=secret.default_mode,
                        optional=secret.optional,
                    ),
                )
            )

        env_vars = {
            # Selects the pure-Python protobuf implementation, the same
            # setting the server image and run_service.sh use.
            "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION": "python",
        }
        # A case pod inherits none of the eval server Deployment's environment,
        # so the vars the simulated user and LLM judges resolve their Vertex
        # project/region from have to be carried across explicitly.
        env_vars.update(cfg.resolved_env())
        # Set last so a run's `env:` cannot change them: the runner reports
        # EVALBENCH_CASE_ID back when it crashes, and `_collect` rejects a
        # result that names another case.
        env_vars.update({
            "EVALBENCH_CASE_DIR": CASE_DIR,
            "EVALBENCH_JOB_ID": spec.job_id,
            "EVALBENCH_CASE_ID": spec.case_id,
            "EVALBENCH_WORKER_POOL": pool.name,
        })
        env = [
            client.V1EnvVar(name=name, value=value)
            for name, value in env_vars.items()
        ]

        resources = cfg.pool_resources(pool) or {}
        resource_requirements = client.V1ResourceRequirements(
            requests=resources.get("requests") or None,
            limits=resources.get("limits") or None,
        )

        container = client.V1Container(
            name=_CONTAINER_NAME,
            image=image,
            image_pull_policy=cfg.pull_policy_for(image),
            command=list(cfg.command),
            args=[f"--case_dir={CASE_DIR}"],
            working_dir="/evalbench",
            env=env,
            resources=resource_requirements,
            volume_mounts=volume_mounts,
        )

        node_selector = {cfg.pool_selector_label: pool.name}
        node_selector.update(pool.node_selector)

        pod_spec = client.V1PodSpec(
            restart_policy="Never",
            termination_grace_period_seconds=_TERMINATION_GRACE_PERIOD_SECONDS,
            service_account_name=cfg.service_account,
            automount_service_account_token=cfg.automount_service_account_token,
            node_selector=node_selector,
            tolerations=[
                client.V1Toleration(
                    key=cfg.taint_key,
                    operator="Equal",
                    value=cfg.taint_value,
                    effect="NoSchedule",
                )
            ],
            containers=[container],
            volumes=volumes,
            # Claude Code's sandbox chowns its fake home for the non-root
            # `claudeuser`, which needs root in the container -- the same
            # security context the eval server itself runs under.
            security_context=client.V1PodSecurityContext(
                run_as_user=0,
                run_as_group=0,
                seccomp_profile=client.V1SeccompProfile(
                    type="RuntimeDefault"),
            ),
        )

        job = client.V1Job(
            metadata=client.V1ObjectMeta(
                name=name,
                namespace=self.config.namespace,
                labels=self._labels(spec, pool.name),
                owner_references=self._owner_references(cfg),
            ),
            spec=client.V1JobSpec(
                # One shot: a retried eval case would double-charge tokens and
                # report a run the orchestrator never asked for.
                backoff_limit=0,
                active_deadline_seconds=deadline_seconds,
                ttl_seconds_after_finished=cfg.ttl_seconds_after_finished,
                template=client.V1PodTemplateSpec(
                    metadata=client.V1ObjectMeta(
                        labels=self._labels(spec, pool.name)),
                    spec=pod_spec,
                ),
            ),
        )
        return self._batch.create_namespaced_job(
            namespace=self.config.namespace,
            body=job,
            _request_timeout=_API_REQUEST_TIMEOUT,
        )

    # -- collection ------------------------------------------------------

    def wait(
        self,
        handle: CaseHandle,
        timeout_seconds: Optional[float] = None,
        cancel_event: Optional[threading.Event] = None,
    ) -> CaseResult:
        # `is not None`, not truthiness: a 0s timeout means "already expired",
        # not "wait forever".
        deadline = (
            time.monotonic() + timeout_seconds
            if timeout_seconds is not None
            else None
        )
        cfg = handle.config or self.config
        interval = clamp_poll_interval(cfg.poll_interval_seconds)

        terminal = False
        try:
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    handle.abandoned = True
                    return self._error_result(
                        handle, "Cancelled: the eval RPC that started this "
                        "case was cancelled before it finished.",
                        failure_category="cancelled")

                self._view.refresh_if_stale(interval)
                state, job, pod, start_failure = self._view.observe(
                    handle,
                    cfg.image_pull_grace_seconds,
                    cfg.unschedulable_grace_seconds,
                )

                if state in ("succeeded", "failed"):
                    terminal = True
                    return self._collect(
                        handle, pod, failed=(state == "failed"), job=job)
                if state == "missing":
                    terminal = True
                    return self._error_result(
                        handle,
                        f"Job {handle.name} disappeared before reporting a "
                        f"result (deleted externally, or reaped by its TTL "
                        f"before it was collected).",
                        failure_category="infrastructure")
                if start_failure:
                    handle.abandoned = True
                    return self._error_result(
                        handle,
                        f"Case pod cannot start: {start_failure.reason}. "
                        f"{self._scheduling_detail(handle.name, pod)}",
                        logs=self._pod_logs(handle.name, pod),
                        failure_category=start_failure.category)

                if deadline is not None and time.monotonic() >= deadline:
                    handle.abandoned = True
                    result = self._error_result(
                        handle,
                        f"Case container did not finish within "
                        f"{timeout_seconds:.0f}s. "
                        f"{self._scheduling_detail(handle.name, pod)}",
                        logs=self._pod_logs(handle.name, pod),
                        failure_category="timeout")
                    result.timed_out = True
                    return result

                self._view.wait_for_refresh(interval)
        except BaseException:
            if not terminal:
                handle.abandoned = True
            raise
        finally:
            self._view.forget(handle.name)

    def _error_result(
        self,
        handle: CaseHandle,
        error: str,
        logs: str = "",
        failure_category: Optional[str] = None,
    ) -> CaseResult:
        return CaseResult(
            case_id=handle.case_id,
            error=error,
            pool=handle.pool,
            container_ref=handle.name,
            logs=logs,
            failure_category=failure_category,
        )

    def _failed_case_result(
        self,
        handle: CaseHandle,
        pod,
        job,
        logs: str,
        *,
        pods: Optional[list] = None,
        exit_code: Optional[int] = None,
        no_payload: bool = False,
    ) -> CaseResult:
        condition = _job_failure_condition(job)
        why = ""
        if condition is not None:
            why = f"Job condition {condition.type} ({condition.reason}"
            if condition.message:
                why += f": {condition.message}"
            why += "). "
        deadline_hit = (
            condition is not None
            and condition.reason == "DeadlineExceeded"
        )
        resolved_pod = pod if pod is not None else (
            pods[0] if pods else None
        )
        if deadline_hit and resolved_pod is None:
            # The Job controller deletes the pod when the deadline fires,
            # so its absence does not mean the case was never scheduled.
            detail = ""
        else:
            detail = self._scheduling_detail(
                handle.name, resolved_pod, pods=pods
            )
        # A Job killed by activeDeadlineSeconds is a timeout, and should
        # be reported as one rather than as a crash.
        timed_out = deadline_hit or "DeadlineExceeded" in detail
        if no_payload:
            prefix = (
                "Case container produced no result payload "
                "(job reported success)."
            )
        elif exit_code is not None:
            prefix = (
                f"Case container exited with code {exit_code} "
                f"(result payload ignored)."
            )
        else:
            prefix = "Case job failed (result payload ignored)."
        tail = ""
        if not timed_out and not no_payload:
            last_line = _last_non_sentinel_log_line(logs)
            if last_line and not last_line.startswith("<"):
                tail = f" Last log: {last_line}"
        result = self._error_result(
            handle,
            f"{prefix} {why}{detail}{tail}".strip(),
            logs=logs,
            failure_category="timeout" if timed_out else "infrastructure",
        )
        result.timed_out = timed_out
        return result

    def _collect(
        self, handle: CaseHandle, pod, failed: bool, job=None
    ) -> CaseResult:
        pods: Optional[list] = [pod] if pod is not None else None
        pods_lookup_error: Optional[str] = None
        if pods is None:
            try:
                pods = self._pods_for_job(handle.name)
            except _transient_api_errors() as e:
                pods_lookup_error = _format_api_error(e)

        if pods_lookup_error is not None:
            logs = (
                f"<failed to list pods for job {handle.name}: "
                f"{pods_lookup_error}>"
            )
        else:
            logs = self._pod_logs(handle.name, pods=pods)

        exit_code = None
        for p in pods or []:
            code = _nonzero_container_exit(p)
            if code is not None:
                exit_code = code
                break

        # Never trust sentinel payloads from a failed Job or a container that
        # exited non-zero: an untrusted agent could print RESULT_BEGIN before
        # crashing or hitting its deadline to forge a passing case or mask a
        # timeout.
        if failed or exit_code is not None:
            return self._failed_case_result(
                handle, pod, job, logs, pods=pods, exit_code=exit_code
            )

        payload = extract_result_payload(logs)
        if payload is None:
            return self._failed_case_result(
                handle, pod, job, logs, pods=pods, no_payload=True
            )

        shape_error = validate_result_payload(payload, handle.case_id)
        if shape_error is not None:
            return self._error_result(
                handle,
                f"Case container produced an invalid result payload: "
                f"{shape_error}.",
                logs=logs,
                failure_category="infrastructure",
            )

        result = CaseResult.from_payload(handle.case_id, payload)
        result.pool = handle.pool
        result.container_ref = handle.name
        result.logs = logs
        return result

    def _pods_for_job(self, name: str) -> list:
        pods = self._core.list_namespaced_pod(
            namespace=self.config.namespace,
            label_selector=f"job-name={name}",
            _request_timeout=_API_REQUEST_TIMEOUT,
        )
        return list(pods.items)

    def _read_pod_log(self, pod_name: str) -> str:
        """Reads one pod's log as text.

        `_preload_content=False` is load-bearing, not an optimization. With the
        default the generated client hands the raw bytes to its `str`
        deserializer, which calls `str()` on them -- so the caller gets the
        *repr* of a bytes object: a literal ``b'...'`` wrapper with every
        newline escaped to a backslash-n. The sentinel markers survive that
        (they contain no escapes) but the JSON between them does not, and
        `json.loads` rejects a backslash where it expects whitespace. Every
        case would come back as "produced no result payload".
        """
        response = self._core.read_namespaced_pod_log(
            name=pod_name,
            namespace=self.config.namespace,
            container=_CONTAINER_NAME,
            _preload_content=False,
            _request_timeout=_LOG_REQUEST_TIMEOUT,
        )
        return response.data.decode("utf-8", errors="replace")

    def _pod_logs(
        self, name: str, pod=None, *, pods: Optional[list] = None
    ) -> str:
        if pods is not None:
            resolved_pods = pods
        elif pod is not None:
            resolved_pods = [pod]
        else:
            try:
                resolved_pods = self._pods_for_job(name)
            except _transient_api_errors() as e:
                return (
                    f"<failed to list pods for job {name}: "
                    f"{_format_api_error(e)}>")

        chunks = []
        for p in resolved_pods:
            try:
                chunks.append(self._read_pod_log(p.metadata.name))
            except _transient_api_errors() as e:
                # A pod that never started (ImagePullBackOff, Unschedulable)
                # has no logs; its status is reported separately.
                chunks.append(
                    f"<no logs for pod {p.metadata.name}: "
                    f"{_format_api_error(e)}>")
        return "\n".join(chunks)

    def _scheduling_detail(
        self, name: str, pod=None, *, pods: Optional[list] = None
    ) -> str:
        """A short human-readable reason for why a case has no result."""
        if pods is not None:
            resolved_pods = pods
        elif pod is not None:
            resolved_pods = [pod]
        else:
            try:
                resolved_pods = self._pods_for_job(name)
            except _transient_api_errors() as e:
                return (
                    f"Could not inspect pods for job {name}: "
                    f"{_format_api_error(e)}")
        if not resolved_pods:
            return (
                f"Job {name} has no pods -- it was most likely never scheduled "
                f"onto its worker pool."
            )

        details = []
        for p in resolved_pods:
            status = p.status
            parts = [f"pod {p.metadata.name} phase={status.phase}"]
            if getattr(status, "reason", None):
                parts.append(f"reason={status.reason}")
            for condition in status.conditions or []:
                if condition.status != "True" and condition.reason:
                    parts.append(f"{condition.type}={condition.reason}")
            for cs in (status.container_statuses or []):
                waiting = cs.state.waiting if cs.state else None
                terminated = cs.state.terminated if cs.state else None
                if waiting and waiting.reason:
                    parts.append(f"waiting={waiting.reason}")
                if terminated:
                    parts.append(
                        f"exit={terminated.exit_code} reason={terminated.reason}")
            details.append(", ".join(parts))
        return "; ".join(details)

    # -- teardown --------------------------------------------------------

    def cleanup(self, handle: CaseHandle, succeeded: bool) -> None:
        cfg = handle.config or self.config
        if handle.abandoned:
            # Possibly still running: keeping it would only hold a node slot
            # and keep spending tokens until its deadline.
            logging.info("k8s: stopping abandoned case job %s", handle.name)
        elif not succeeded and cfg.keep_failed_jobs:
            logging.info(
                "k8s: keeping failed job %s (and its ConfigMap) for inspection "
                "for %ss; `kubectl -n %s describe job %s`",
                handle.name, cfg.ttl_seconds_after_finished,
                self.config.namespace, handle.name)
            return
        self._delete_job(handle.name)
        # Normally collected with the Job via its ownerReference; deleted
        # explicitly too in case the adoption patch failed.
        self._delete_configmap(handle.name)

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._api_client.close()
        except Exception:
            logging.debug("k8s: closing API client failed", exc_info=True)

    def _delete_job(self, name: str) -> None:
        try:
            self._batch.delete_namespaced_job(
                name=name,
                namespace=self.config.namespace,
                body=self._k8s.V1DeleteOptions(propagation_policy="Background"),
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except _transient_api_errors() as e:
            if getattr(e, "status", None) != 404:
                logging.warning(
                    "k8s: failed to delete job %s: %s",
                    name, _format_api_error(e))

    def _delete_configmap(self, name: str) -> None:
        try:
            self._core.delete_namespaced_config_map(
                name=name,
                namespace=self.config.namespace,
                _request_timeout=_API_REQUEST_TIMEOUT,
            )
        except _transient_api_errors() as e:
            if getattr(e, "status", None) != 404:
                logging.warning(
                    "k8s: failed to delete configmap %s: %s",
                    name, _format_api_error(e))
