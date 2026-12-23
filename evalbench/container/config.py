"""Parses the `containerization:` block of a run config."""

from dataclasses import dataclass, field
from typing import Any, Optional
import copy
import logging
import math
import os

from util.config import parse_timeout_seconds

# Dedicated worker pools created by `evalbench_service/k8s/worker_pools.sh`
# carry this label (`evalbench.io/worker-pool=<pool>`). Selecting on a
# worker-pool-only label -- rather than GKE's `cloud.google.com/gke-nodepool`,
# which every node pool carries -- ensures a case pod cannot schedule onto
# the eval server's own untainted node pool even if a run config names it in
# `worker_pools` (a toleration permits tainted nodes; it does not block
# untainted ones).
DEFAULT_POOL_LABEL = "evalbench.io/worker-pool"

# Worker pools created by `evalbench_service/k8s/worker_pools.sh` carry this
# taint so that only eval-case Jobs (which tolerate it) land on them and the
# eval server itself keeps scheduling on the default pool.
DEFAULT_TAINT_KEY = "evalbench.io/dedicated"
DEFAULT_TAINT_VALUE = "eval-worker"

# Default per-case resources. CPU/memory prevent a bare config from landing as
# an unbounded BestEffort pod; memory limit equals request so cases cannot
# burst and OOM-kill neighbours on the node. Disk accounts for the ~900 MiB
# image plus Claude Code's per-case npm install on a node with ~44 GiB of
# allocatable ephemeral storage. See `ContainerizationConfig.pool_resources`.
DEFAULT_CPU_REQUEST = "1"
DEFAULT_CPU_LIMIT = "4"
DEFAULT_MEMORY_REQUEST = "4Gi"
DEFAULT_MEMORY_LIMIT = "4Gi"
DEFAULT_EPHEMERAL_STORAGE_REQUEST = "8Gi"
DEFAULT_EPHEMERAL_STORAGE_LIMIT = "20Gi"

DEFAULT_NAMESPACE = "evalbench-namespace"
# Case pods run the agent under eval -- as root, executing whatever the model
# decides to. They get their own KSA, bound to the same GCP service account via
# Workload Identity but holding no Kubernetes RBAC, so an agent cannot reach
# the dispatcher's rights to create, read, or delete Jobs and ConfigMaps in the
# namespace. Created by `evalbench_service/k8s/worker_pools.sh`.
DEFAULT_SERVICE_ACCOUNT = "evalbench-case-ksa"

# `image:` value (and the meaning of leaving it unset) for "run cases on the
# exact image this eval server is running", resolved to a digest at startup.
SELF_IMAGE = "self"

# How long a case may sit in ErrImagePull / ImagePullBackOff before it is
# failed. Pull errors are often transient (registry blips, node cold start),
# so these get a grace period; config errors such as a missing Secret or a
# malformed image reference fail immediately.
DEFAULT_IMAGE_PULL_GRACE_SECONDS = 300.0
# How long a case pod may remain Unschedulable (e.g. while a scaled-to-zero
# worker pool provisions a node) before failing fast as a scheduling error
# rather than burning its full case deadline.
DEFAULT_UNSCHEDULABLE_GRACE_SECONDS = 600.0
# Lower bound for poll_interval_seconds so a misconfigured run (e.g. 0) cannot
# spin-loop Kubernetes LIST calls.
MIN_POLL_INTERVAL_SECONDS = 1.0

# Run the case runner the same way supervisord runs eval_server.py -- by path,
# so Python puts /evalbench/evalbench on sys.path and the flat intra-package
# imports (`from work import work`) resolve.
DEFAULT_CASE_COMMAND = ["python", "/evalbench/evalbench/container/case_runner.py"]

# Wall-clock grace added on top of the eval case timeout before Kubernetes
# kills the Job: image pull, uv startup and result upload all happen outside
# the window the case runner itself enforces.
DEFAULT_TIMEOUT_GRACE_SECONDS = 600.0
DEFAULT_CASE_TIMEOUT_SECONDS = 3600.0

