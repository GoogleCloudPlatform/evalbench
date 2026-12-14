"""Runs each agent eval case in its own container on a dedicated worker pool.

Drop-in alternative to `AgentEvaluator` with the same
`evaluate(dataset, job_id, run_time) -> (eval_outputs, scoring_results)`
contract. Instead of running every scenario as a subprocess inside the eval
server pod, it packages each scenario (or each trial when `num_trials > 1`) as
an `EvalCaseSpec`, dispatches it to a container on a worker pool (round-robin),
and collects the rows the container produced.

Only Claude Code is supported today: it is the generator whose sandbox
(a shared `fake_home`, `--fork-session` to keep concurrent scenarios from
colliding) benefits most from real per-case isolation.
"""

from typing import Any, Optional
import collections
import concurrent.futures
import copy
import datetime
import json
import logging
import os
import sys
import threading

from container.backend import (
    CaseResult,
    ContainerBackend,
    acquire_shared_backend,
    is_valid_gcs_uri,
    release_shared_backend,
)
from container.cancellation import cancellation_scope
from container.config import (
    ContainerizationConfig,
    WorkerPool,
    clamp_poll_interval,
    load_containerization_config,
)
from container.pool_router import (
    SlotWaitCancelled,
    SlotWaitTimedOut,
    WorkerPoolRouter,
    shared_slots,
)
from container.spec import EvalCaseSpec
from dataset.evalgeminicliinput import EvalGeminiCliRequest
from evaluator.agentevaluator import _check_num_trials
from util.config import get_eval_case_timeout, load_yaml_config
from util.context import rpc_id_var
from util.eval_executor import size_from_env
from util.sessionmgr import SESSION_RESOURCES_PATH, validate_session_id

SUPPORTED_GENERATORS = frozenset({"claude_code"})

# Process-wide pool for running cases once they hold a worker-pool slot.
# Because a case only enters this pool after acquiring a slot, no worker
# thread sits blocked in `router.acquire()`, and `ThreadPoolExecutor`'s
# on-demand thread creation keeps live threads bounded by active cluster
# slots (capped here so a misconfigured run cannot exhaust OS threads).
_DEFAULT_DISPATCH_THREADS = 512
_DISPATCH_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None
_DISPATCH_EXECUTOR_LOCK = threading.Lock()


def _get_dispatch_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _DISPATCH_EXECUTOR
    with _DISPATCH_EXECUTOR_LOCK:
        if _DISPATCH_EXECUTOR is None:
            size = size_from_env(
                "EVALBENCH_CONTAINER_DISPATCH_THREADS",
                _DEFAULT_DISPATCH_THREADS)
            _DISPATCH_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=size,
                thread_name_prefix="evalbench-container-case",
            )
        return _DISPATCH_EXECUTOR


def reset_dispatch_executor() -> None:
    """Shuts down and clears the shared dispatch executor. For tests."""
    global _DISPATCH_EXECUTOR
    with _DISPATCH_EXECUTOR_LOCK:
        executor = _DISPATCH_EXECUTOR
        _DISPATCH_EXECUTOR = None
    if executor is not None:
        executor.shutdown(wait=True)