# Env vars copied from the orchestrator into every case container when they are
# set. A case container inherits none of the eval server Deployment's
# environment, but the whole case -- simulated user and LLM judges included --
# now runs inside it, and `util.gcp` resolves the Vertex project/region from
# these when the model YAML does not name them. Without this, every case dies
# with "No GCP project_id found in config or environment variables."
#
# Deliberately config, not credentials: Job specs are readable by anyone with
# `get jobs` in the namespace, so passwords and API keys belong in `secrets:`
# or an explicit `env:` entry the operator has chosen to expose.
DEFAULT_INHERITED_ENV = (
    "EVAL_GCP_PROJECT_ID",
    "EVAL_GCP_PROJECT_REGION",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "EVALBENCH_CUSTOM_CLASS_MODULES",
    "EVALBENCH_SECRET_CHECK",
    "EVALBENCH_ALLOWED_DB_SECRETS",
    "EVALBENCH_ALLOWED_MODEL_SECRETS",
)

# Default per-pool concurrency when neither the deployment env var
# (`EVALBENCH_MAX_CONCURRENT_PER_POOL`) nor a local config overrides it.
DEFAULT_MAX_CONCURRENT_PER_POOL = 8

# Optional cap (in seconds) on how long a containerized run may wait for its
# first free worker-pool slot before timing out (admission timeout). Unset or
# empty waits indefinitely.
MAX_SLOT_WAIT_ENV = "EVALBENCH_MAX_SLOT_WAIT_SECONDS"

# Server-side kill switch: set to a falsy value (`false`, `0`, `no`, `off`)
# to disable containerized execution for all new runs and fall back to
# in-process execution without waiting for clients to edit run configs.
# Updating this env var on the GKE Deployment restarts the singleton server
# pod and terminates any in-flight runs and case Jobs.
CONTAINERIZATION_ENABLED_ENV = "EVALBENCH_CONTAINERIZATION_ENABLED"
_TRUTHY_ENV_VALUES = frozenset({"1", "true", "yes", "on"})
_FALSY_ENV_VALUES = frozenset({"0", "false", "no", "off"})

# What a run config that is sent to the eval server may set under
# `containerization:`: only whether to enable containerization (either the
# shorthand `containerization: true|false` or `containerization: {enabled:
# true|false}`). Worker pools, concurrency, resources, timeouts, image,
# namespace, service account, and every other setting belong to whoever deploys
# the eval server, not to whoever sends it a run. See
# `reject_server_owned_settings`.
RUN_CONFIG_KEYS = frozenset({"enabled"})


def _parse_positive_int(raw: Any, name: str) -> int:
    """Parses a positive integer, rejecting booleans, floats, and <= 0."""
    if isinstance(raw, bool) or not isinstance(raw, (int, str)):
        raise ValueError(f"{name} must be a positive integer, got {raw!r}.")
    try:
        value = int(raw.strip()) if isinstance(raw, str) else raw
    except ValueError as e:
        raise ValueError(
            f"{name} must be a positive integer, got {raw!r}."
        ) from e
    if value <= 0:
        raise ValueError(f"{name} must be a positive integer, got {value}.")
    return value


@dataclass
class WorkerPool:
    """One dedicated worker pool that eval cases can be scheduled onto."""

    name: str
    # Per-pool overrides; fall back to the top-level values when unset.
    max_concurrent: Optional[int] = None
    resources: Optional[dict] = None
    node_selector: dict = field(default_factory=dict)

    @classmethod
    def parse(cls, raw: Any) -> "WorkerPool":
        if isinstance(raw, str):
            name = raw.strip()
            if not name:
                raise ValueError(f"worker_pools entry cannot be blank: {raw!r}")
            return cls(name=name)
        if not isinstance(raw, dict):
            raise ValueError(
                f"worker_pools entries must be a string or a mapping, got "
                f"{type(raw).__name__}: {raw!r}"
            )
        name = raw.get("name")
        if not isinstance(name, str) or not name.strip():
            raise ValueError(
                f"worker_pools entry needs a non-empty string 'name': {raw!r}"
            )
        raw_max = raw.get("max_concurrent")
        max_concurrent = (
            _parse_positive_int(raw_max, "worker_pools[].max_concurrent")
            if raw_max is not None
            else None
        )
        return cls(
            name=name.strip(),
            max_concurrent=max_concurrent,
            resources=raw.get("resources"),
            node_selector=dict(raw.get("node_selector") or {}),
        )


@dataclass
class SecretMount:
    """A Secret to mount into every case container.

    Case containers get none of the eval server's volumes, so anything the
    generator reads off disk has to be declared here.
    """

    name: str
    mount_path: str
    read_only: bool = True
    default_mode: int = 0o444
    optional: bool = False

    @classmethod
    def parse(cls, raw: Any) -> "SecretMount":
        if not isinstance(raw, dict):
            raise ValueError(
                f"containerization.secrets entries must be mappings with "
                f"'name' and 'mount_path', got {raw!r}")
        name, mount_path = raw.get("name"), raw.get("mount_path")
        if not name or not mount_path:
            raise ValueError(
                f"containerization.secrets entry needs both 'name' and "
                f"'mount_path': {raw!r}")
        return cls(
            name=str(name),
            mount_path=str(mount_path),
            read_only=bool(raw.get("read_only", True)),
            default_mode=int(raw.get("default_mode", 0o444)),
            optional=bool(raw.get("optional", False)),
        )


@dataclass
class ContainerizationConfig:
    """Settings for running each eval case in its own container.

    In a run config sent to the eval server, a caller only opts in::

        containerization: true

    Worker pools and concurrency come from the eval server deployment
    (`EVALBENCH_WORKER_POOLS`, `EVALBENCH_MAX_CONCURRENT_PER_POOL`), and local
    CLI or programmatic configs may pass a mapping with explicit overrides.
    Setting `EVALBENCH_CONTAINERIZATION_ENABLED` to a falsy value disables
    containerization for all new runs regardless of run config.
    """

    enabled: bool = False
    backend: str = "gke"
    # Empty or "self": the eval server's own image, pinned by digest.
    image: str = ""
    namespace: str = DEFAULT_NAMESPACE
    service_account: str = DEFAULT_SERVICE_ACCOUNT
    worker_pools: list[WorkerPool] = field(default_factory=list)
    pool_selector_label: str = DEFAULT_POOL_LABEL
    max_concurrent_per_pool: int = DEFAULT_MAX_CONCURRENT_PER_POOL
    resources: dict = field(default_factory=dict)
    env: dict = field(default_factory=dict)
    # Orchestrator env vars to copy into each case container. `env` wins on a
    # collision. Set to [] to disable inheritance entirely.
    inherit_env: list[str] = field(
        default_factory=lambda: list(DEFAULT_INHERITED_ENV))
    secrets: list[SecretMount] = field(default_factory=list)
    command: list[str] = field(default_factory=lambda: list(DEFAULT_CASE_COMMAND))
    # None derives it from the image: IfNotPresent for a digest (immutable,
    # so a node never needs to re-check the registry), Always for a tag.
    image_pull_policy: Optional[str] = None
    poll_interval_seconds: float = 5.0
    ttl_seconds_after_finished: int = 900
    # Kubernetes-side deadline. None means "derive from the eval case timeout".
    job_timeout_seconds: Optional[float] = None
    # Optional admission cap (seconds) on how long a containerized run may wait
    # for its first free worker-pool slot when every pool is full. None means
    # wait indefinitely.
    slot_wait_timeout_seconds: Optional[float] = None
    taint_key: str = DEFAULT_TAINT_KEY
    taint_value: str = DEFAULT_TAINT_VALUE
    # Keep failed Jobs and their ConfigMaps around for `kubectl describe`
    # until `ttl_seconds_after_finished` reaps them.
    keep_failed_jobs: bool = True
    # The agent never needs the Kubernetes API; Workload Identity works
    # without the token. Leaving it unmounted keeps the case's KSA rights
    # unreachable from inside the sandbox even if RBAC is later widened.
    automount_service_account_token: bool = False
    # Make each case Job a dependent of the eval server pod, so deleting or
    # replacing the pod garbage-collects its in-flight cases instead of
    # leaving them running (and spending tokens) with nobody to report to.
    bind_to_server_pod: bool = True
    image_pull_grace_seconds: float = DEFAULT_IMAGE_PULL_GRACE_SECONDS
    unschedulable_grace_seconds: float = DEFAULT_UNSCHEDULABLE_GRACE_SECONDS

    @property
    def pool_names(self) -> list[str]:
        return [p.name for p in self.worker_pools]

    @property
    def uses_self_image(self) -> bool:
        return not self.image or self.image == SELF_IMAGE

    def pull_policy_for(self, image: str) -> str:
        if self.image_pull_policy:
            return self.image_pull_policy
        return "IfNotPresent" if "@sha256:" in image else "Always"

    def deadline_seconds(self, case_timeout_seconds: Optional[float]) -> int:
        """Job `activeDeadlineSeconds` for a case with the given timeout."""
        if self.job_timeout_seconds is not None:
            return int(self.job_timeout_seconds)
        base = (
            case_timeout_seconds
            if case_timeout_seconds is not None
            else DEFAULT_CASE_TIMEOUT_SECONDS
        )
        return int(base + DEFAULT_TIMEOUT_GRACE_SECONDS)

    def pool_resources(self, pool: WorkerPool) -> dict:
        """Effective resource requirements for a case on `pool`.

        A resource the run says nothing about gets a default request and
        limit. For `ephemeral-storage` that is not a nicety: a case pod pulls
        a ~900 MiB image and then has Claude
        Code npm-install itself into a fresh sandbox, and a node advertises
        only ~44 GiB of allocatable ephemeral storage. Without a request the
        scheduler treats that as zero and keeps packing pods until the disk
        fills, at which point the kubelet raises DiskPressure and starts
        evicting -- including whatever else shares the node. That is not
        theoretical; a 100-case run evicted the eval server this way.

        The request makes the scheduler stop at a safe density; the limit
        makes a runaway case die instead of taking the node down with it.
        """
        resources = pool.resources if pool.resources is not None else self.resources
        resources = copy.deepcopy(resources) if resources else {}
        requests = resources.get("requests") or {}
        limits = resources.get("limits") or {}
        defaults = {
            "cpu": (DEFAULT_CPU_REQUEST, DEFAULT_CPU_LIMIT),
            "memory": (DEFAULT_MEMORY_REQUEST, DEFAULT_MEMORY_LIMIT),
            "ephemeral-storage": (
                DEFAULT_EPHEMERAL_STORAGE_REQUEST,
                DEFAULT_EPHEMERAL_STORAGE_LIMIT,
            ),
        }
        for name, (request, limit) in defaults.items():
            # Only where the run set neither side. A default placed next to a
            # value the run chose can put the request above the limit, which
            # Kubernetes rejects. Left alone, a lone limit also becomes the
            # request, and a lone request runs without a limit.
            if name not in requests and name not in limits:
                requests[name] = request
                limits[name] = limit
        resources["requests"] = requests
        resources["limits"] = limits
        return resources

    def pool_capacity(self, pool: WorkerPool) -> int:
        capacity = (
            pool.max_concurrent
            if pool.max_concurrent is not None
            else self.max_concurrent_per_pool
        )
        return max(1, int(capacity))

    @property
    def total_capacity(self) -> int:
        return sum(self.pool_capacity(p) for p in self.worker_pools)

    def resolved_env(self, environ: Optional[dict] = None) -> dict[str, str]:
        """Env for a case container: inherited vars, then explicit overrides."""
        environ = os.environ if environ is None else environ
        resolved = {
            name: environ[name]
            for name in self.inherit_env
            if environ.get(name) is not None
        }
        resolved.update({str(k): str(v) for k, v in self.env.items()})
        return resolved