class ContainerAgentEvaluator:
    """Fans eval cases out to one container each, across worker pools."""

    def __init__(
        self,
        config: dict,
        containerization: Optional[ContainerizationConfig] = None,
        backend: Optional[ContainerBackend] = None,
    ) -> None:
        self.config = config
        self.eval_case_timeout_seconds = get_eval_case_timeout(config)
        self.containerization = (
            containerization
            if containerization is not None
            else load_containerization_config(config)
        )
        if not self.containerization.enabled:
            raise ValueError(
                "ContainerAgentEvaluator requires `containerization.enabled: true`")

        self.generator_name = self._validate_generator(config)
        self.num_trials = _check_num_trials(
            config.get("num_trials", 1), "the run config")
        # Slots are process-wide: the server runs many eval sessions at once
        # and `max_concurrent_per_pool` has to bound the cluster, not just this
        # one session's view of it.
        self.router = WorkerPoolRouter(
            self.containerization,
            slots=shared_slots(self.containerization),
        )
        self._backend = backend
        self._owns_backend = backend is None
        self._lock = threading.Lock()
        # Reporting records the agent CLI version per run. The generator only
        # exists inside the case containers, so this is filled in from their
        # results by `evaluate`; it stays None if no case reported.
        self.agent_version: Optional[str] = None
        # Set if a case produced no result. Such a case has a row in the
        # results but no scores, so the summary does not show it; the job
        # stores the results of the other cases and still counts as failed.
        self.incomplete_reason: Optional[str] = None
        # The number of trials that each scenario id must run in. It is set
        # for a job with more than one trial, as in `AgentEvaluator`.
        self.expected_trials: dict[str, int] = {}

    @staticmethod
    def _validate_generator(config: dict) -> str:
        """Checks the model config names a supported generator.

        Reads the YAML rather than instantiating the generator: constructing
        `ClaudeCodeGenerator` sets up a sandbox home, copies credentials and
        starts MCP servers, all of which belong in the case container, not the
        orchestrator.
        """
        model_config_path = config.get("model_config")
        if not isinstance(model_config_path, str):
            raise ValueError(
                "Containerized agent evaluation requires `model_config` to be "
                "a path to a model YAML")
        model_config = load_yaml_config(model_config_path) or {}
        if model_config.get("generator_class"):
            # get_generator uses `generator_class` and ignores `generator`.
            raise ValueError(
                "Containerized eval execution does not support "
                f"`generator_class`, but {model_config_path} sets it."
            )
        generator = model_config.get("generator")
        if generator not in SUPPORTED_GENERATORS:
            raise ValueError(
                f"Containerized eval execution currently supports "
                f"{sorted(SUPPORTED_GENERATORS)}, but {model_config_path} uses "
                f"generator {generator!r}. Set `containerization.enabled: false` "
                f"to run it in-process."
            )
        return generator

    @property
    def backend(self) -> ContainerBackend:
        if self._backend is None:
            with self._lock:
                if self._backend is None:
                    self._backend = acquire_shared_backend(self.containerization)
        return self._backend

    # -- main entrypoint -------------------------------------------------

    def evaluate(
        self,
        dataset: list[EvalGeminiCliRequest],
        job_id: str,
        run_time: datetime.datetime,
    ) -> tuple[list, list]:
        raw_scenarios = self._expand_scenarios(dataset)
        if not raw_scenarios:
            logging.warning(
                "Containerized agent evaluation found no scenarios to run.")
            return [], []

        scenarios = self._expand_trials(raw_scenarios)
        specs = self._build_specs(scenarios, job_id, run_time)
        logging.info(
            "Dispatching %d eval case(s) to %d worker pool(s) %s "
            "(max %d concurrent)",
            len(specs), len(self.router.pools), self.containerization.pool_names,
            self.router.capacity,
        )

        eval_outputs: list[Any] = []
        scoring_results: list[Any] = []
        with cancellation_scope(self.config.get("session_id")) as cancelled:
            results = self._run_all(specs, cancelled)

        for spec, result in zip(specs, results):
            if result.agent_version and not self.agent_version:
                self.agent_version = result.agent_version
            if result.ok:
                artifact_uri = self._trusted_artifact_uri(spec, result)
                for row in result.agent_results:
                    # The sandbox path is inside the (now deleted) case pod.
                    # Left in place, the GCS artifact reporter would zip
                    # whatever sits at that path on *this* host instead.
                    if isinstance(row, dict):
                        row["fake_home"] = None
                        if artifact_uri:
                            row["artifact_uri"] = artifact_uri
                        else:
                            row.pop("artifact_uri", None)
                eval_outputs.extend(result.agent_results)
                scoring_results.extend(result.scoring_results)
            else:
                # A cancelled case is not a fault: its caller went away.
                log = (
                    logging.warning
                    if result.failure_category == "cancelled"
                    else logging.error
                )
                log("Eval case %s failed on worker pool %s: %s",
                    spec.case_id, result.pool, result.error)
                eval_outputs.append(
                    self._failure_row(spec, result, job_id))

        succeeded = sum(1 for r in results if r.ok)
        logging.info(
            "Containerized evaluation finished: %d/%d cases produced results",
            succeeded, len(results))
        self.incomplete_reason = self._incomplete_reason(specs, results)
        return eval_outputs, scoring_results

    @staticmethod
    def _incomplete_reason(
        specs: list[EvalCaseSpec], results: list[CaseResult]
    ) -> Optional[str]:
        """Says how many cases produced no result and why, or returns None."""
        failed = [(spec, r) for spec, r in zip(specs, results) if not r.ok]
        if not failed:
            return None
        # A case that reported its own error has no category.
        counts = collections.Counter(
            r.failure_category or "case error" for _, r in failed)
        breakdown = ", ".join(
            f"{category}: {count}" for category, count in sorted(counts.items()))
        first_spec, first = failed[0]
        first_line = next(
            (line for line in (first.error or "").splitlines() if line.strip()),
            "no error was reported")
        return (
            f"{len(failed)} of {len(results)} eval case(s) produced no result "
            f"({breakdown}). First: {first_spec.case_id}: {first_line[:300]}")

    @staticmethod
    def _cancelled_result(spec: EvalCaseSpec, error: str) -> CaseResult:
        return CaseResult(
            case_id=spec.case_id,
            error=error,
            failure_category="cancelled",
        )

    @classmethod
    def _cancelled_while_queued(cls, spec: EvalCaseSpec) -> CaseResult:
        return cls._cancelled_result(
            spec,
            "Cancelled: the eval RPC was cancelled while this case was "
            "queued for a worker-pool slot.",
        )

    def _run_all(
        self, specs: list[EvalCaseSpec], cancelled: threading.Event
    ) -> list[CaseResult]:
        """Runs every spec, returning results in the order the specs came in."""
        if cancelled.is_set():
            return [
                self._cancelled_result(
                    spec,
                    "Cancelled: the eval RPC was cancelled before this case "
                    "started.",
                )
                for spec in specs
            ]

        results: list[Optional[CaseResult]] = [None] * len(specs)
        try:
            # Verify this run's settings (service account, image, RBAC LIST)
            # once up front so a misconfigured run fails before creating Jobs.
            self.backend.prepare(self.containerization)
            if len(specs) == 1 or self.router.capacity == 1:
                # Avoid hopping onto a dispatch thread when at most one case
                # can run at a time (e.g. single-scenario RPC fan-out).
                # Apply slot_wait_timeout_seconds only to initial admission so
                # an admitted multi-case run never self-starves its remaining
                # cases.
                dispatched = 0
                for index, spec in enumerate(specs):
                    if cancelled.is_set():
                        results[index] = self._cancelled_while_queued(spec)
                        continue
                    wait_timeout = (
                        self.containerization.slot_wait_timeout_seconds
                        if dispatched == 0
                        else None
                    )
                    results[index] = self._run_one_safe(
                        spec, cancelled, timeout_seconds=wait_timeout
                    )
                    dispatched += 1
            else:
                self._run_many(specs, cancelled, results)
        finally:
            if self._owns_backend and self._backend is not None:
                # Refcounted: this only closes the client once no other eval
                # session is still using it.
                release_shared_backend(self._backend)
                self._backend = None
        # Keep positional alignment with `specs`; a slot can only still be None
        # if a future neither returned nor raised, which would otherwise shift
        # every later result onto the wrong spec.
        return [
            r or CaseResult(
                case_id=specs[i].case_id,
                error="No result recorded.",
                failure_category="infrastructure",
            )
            for i, r in enumerate(results)
        ]

    def _run_many(
        self,
        specs: list[EvalCaseSpec],
        cancelled: threading.Event,
        results: list[Optional[CaseResult]],
    ) -> None:
        """Dispatches cases onto the shared pool only after acquiring a slot."""
        executor = _get_dispatch_executor()
        futures: dict[concurrent.futures.Future, int] = {}
        try:
            for index, spec in enumerate(specs):
                if cancelled.is_set():
                    results[index] = self._cancelled_while_queued(spec)
                    continue
                # Enforce slot_wait_timeout_seconds only before the first case
                # is admitted. Once this run holds slots, remaining cases wait
                # behind earlier cases (bounded by RPC cancellation) rather
                # than self-starving on an idle cluster when len(specs) >
                # router.capacity.
                wait_timeout = (
                    self.containerization.slot_wait_timeout_seconds
                    if not futures
                    else None
                )
                try:
                    pool = self.router.acquire_slot(
                        cancelled,
                        timeout_seconds=wait_timeout,
                    )
                except SlotWaitCancelled:
                    results[index] = self._cancelled_while_queued(spec)
                    continue
                if cancelled.is_set():
                    self.router.release_slot(pool)
                    results[index] = self._cancelled_while_queued(spec)
                    continue
                try:
                    future = executor.submit(
                        self._run_in_slot_and_release, spec, pool, cancelled)
                except BaseException:
                    self.router.release_slot(pool)
                    raise
                futures[future] = index

            for future in concurrent.futures.as_completed(futures):
                index = futures[future]
                try:
                    results[index] = future.result()
                except Exception as e:
                    logging.exception(
                        "Dispatching eval case %s failed",
                        specs[index].case_id)
                    results[index] = CaseResult(
                        case_id=specs[index].case_id,
                        error=f"{type(e).__name__}: {e}",
                        failure_category="infrastructure",
                    )
        except SlotWaitTimedOut:
            raise
        except BaseException:
            # A Ctrl-C on a run from the command line lands here (while waiting
            # for a slot or collecting results). Cancel every in-flight case
            # and wait for cleanup to finish before releasing the backend.
            cancelled.set()
            if futures:
                concurrent.futures.wait(futures)
            raise

    def _run_one_safe(
        self,
        spec: EvalCaseSpec,
        cancelled: threading.Event,
        timeout_seconds: Optional[float] = None,
    ) -> CaseResult:
        try:
            return self._run_one(
                spec, cancelled, timeout_seconds=timeout_seconds
            )
        except SlotWaitTimedOut:
            raise
        except Exception as e:
            logging.exception(
                "Dispatching eval case %s failed", spec.case_id)
            return CaseResult(
                case_id=spec.case_id,
                error=f"{type(e).__name__}: {e}",
                failure_category="infrastructure",
            )

    def _run_one(
        self,
        spec: EvalCaseSpec,
        cancelled: Optional[threading.Event] = None,
        timeout_seconds: Optional[float] = None,
    ) -> CaseResult:
        """Places one case on a pool, waits for it, and cleans up after it."""
        if cancelled is not None and cancelled.is_set():
            return self._cancelled_while_queued(spec)
        try:
            with self.router.acquire(
                cancelled,
                timeout_seconds=timeout_seconds,
            ) as pool:
                if cancelled is not None and cancelled.is_set():
                    raise SlotWaitCancelled()
                return self._run_spec_on_pool(spec, pool, cancelled)
        except SlotWaitCancelled:
            return self._cancelled_while_queued(spec)

    def _run_in_slot_and_release(
        self,
        spec: EvalCaseSpec,
        pool: WorkerPool,
        cancelled: Optional[threading.Event],
    ) -> CaseResult:
        """Runs a case in a slot the caller acquired, then releases the slot."""
        try:
            if cancelled is not None and cancelled.is_set():
                return self._cancelled_while_queued(spec)
            return self._run_spec_on_pool(spec, pool, cancelled)
        finally:
            self.router.release_slot(pool)

    def _run_spec_on_pool(
        self,
        spec: EvalCaseSpec,
        pool: WorkerPool,
        cancelled: Optional[threading.Event],
    ) -> CaseResult:
        case_timeout = self._case_timeout(spec.scenario)
        deadline = self.containerization.deadline_seconds(case_timeout)
        poll_interval = clamp_poll_interval(
            self.containerization.poll_interval_seconds)

        handle = self.backend.submit(
            spec, pool, deadline, config=self.containerization)
        try:
            # Give the backend a slightly longer client-side budget than
            # the Job deadline so a Job that Kubernetes is about to kill
            # gets reported by its own status rather than as a client
            # timeout, which carries no pod detail.
            result = self.backend.wait(
                handle,
                timeout_seconds=deadline + poll_interval * 2,
                cancel_event=cancelled,
            )
        except Exception as e:
            logging.exception(
                "Waiting on container for case %s failed", spec.case_id)
            # It may well still be running; make cleanup stop it.
            handle.abandoned = True
            result = CaseResult(
                case_id=spec.case_id,
                error=f"{type(e).__name__}: {e}",
                pool=pool.name,
                container_ref=handle.name,
                failure_category="infrastructure",
            )
        except BaseException:
            # Ctrl-C on a single-case CLI run interrupts `wait` directly on
            # the main thread; stop the running Job before propagating.
            handle.abandoned = True
            if cancelled is not None:
                cancelled.set()
            try:
                self.backend.cleanup(handle, succeeded=False)
            except Exception:
                logging.warning(
                    "Failed to clean up container for case %s",
                    spec.case_id, exc_info=True)
            raise

        # Defense in depth: a container that exited ok with zero rows still
        # failed to evaluate the scenario; turn it into an error before
        # cleanup so failed-job retention applies and the case never drops.
        if result.ok and not result.agent_results:
            result = CaseResult(
                case_id=spec.case_id,
                error=(
                    f"Case {spec.case_id} finished without producing any "
                    f"result rows."
                ),
                pool=result.pool or pool.name,
                container_ref=result.container_ref or handle.name,
                logs=result.logs,
                agent_version=result.agent_version,
                failure_category="infrastructure",
                artifact_uri=result.artifact_uri,
            )

        try:
            self.backend.cleanup(handle, succeeded=result.ok)
        except Exception:
            logging.warning(
                "Failed to clean up container for case %s",
                spec.case_id, exc_info=True)
        return result

    def _case_timeout(self, scenario: dict) -> Optional[float]:
        scenario_timeout = get_eval_case_timeout(scenario)
        return (
            scenario_timeout
            if scenario_timeout is not None
            else self.eval_case_timeout_seconds
        )

    # -- spec construction -----------------------------------------------

    @staticmethod
    def _expand_scenarios(dataset: list[EvalGeminiCliRequest]) -> list[dict]:
        """Flattens dataset items into one scenario per eval case.

        The agent dataset loader packs an entire evalset into a single request
        whose payload holds every scenario, which is why the in-process path
        runs them sequentially inside one work item. Containerized execution
        splits them back apart so each gets its own container.
        """
        scenarios: list[dict] = []
        for item in dataset:
            payload = item.payload
            if isinstance(payload, str):
                try:
                    payload = json.loads(payload)
                except json.JSONDecodeError:
                    logging.error(
                        "Skipping dataset item %s: payload is not valid JSON",
                        getattr(item, "id", "?"))
                    continue
            if not isinstance(payload, dict):
                logging.error(
                    "Skipping dataset item %s: payload is %s, expected an object",
                    getattr(item, "id", "?"), type(payload).__name__)
                continue
            if "scenarios" in payload:
                scenarios.extend(payload.get("scenarios") or [])
            else:
                scenarios.append(payload)
        return scenarios

    def _expand_trials(self, scenarios: list[dict]) -> list[dict]:
        """Expands each scenario into one case per trial when `num_trials > 1`.

        Matches `AgentEvaluator._trial_item`: scenario ids become
        `<id>_trial_<k>`, `prompt_id` and `trial_index` are attached for
        `run_stats.csv`, and `expected_trials` records the planned count per
        original scenario id. Scenario `num_trials` values are validated even
        when the run uses a single trial.

        One difference: each trial is its own case, so the trials of a
        scenario run at the same time. `AgentEvaluator` runs them one after
        another. Each case has its own process, so `shared_sub_goals` is not
        set.
        """
        trials_of_scenarios = [
            _check_num_trials(
                scenario.get("num_trials", self.num_trials),
                f"scenario {scenario.get('id')}",
            )
            for scenario in scenarios
        ]
        if self.num_trials == 1:
            self.expected_trials = {}
            return scenarios

        logging.warning(
            "The trials of a scenario run at the same time, each in its own "
            "container, and cloud resources are not reset between them. Set "
            "num_trials: 1 on scenarios that create or change them.")
        expected: dict[str, int] = {}
        expanded: list[dict] = []
        for scenario, scenario_trials in zip(scenarios, trials_of_scenarios):
            raw_id = scenario.get("id")
            orig_id = str(raw_id) if raw_id not in (None, "") else "case"
            if scenario_trials > self.num_trials:
                logging.warning(
                    "Scenario %s sets num_trials=%s, above the run value %s. "
                    "Using %s.",
                    orig_id, scenario_trials, self.num_trials, self.num_trials)
            planned = min(scenario_trials, self.num_trials)
            expected[orig_id] = planned
            for trial_index in range(planned):
                trial = copy.deepcopy(scenario)
                trial["prompt_id"] = orig_id
                trial["trial_index"] = trial_index
                trial["id"] = f"{orig_id}_trial_{trial_index}"
                trial.pop("num_trials", None)
                expanded.append(trial)
        self.expected_trials = expected
        return expanded

    def _build_specs(
        self,
        scenarios: list[dict],
        job_id: str,
        run_time: datetime.datetime,
    ) -> list[EvalCaseSpec]:
        session_dir = self._session_dir()
        run_time_iso = run_time.isoformat()
        return [
            EvalCaseSpec.build(
                scenario=scenario,
                config=self.config,
                job_id=job_id,
                run_time_iso=run_time_iso,
                session_dir=session_dir,
            )
            for scenario in scenarios
        ]

    def _session_dir(self) -> Optional[str]:
        """Where this run's `env_files/` live, mirroring the CLI generators.

        Under the gRPC server each session gets `<SESSION_RESOURCES_PATH>/<id>`;
        a local run keeps them next to the sandbox home in `.venv`.
        """
        if sys.argv and sys.argv[0].endswith("eval_server.py"):
            session_id = (
                self.config.get("session_id") or rpc_id_var.get() or "default"
            )
            validate_session_id(session_id)
            return os.path.join(SESSION_RESOURCES_PATH, session_id)
        local = os.path.abspath(".venv")
        return local if os.path.isdir(local) else None

    def _expected_artifact_uri(self, spec: EvalCaseSpec) -> Optional[str]:
        reporting = (
            self.config.get("reporting")
            if isinstance(self.config, dict)
            else None
        )
        gcs = (
            reporting.get("gcs_artifacts")
            if isinstance(reporting, dict)
            else None
        )
        if not isinstance(gcs, dict) or gcs.get("delegated", False):
            return None
        bucket = gcs.get("bucket")
        if not isinstance(bucket, str) or not bucket.strip():
            return None
        from reporting.gcs_artifact import (
            DEFAULT_PATH_PREFIX,
            artifact_blob_name,
        )

        blob_name = artifact_blob_name(
            gcs.get("path_prefix") or DEFAULT_PATH_PREFIX,
            spec.job_id,
            str(spec.case_id),
        )
        return f"gs://{bucket.strip()}/{blob_name}"

    def _trusted_artifact_uri(
        self, spec: EvalCaseSpec, result: CaseResult
    ) -> Optional[str]:
        """Validates `result.artifact_uri` against this case's expected GCS URI."""
        uri = result.artifact_uri
        if not uri:
            return None
        if not is_valid_gcs_uri(uri):
            logging.warning(
                "Ignoring invalid artifact_uri %r for case %s",
                uri, spec.case_id)
            return None
        expected_uri = self._expected_artifact_uri(spec)
        if not expected_uri:
            logging.warning(
                "Ignoring unexpected artifact_uri %r for case %s: "
                "gcs_artifacts is not enabled",
                uri, spec.case_id)
            return None
        if uri != expected_uri:
            logging.warning(
                "Ignoring artifact_uri %r for case %s: expected %r",
                uri, spec.case_id, expected_uri)
            return None
        return uri

    # -- failure reporting -----------------------------------------------

    def _failure_row(
        self, spec: EvalCaseSpec, result: CaseResult, job_id: str
    ) -> dict:
        """An eval_output row for a case whose container never reported.

        Shaped like `AgentEvaluator._finalize_scenario`'s output so a
        dispatch-level failure shows up as a failed case in reporting instead
        of vanishing from the results.
        """
        scenario = spec.scenario
        row = {
            "eval_id": scenario.get("id"),
            "stdout": "",
            "stderr": result.error or "Container produced no result.",
            "returncode": 1,
            "timed_out": result.timed_out,
            "prompt_generator_error": None,
            "generated_error": result.error,
            "sql_generator_error": None,
            "golden_error": None,
            "generated_sql": "skipped",
            "prompt": scenario.get("starting_prompt", ""),
            "conversation_history": json.dumps([], indent=2),
            "scenario": scenario,
            "accumulated_tools": [],
            "accumulated_skills": [],
            "job_id": job_id,
            "metadata": {
                "dialects": self.config.get("dialects", []),
                "database": self.config.get("database", "unknown"),
                "scorers": self.config.get("scorers", {}),
            },
            "fake_home": None,
            "worker_pool": result.pool,
            "container_ref": result.container_ref,
            "failure_category": result.failure_category,
        }
        artifact_uri = self._trusted_artifact_uri(spec, result)
        if artifact_uri:
            row["artifact_uri"] = artifact_uri
        if "trial_index" in scenario:
            row["prompt_id"] = scenario["prompt_id"]
            row["trial_index"] = scenario["trial_index"]
        return row