def clamp_poll_interval(seconds: float) -> float:
    """Clamps a poll interval to at least `MIN_POLL_INTERVAL_SECONDS`."""
    value = float(seconds)
    if not math.isfinite(value) or value < MIN_POLL_INTERVAL_SECONDS:
        return MIN_POLL_INTERVAL_SECONDS
    return value


def is_containerization_allowed(
    environ: Optional[dict] = None,
) -> bool:
    """Whether the server kill switch allows containerized execution.

    Reads `EVALBENCH_CONTAINERIZATION_ENABLED`. Unset or empty means allowed
    (each run config still opts in with `containerization: true`). Falsy values
    (`0`, `false`, `no`, `off`, case-insensitive) disable containerization for
    all new runs so operators can roll back to in-process execution without
    changing client configs. Unrecognized values raise `ValueError` so a typo
    cannot silently bypass the switch.
    """
    env = os.environ if environ is None else environ
    raw = env.get(CONTAINERIZATION_ENABLED_ENV)
    if raw is None:
        return True
    normalized = raw.strip().lower()
    if not normalized or normalized in _TRUTHY_ENV_VALUES:
        return True
    if normalized in _FALSY_ENV_VALUES:
        return False
    raise ValueError(
        f"{CONTAINERIZATION_ENABLED_ENV} must be a boolean "
        f"('true'/'false', '1'/'0', 'yes'/'no', 'on'/'off'), got {raw!r}."
    )


def containerization_requested(config: Optional[dict]) -> bool:
    """Whether the run config opts into containerized execution.

    Accepts either the boolean shorthand (`containerization: true`) or the
    mapping form (`containerization: {enabled: true}`). A cheap check for
    callers that only need to route (the gRPC server picks an executor with
    it); it does not validate the block.
    """
    raw = (config or {}).get("containerization")
    if isinstance(raw, bool):
        return raw
    return isinstance(raw, dict) and raw.get("enabled") is True


def reject_server_owned_settings(config: Any) -> None:
    """Raises ValueError if a run config sets what only the server may set.

    For a run config that arrives over the `EvalConfig` RPC. Under
    `containerization`, a caller may set only `true`/`false` (or a mapping with
    only `enabled: true|false`), whether enabled or not. Worker pools and every
    other setting belong to the eval server deployment. A config that an
    operator runs from the command line is their own, and is not checked.
    """
    if not isinstance(config, dict) or "containerization" not in config:
        return
    raw = config["containerization"]
    if raw is None or isinstance(raw, bool):
        return
    if not isinstance(raw, dict):
        raise ValueError(
            f"`containerization` must be a boolean or a mapping with "
            f"`enabled`, got {type(raw).__name__}."
        )
    found = {
        f"containerization.{key}" for key in raw if key not in RUN_CONFIG_KEYS}
    if found:
        raise ValueError(
            f"A run config sent to the eval server cannot set "
            f"{', '.join(sorted(found))}. Set only `containerization: true` "
            f"or `containerization: false` (or `enabled` under "
            f"`containerization:`). Worker pools and all other "
            f"containerization settings are managed by the eval server "
            f"deployment."
        )
    if "enabled" in raw and not isinstance(raw["enabled"], bool):
        raise ValueError(
            f"`containerization.enabled` must be a boolean (true or false), "
            f"got {type(raw['enabled']).__name__}."
        )


def _default_namespace() -> str:
    """The namespace of the cases when the run config names none.

    Under the eval server that is the server's own namespace (POD_NAMESPACE,
    from the Deployment's downward API). The rights of the dispatcher are
    namespaced, and a Job can only be owned by a pod in its own namespace.
    """
    return os.environ.get("POD_NAMESPACE") or DEFAULT_NAMESPACE


def _pools_from_env() -> list[WorkerPool]:
    """Reads cluster worker pool names from `EVALBENCH_WORKER_POOLS`."""
    raw = os.environ.get("EVALBENCH_WORKER_POOLS", "")
    names = [part.strip() for part in raw.split(",") if part.strip()]
    return [WorkerPool(name=name) for name in names]


def _max_concurrent_from_env() -> int:
    """Reads per-pool concurrency from `EVALBENCH_MAX_CONCURRENT_PER_POOL`."""
    raw = os.environ.get("EVALBENCH_MAX_CONCURRENT_PER_POOL")
    if raw is None or not raw.strip():
        return DEFAULT_MAX_CONCURRENT_PER_POOL
    return _parse_positive_int(raw, "EVALBENCH_MAX_CONCURRENT_PER_POOL")


def max_slot_wait_from_env(
    environ: Optional[dict] = None,
) -> Optional[float]:
    """Reads the optional slot wait timeout from `EVALBENCH_MAX_SLOT_WAIT_SECONDS`.

    Unset, empty, or whitespace-only returns `None` (wait indefinitely).
    Non-numeric, boolean, non-positive, NaN, or infinite values raise
    `ValueError`.
    """
    env = os.environ if environ is None else environ
    raw = env.get(MAX_SLOT_WAIT_ENV)
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float, str)):
        raise ValueError(
            f"{MAX_SLOT_WAIT_ENV} must be a positive finite number of "
            f"seconds, got {raw!r}."
        )
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        try:
            value = float(text)
        except ValueError as e:
            raise ValueError(
                f"{MAX_SLOT_WAIT_ENV} must be a positive finite number of "
                f"seconds, got {raw!r}."
            ) from e
    else:
        value = float(raw)
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"{MAX_SLOT_WAIT_ENV} must be a positive finite number of "
            f"seconds, got {raw!r}."
        )
    return value


def _parse_slot_wait_timeout(raw: Any) -> Optional[float]:
    """Parses local `containerization.slot_wait_timeout` into positive seconds."""
    try:
        value = parse_timeout_seconds(raw)
    except (TypeError, ValueError) as e:
        raise ValueError(
            f"containerization.slot_wait_timeout must be a positive finite "
            f"duration, got {raw!r}."
        ) from e
    if value is None:
        return None
    if not math.isfinite(value) or value <= 0:
        raise ValueError(
            f"containerization.slot_wait_timeout must be a positive finite "
            f"duration, got {raw!r}."
        )
    return value


def load_containerization_config(config: dict) -> ContainerizationConfig:
    """Reads `containerization:` out of a run config.

    Returns a disabled config when the block is absent or `false`, so callers
    can always check `.enabled` instead of branching on presence.
    """
    raw = (config or {}).get("containerization")
    if raw is None:
        return ContainerizationConfig(enabled=False)
    if isinstance(raw, bool):
        if not raw:
            return ContainerizationConfig(enabled=False)
        raw = {"enabled": True}
    elif not isinstance(raw, dict):
        raise ValueError(
            f"`containerization` must be a boolean or a mapping, got "
            f"{type(raw).__name__}"
        )

    enabled = raw.get("enabled", False)
    if not isinstance(enabled, bool):
        raise ValueError(
            f"`containerization.enabled` must be a boolean, got "
            f"{type(enabled).__name__}"
        )
    if not enabled:
        return ContainerizationConfig(enabled=False)

    if not is_containerization_allowed():
        logging.warning(
            "Containerized eval execution disabled by %s=%r; running "
            "in-process.",
            CONTAINERIZATION_ENABLED_ENV,
            os.environ.get(CONTAINERIZATION_ENABLED_ENV),
        )
        return ContainerizationConfig(enabled=False)

    backend = str(raw.get("backend", "gke")).lower()

    # Unset means SELF_IMAGE: the backend resolves the server's own image
    # digest, which also guarantees the case runner speaks the same spec
    # format as the orchestrator that built the spec.
    image = raw.get("image") or os.environ.get("EVALBENCH_CASE_IMAGE", "")

    raw_pools = raw.get("worker_pools")
    if raw_pools is not None:
        if not isinstance(raw_pools, list):
            raise ValueError(
                f"containerization.worker_pools must be a list, got "
                f"{type(raw_pools).__name__}"
            )
        pools = [WorkerPool.parse(p) for p in raw_pools]
    else:
        pools = _pools_from_env()
    if not pools:
        raise ValueError(
            "containerization is enabled but `worker_pools` is empty. "
            "Set EVALBENCH_WORKER_POOLS on the eval server deployment "
            "(for example, "
            "EVALBENCH_WORKER_POOLS=evalbench-worker-pool-1,"
            "evalbench-worker-pool-2); create pools with "
            "evalbench_service/k8s/worker_pools.sh."
        )
    duplicates = {n for n in [p.name for p in pools]
                  if [p.name for p in pools].count(n) > 1}
    if duplicates:
        source = (
            "containerization.worker_pools"
            if raw_pools is not None
            else "EVALBENCH_WORKER_POOLS"
        )
        raise ValueError(
            f"{source} has duplicate names: {sorted(duplicates)}")

    raw_max_conc = raw.get("max_concurrent_per_pool")
    if raw_max_conc is not None:
        max_concurrent_per_pool = _parse_positive_int(
            raw_max_conc, "containerization.max_concurrent_per_pool"
        )
    else:
        max_concurrent_per_pool = _max_concurrent_from_env()

    raw_slot_wait = raw.get("slot_wait_timeout")
    if raw_slot_wait is not None:
        slot_wait_timeout_seconds = _parse_slot_wait_timeout(raw_slot_wait)
        if slot_wait_timeout_seconds is None:
            slot_wait_timeout_seconds = max_slot_wait_from_env()
    else:
        slot_wait_timeout_seconds = max_slot_wait_from_env()

    raw_poll = float(raw.get("poll_interval_seconds", 5))
    poll_interval = clamp_poll_interval(raw_poll)
    if poll_interval != raw_poll:
        logging.warning(
            "containerization.poll_interval_seconds=%r is below the minimum "
            "%.1fs; clamping to %.1fs.",
            raw_poll, MIN_POLL_INTERVAL_SECONDS, poll_interval,
        )

    cfg = ContainerizationConfig(
        enabled=True,
        backend=backend,
        image=image,
        namespace=raw.get("namespace") or _default_namespace(),
        service_account=raw.get("service_account") or DEFAULT_SERVICE_ACCOUNT,
        worker_pools=pools,
        pool_selector_label=raw.get(
            "pool_selector_label") or DEFAULT_POOL_LABEL,
        max_concurrent_per_pool=max_concurrent_per_pool,
        resources=dict(raw.get("resources") or {}),
        env=dict(raw.get("env") or {}),
        inherit_env=[
            str(v) for v in (
                raw["inherit_env"] if "inherit_env" in raw
                else DEFAULT_INHERITED_ENV
            )
        ],
        secrets=[SecretMount.parse(s) for s in (raw.get("secrets") or [])],
        command=list(raw.get("command") or DEFAULT_CASE_COMMAND),
        image_pull_policy=raw.get("image_pull_policy") or None,
        poll_interval_seconds=poll_interval,
        ttl_seconds_after_finished=int(
            raw.get("ttl_seconds_after_finished", 900)),
        job_timeout_seconds=parse_timeout_seconds(raw.get("job_timeout")),
        slot_wait_timeout_seconds=slot_wait_timeout_seconds,
        taint_key=raw.get("taint_key", DEFAULT_TAINT_KEY),
        taint_value=raw.get("taint_value", DEFAULT_TAINT_VALUE),
        keep_failed_jobs=bool(raw.get("keep_failed_jobs", True)),
        automount_service_account_token=bool(
            raw.get("automount_service_account_token", False)),
        bind_to_server_pod=bool(raw.get("bind_to_server_pod", True)),
        image_pull_grace_seconds=float(raw.get(
            "image_pull_grace_seconds", DEFAULT_IMAGE_PULL_GRACE_SECONDS)),
        unschedulable_grace_seconds=float(raw.get(
            "unschedulable_grace_seconds",
            DEFAULT_UNSCHEDULABLE_GRACE_SECONDS)),
    )

    logging.info(
        "Containerized eval execution enabled: backend=%s image=%s pools=%s "
        "capacity=%d",
        cfg.backend, cfg.image or SELF_IMAGE, cfg.pool_names,
        cfg.total_capacity,
    )
    return cfg
