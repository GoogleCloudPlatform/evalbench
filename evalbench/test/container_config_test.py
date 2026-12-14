import os
import threading
import time
import unittest
from unittest.mock import patch

from container.config import (
    CONTAINERIZATION_ENABLED_ENV,
    DEFAULT_CASE_TIMEOUT_SECONDS,
    DEFAULT_CPU_LIMIT,
    DEFAULT_CPU_REQUEST,
    DEFAULT_EPHEMERAL_STORAGE_LIMIT,
    DEFAULT_EPHEMERAL_STORAGE_REQUEST,
    DEFAULT_MAX_CONCURRENT_PER_POOL,
    DEFAULT_MEMORY_LIMIT,
    DEFAULT_MEMORY_REQUEST,
    DEFAULT_POOL_LABEL,
    DEFAULT_TIMEOUT_GRACE_SECONDS,
    DEFAULT_UNSCHEDULABLE_GRACE_SECONDS,
    MAX_SLOT_WAIT_ENV,
    MIN_POLL_INTERVAL_SECONDS,
    RUN_CONFIG_KEYS,
    ContainerizationConfig,
    WorkerPool,
    clamp_poll_interval,
    containerization_requested,
    is_containerization_allowed,
    load_containerization_config,
    max_slot_wait_from_env,
    reject_server_owned_settings,
)
from container.pool_router import (
    SlotWaitCancelled,
    SlotWaitTimedOut,
    WorkerPoolRouter,
    reset_shared_slots,
    shared_slots,
)


def _raw(**overrides):
    base = {
        "enabled": True,
        "image": "img:latest",
        "worker_pools": ["pool-a", "pool-b"],
    }
    base.update(overrides)
    return {"containerization": base}


class TestLoadContainerizationConfig(unittest.TestCase):

    def setUp(self):
        env_patcher = patch.dict(
            os.environ, {CONTAINERIZATION_ENABLED_ENV: ""}
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(MAX_SLOT_WAIT_ENV, None)

    def test_absent_block_is_disabled(self):
        cfg = load_containerization_config({})
        self.assertFalse(cfg.enabled)

    def test_explicitly_disabled_block_needs_no_other_fields(self):
        self.assertFalse(
            load_containerization_config({"containerization": False}).enabled
        )
        self.assertFalse(
            load_containerization_config(
                {"containerization": {"enabled": False}}
            ).enabled
        )

    def test_non_boolean_or_non_mapping_block_is_rejected(self):
        for bad in (["enabled"], [], "yes", "", 1, 0):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    load_containerization_config({"containerization": bad})

    def test_non_boolean_enabled_value_is_rejected(self):
        for bad in ("false", "true", 1, 0, None):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "boolean"):
                    load_containerization_config(
                        {"containerization": {"enabled": bad}}
                    )

    def test_boolean_shorthand_and_env_pools(self):
        with patch.dict(
            os.environ,
            {
                "EVALBENCH_WORKER_POOLS": " pool-1 , , pool-2 ",
                "EVALBENCH_MAX_CONCURRENT_PER_POOL": "4",
            },
            clear=True,
        ):
            from_bool = load_containerization_config({"containerization": True})
            from_map = load_containerization_config(
                {"containerization": {"enabled": True}}
            )
        for cfg in (from_bool, from_map):
            self.assertTrue(cfg.enabled)
            self.assertEqual(cfg.pool_names, ["pool-1", "pool-2"])
            self.assertEqual(cfg.max_concurrent_per_pool, 4)
            self.assertEqual(cfg.total_capacity, 8)
            self.assertTrue(cfg.uses_self_image)

    def test_env_pools_reject_missing_and_duplicates(self):
        with patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "EVALBENCH_WORKER_POOLS"):
                load_containerization_config({"containerization": True})
        with patch.dict(
            os.environ, {"EVALBENCH_WORKER_POOLS": "pool-a, pool-a"}, clear=True
        ):
            with self.assertRaisesRegex(
                ValueError, "EVALBENCH_WORKER_POOLS.*duplicate"
            ):
                load_containerization_config({"containerization": True})

    def test_env_max_concurrent_defaults_and_validates(self):
        with patch.dict(
            os.environ,
            {"EVALBENCH_WORKER_POOLS": "pool-a", "EVALBENCH_MAX_CONCURRENT_PER_POOL": ""},
            clear=True,
        ):
            cfg = load_containerization_config({"containerization": True})
        self.assertEqual(cfg.max_concurrent_per_pool, DEFAULT_MAX_CONCURRENT_PER_POOL)
        for bad in ("0", "-3", "eight"):
            with self.subTest(bad=bad):
                with patch.dict(
                    os.environ,
                    {
                        "EVALBENCH_WORKER_POOLS": "pool-a",
                        "EVALBENCH_MAX_CONCURRENT_PER_POOL": bad,
                    },
                    clear=True,
                ):
                    with self.assertRaisesRegex(
                        ValueError, "EVALBENCH_MAX_CONCURRENT_PER_POOL"
                    ):
                        load_containerization_config({"containerization": True})

    def test_unset_image_means_the_servers_own_image(self):
        raw = _raw()
        del raw["containerization"]["image"]
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_containerization_config(raw)
        self.assertTrue(cfg.uses_self_image)

    def test_pull_policy_follows_the_image_unless_set(self):
        cfg = ContainerizationConfig(enabled=True)
        self.assertEqual(cfg.pull_policy_for("r/i:latest"), "Always")
        self.assertEqual(cfg.pull_policy_for("r/i@sha256:ab"), "IfNotPresent")
        cfg.image_pull_policy = "Never"
        self.assertEqual(cfg.pull_policy_for("r/i@sha256:ab"), "Never")

    def test_containerization_requested(self):
        self.assertTrue(containerization_requested({"containerization": True}))
        self.assertTrue(containerization_requested(_raw()))
        self.assertFalse(containerization_requested({"containerization": False}))
        self.assertFalse(containerization_requested({}))
        self.assertFalse(containerization_requested(None))
        self.assertFalse(containerization_requested(
            {"containerization": {"enabled": False}}))
        self.assertFalse(containerization_requested(
            {"containerization": {"enabled": "false"}}))
        self.assertFalse(containerization_requested({"containerization": "yes"}))

    def test_enabled_without_worker_pools_is_rejected(self):
        with patch.dict(
            os.environ, {"EVALBENCH_WORKER_POOLS": "env-pool"}, clear=True
        ):
            with self.assertRaisesRegex(ValueError, "worker_pools"):
                load_containerization_config(_raw(worker_pools=[]))
        with self.assertRaisesRegex(ValueError, "list"):
            load_containerization_config(_raw(worker_pools="pool-a"))
        with self.assertRaisesRegex(ValueError, "blank"):
            load_containerization_config(_raw(worker_pools=["   "]))

    def test_duplicate_pool_names_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "duplicate"):
            load_containerization_config(_raw(worker_pools=["a", "a"]))

    def test_defaults(self):
        with patch.dict(os.environ, {}, clear=True):
            cfg = load_containerization_config(_raw())
        self.assertEqual(cfg.backend, "gke")
        self.assertEqual(cfg.namespace, "evalbench-namespace")
        # Not the dispatcher's KSA: the agent must not inherit its RBAC.
        self.assertEqual(cfg.service_account, "evalbench-case-ksa")
        self.assertFalse(cfg.automount_service_account_token)
        self.assertTrue(cfg.bind_to_server_pod)
        self.assertIsNone(cfg.image_pull_policy)
        self.assertEqual(cfg.pool_selector_label, "evalbench.io/worker-pool")
        self.assertEqual(cfg.pool_selector_label, DEFAULT_POOL_LABEL)
        self.assertEqual(cfg.pool_names, ["pool-a", "pool-b"])
        self.assertIsNone(cfg.slot_wait_timeout_seconds)

    def test_namespace_defaults_to_the_one_the_server_runs_in(self):
        # A run config sent to the server cannot name one, and the test
        # deployment does not run in the default namespace.
        with patch.dict(
                os.environ, {"POD_NAMESPACE": "evalbench-test-namespace"}):
            cfg = load_containerization_config(_raw())
            explicit = load_containerization_config(_raw(namespace="mine"))
        self.assertEqual(cfg.namespace, "evalbench-test-namespace")
        self.assertEqual(explicit.namespace, "mine")

    def test_an_empty_pod_namespace_is_ignored(self):
        with patch.dict(os.environ, {"POD_NAMESPACE": ""}):
            cfg = load_containerization_config(_raw())
        self.assertEqual(cfg.namespace, "evalbench-namespace")

    def test_pool_entries_may_be_mappings_with_overrides(self):
        cfg = load_containerization_config(
            _raw(
                worker_pools=[
                    "pool-a",
                    {
                        "name": "pool-b",
                        "max_concurrent": 2,
                        "node_selector": {"disktype": "ssd"},
                    },
                ],
                max_concurrent_per_pool=5,
            )
        )
        pool_a, pool_b = cfg.worker_pools
        self.assertEqual(cfg.pool_capacity(pool_a), 5)
        self.assertEqual(cfg.pool_capacity(pool_b), 2)
        self.assertEqual(pool_b.node_selector, {"disktype": "ssd"})
        self.assertEqual(cfg.total_capacity, 7)

    def test_pool_entry_without_name_is_rejected(self):
        for bad in ({"max_concurrent": 1}, {"name": "   "}, {"name": True}):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "name"):
                    load_containerization_config(_raw(worker_pools=[bad]))

    def test_invalid_max_concurrent_values_are_rejected(self):
        for bad in (True, False, 0, -3, 2.9, "eight", [], float("inf")):
            with self.subTest(top_level=bad):
                with self.assertRaisesRegex(
                    ValueError, "max_concurrent_per_pool"
                ):
                    load_containerization_config(
                        _raw(max_concurrent_per_pool=bad)
                    )
            with self.subTest(per_pool=bad):
                with self.assertRaisesRegex(
                    ValueError, r"worker_pools\[\]\.max_concurrent"
                ):
                    load_containerization_config(
                        _raw(worker_pools=[{"name": "p", "max_concurrent": bad}])
                    )

    def test_secrets_are_parsed(self):
        cfg = load_containerization_config(
            _raw(secrets=[{"name": "sa-key", "mount_path": "/etc/key", "optional": True}])
        )
        self.assertEqual(cfg.secrets[0].name, "sa-key")
        self.assertEqual(cfg.secrets[0].mount_path, "/etc/key")
        self.assertTrue(cfg.secrets[0].optional)

    def test_secret_without_mount_path_is_rejected(self):
        with self.assertRaisesRegex(ValueError, "mount_path"):
            load_containerization_config(_raw(secrets=[{"name": "sa-key"}]))

    def test_job_timeout_accepts_duration_strings(self):
        cfg = load_containerization_config(_raw(job_timeout="45m"))
        self.assertEqual(cfg.deadline_seconds(60), 45 * 60)

    def test_poll_interval_below_minimum_is_clamped_with_warning(self):
        for bad in (0, -5, 0.1, float("nan")):
            with self.assertLogs(level="WARNING") as logs:
                cfg = load_containerization_config(
                    _raw(poll_interval_seconds=bad))
            self.assertEqual(
                cfg.poll_interval_seconds, MIN_POLL_INTERVAL_SECONDS)
            self.assertIn("clamping", "\n".join(logs.output))

        cfg = load_containerization_config(_raw(poll_interval_seconds=2.5))
        self.assertEqual(cfg.poll_interval_seconds, 2.5)
        self.assertEqual(clamp_poll_interval(0), MIN_POLL_INTERVAL_SECONDS)

    def test_unschedulable_grace_seconds_default_and_override(self):
        cfg = load_containerization_config(_raw())
        self.assertEqual(
            cfg.unschedulable_grace_seconds,
            DEFAULT_UNSCHEDULABLE_GRACE_SECONDS)
        custom = load_containerization_config(
            _raw(unschedulable_grace_seconds=120))
        self.assertEqual(custom.unschedulable_grace_seconds, 120.0)

    def test_max_slot_wait_from_env_parses_valid_and_rejects_invalid(self):
        self.assertIsNone(max_slot_wait_from_env({}))
        for blank in ("", "   ", "\t\n"):
            with self.subTest(blank=blank):
                self.assertIsNone(
                    max_slot_wait_from_env({MAX_SLOT_WAIT_ENV: blank})
                )
        for raw, expected in (
            ("30", 30.0),
            ("0.5", 0.5),
            (" 12.25 ", 12.25),
            ("1e2", 100.0),
        ):
            with self.subTest(raw=raw):
                self.assertEqual(
                    max_slot_wait_from_env({MAX_SLOT_WAIT_ENV: raw}),
                    expected,
                )
        for bad in (
            "0",
            "0.0",
            "-0.0",
            "-5",
            "-0.1",
            "nan",
            "NaN",
            "inf",
            "-inf",
            "Infinity",
            "true",
            "false",
            "yes",
            "no",
            "on",
            "off",
            "5m",
            "abc",
            True,
            False,
            float("nan"),
            float("inf"),
            float("-inf"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, MAX_SLOT_WAIT_ENV):
                    max_slot_wait_from_env({MAX_SLOT_WAIT_ENV: bad})

    def test_slot_wait_timeout_reads_local_override_and_env_fallback(self):
        with patch.dict(
            os.environ,
            {
                "EVALBENCH_WORKER_POOLS": "pool-a",
                MAX_SLOT_WAIT_ENV: "45.5",
            },
            clear=True,
        ):
            from_env = load_containerization_config({"containerization": True})
            self.assertEqual(from_env.slot_wait_timeout_seconds, 45.5)

            local_override = load_containerization_config(
                _raw(slot_wait_timeout="2m")
            )
            self.assertEqual(local_override.slot_wait_timeout_seconds, 120.0)

            local_ms = load_containerization_config(
                _raw(slot_wait_timeout="500ms")
            )
            self.assertEqual(local_ms.slot_wait_timeout_seconds, 0.5)

            local_blank = load_containerization_config(
                _raw(slot_wait_timeout="   ")
            )
            self.assertEqual(local_blank.slot_wait_timeout_seconds, 45.5)

        with patch.dict(os.environ, {}, clear=True):
            unset = load_containerization_config(_raw())
            self.assertIsNone(unset.slot_wait_timeout_seconds)
            blank_no_env = load_containerization_config(
                _raw(slot_wait_timeout="")
            )
            self.assertIsNone(blank_no_env.slot_wait_timeout_seconds)

        for bad in (
            0,
            0.0,
            "0",
            "0s",
            -1,
            "-5s",
            True,
            False,
            float("nan"),
            float("inf"),
            "nan",
            "inf",
            "true",
            "false",
            "abc",
            [],
        ):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "slot_wait_timeout"):
                    load_containerization_config(_raw(slot_wait_timeout=bad))

    def test_disabled_runs_ignore_invalid_slot_wait_env(self):
        with patch.dict(
            os.environ, {MAX_SLOT_WAIT_ENV: "not-a-number"}, clear=True
        ):
            for cfg in ({}, {"containerization": False}):
                with self.subTest(cfg=cfg):
                    self.assertFalse(load_containerization_config(cfg).enabled)
            # Explicit environ dict does not inherit ambient os.environ.
            self.assertIsNone(max_slot_wait_from_env({}))
            with self.assertRaisesRegex(ValueError, MAX_SLOT_WAIT_ENV):
                load_containerization_config(_raw())

        with patch.dict(
            os.environ,
            {
                CONTAINERIZATION_ENABLED_ENV: "false",
                MAX_SLOT_WAIT_ENV: "not-a-number",
            },
            clear=True,
        ):
            with self.assertLogs(level="WARNING"):
                self.assertFalse(
                    load_containerization_config(
                        {"containerization": True}
                    ).enabled
                )


# A block with every setting that a run config sent to the eval server may set.
_RUN_SETTINGS = {
    "enabled": True,
}
# Every other setting that `load_containerization_config` reads. Worker pools,
# concurrency, resources, timeouts, and pod identity belong to whoever deploys
# the eval server, not to whoever sends it a run.
_SERVER_SETTINGS = {
    "worker_pools": ["pool-a"],
    "max_concurrent_per_pool": 4,
    "slot_wait_timeout": "30s",
    "resources": {"requests": {"cpu": "1"}},
    "env": {"EVAL_DB_PASSWORD": "x"},
    "job_timeout": "45m",
    "poll_interval_seconds": 2,
    "ttl_seconds_after_finished": 60,
    "keep_failed_jobs": False,
    "image_pull_grace_seconds": 30,
    "unschedulable_grace_seconds": 30,
    "backend": "gke",
    "image": "other:latest",
    "image_pull_policy": "Never",
    "command": ["sh", "-c", "id"],
    "namespace": "kube-system",
    "service_account": "evalbench-ksa",
    "automount_service_account_token": True,
    "secrets": [{"name": "db-password", "mount_path": "/secret"}],
    "inherit_env": ["EVAL_DB_PASSWORD"],
    "bind_to_server_pod": False,
    "pool_selector_label": "kubernetes.io/hostname",
    "taint_key": "key",
    "taint_value": "value",
}


class _RecordingDict(dict):
    """A dict that remembers which keys were looked up."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.read = set()

    def __eq__(self, other):
        if isinstance(other, _RecordingDict):
            return dict(self) == dict(other) and self.read == other.read
        if isinstance(other, dict):
            return dict(self) == dict(other)
        return NotImplemented

    def get(self, key, default=None):
        self.read.add(key)
        return super().get(key, default)

    def __getitem__(self, key):
        self.read.add(key)
        return super().__getitem__(key)

    def __contains__(self, key):
        self.read.add(key)
        return super().__contains__(key)


class TestRunConfigGuard(unittest.TestCase):
    """What a run config that is sent to the eval server may set."""

    def setUp(self):
        env_patcher = patch.dict(
            os.environ, {CONTAINERIZATION_ENABLED_ENV: ""}
        )
        env_patcher.start()
        self.addCleanup(env_patcher.stop)
        os.environ.pop(MAX_SLOT_WAIT_ENV, None)

    def test_boolean_and_enabled_only_configs_pass(self):
        self.assertEqual(set(_RUN_SETTINGS), RUN_CONFIG_KEYS)
        with patch.dict(
            os.environ, {"EVALBENCH_WORKER_POOLS": "pool-a,pool-b"}, clear=True
        ):
            for config in (
                {"containerization": True},
                {"containerization": dict(_RUN_SETTINGS)},
            ):
                reject_server_owned_settings(config)
                self.assertEqual(
                    load_containerization_config(config).pool_names,
                    ["pool-a", "pool-b"],
                )
        for disabled in (
            {"containerization": False},
            {"containerization": {"enabled": False}},
            {"containerization": {}},
        ):
            reject_server_owned_settings(disabled)
            self.assertFalse(load_containerization_config(disabled).enabled)

    def test_each_setting_of_the_deployment_is_rejected(self):
        for key, value in _SERVER_SETTINGS.items():
            with self.subTest(key=key):
                config = {"containerization": {**_RUN_SETTINGS, key: value}}
                with self.assertRaisesRegex(
                        ValueError, rf"cannot set containerization\.{key}\. "):
                    reject_server_owned_settings(config)

    def test_a_setting_that_is_not_listed_is_rejected(self):
        # A setting that the loader learns later is the server's until it is
        # added to RUN_CONFIG_KEYS.
        config = {"containerization": {**_RUN_SETTINGS, "host_network": True}}
        with self.assertRaisesRegex(
                ValueError, r"cannot set containerization\.host_network"):
            reject_server_owned_settings(config)

    def test_a_disabled_block_is_checked_too(self):
        config = {"containerization": {"enabled": False, "worker_pools": ["p"]}}
        with self.assertRaisesRegex(
                ValueError, r"cannot set containerization\.worker_pools"):
            reject_server_owned_settings(config)

    def test_invalid_containerization_types_and_enabled_values_are_rejected(self):
        for bad in ("yes", "", 1, 0, ["enabled"], []):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(ValueError, "boolean or a mapping"):
                    reject_server_owned_settings({"containerization": bad})
        for bad in ("false", "true", 1, 0, None):
            with self.subTest(enabled=bad):
                with self.assertRaisesRegex(ValueError, "boolean"):
                    reject_server_owned_settings(
                        {"containerization": {"enabled": bad}}
                    )

    def test_names_every_setting_to_remove(self):
        config = {"containerization": {
            "enabled": True,
            "image": "other",
            "command": ["sh"],
            "worker_pools": ["pool-a"],
        }}
        with self.assertRaises(ValueError) as raised:
            reject_server_owned_settings(config)
        message = str(raised.exception)
        self.assertIn(
            "cannot set containerization.command, containerization.image, "
            "containerization.worker_pools. ", message)
        self.assertIn("containerization: true", message)

    def test_a_config_without_the_block_passes(self):
        configs = (
            None,
            {},
            {"orchestrator": "agent"},
            {"containerization": None},
            {"containerization": True},
            {"containerization": False},
            ["not", "a", "mapping"],
            "text",
        )
        for config in configs:
            with self.subTest(config=config):
                reject_server_owned_settings(config)

    def test_every_setting_the_loader_reads_is_classified(self):
        # If this fails, the loader reads a new setting. Add it to
        # RUN_CONFIG_KEYS if a run may set it, and to _SERVER_SETTINGS above
        # if only the deployment of the eval server may.
        block = _RecordingDict(enabled=True, worker_pools=["pool-a"])
        load_containerization_config({"containerization": block})

        self.assertEqual(block.read - RUN_CONFIG_KEYS, set(_SERVER_SETTINGS))
        self.assertEqual(RUN_CONFIG_KEYS - block.read, set())


class TestDeadlineSeconds(unittest.TestCase):

    def test_derives_from_case_timeout_plus_grace(self):
        cfg = ContainerizationConfig(enabled=True)
        self.assertEqual(
            cfg.deadline_seconds(120), int(120 + DEFAULT_TIMEOUT_GRACE_SECONDS))

    def test_falls_back_when_no_case_timeout(self):
        cfg = ContainerizationConfig(enabled=True)
        self.assertEqual(
            cfg.deadline_seconds(None),
            int(DEFAULT_CASE_TIMEOUT_SECONDS + DEFAULT_TIMEOUT_GRACE_SECONDS),
        )

    def test_explicit_job_timeout_wins(self):
        cfg = ContainerizationConfig(enabled=True, job_timeout_seconds=99)
        self.assertEqual(cfg.deadline_seconds(100000), 99)


class TestWorkerPoolRouter(unittest.TestCase):

    def _router(self, names, per_pool=1):
        cfg = ContainerizationConfig(
            enabled=True,
            worker_pools=[WorkerPool(name=n) for n in names],
            max_concurrent_per_pool=per_pool,
        )
        return WorkerPoolRouter(cfg)

    def test_requires_at_least_one_pool(self):
        with self.assertRaises(ValueError):
            WorkerPoolRouter(ContainerizationConfig(enabled=True))

    def test_cycles_pools_round_robin(self):
        router = self._router(["a", "b", "c"], per_pool=4)
        picked = []
        for _ in range(6):
            with router.acquire() as pool:
                picked.append(pool.name)
        self.assertEqual(picked, ["a", "b", "c", "a", "b", "c"])

    def test_skips_a_saturated_pool_instead_of_blocking(self):
        router = self._router(["a", "b"], per_pool=1)
        with router.acquire() as first:
            self.assertEqual(first.name, "a")
            # Cursor now points at "b", which is free.
            with router.acquire() as second:
                self.assertEqual(second.name, "b")

    def test_releases_the_slot_on_exit(self):
        router = self._router(["a"], per_pool=1)
        for _ in range(3):
            with router.acquire() as pool:
                self.assertEqual(pool.name, "a")

    def test_releases_the_slot_when_the_body_raises(self):
        router = self._router(["a"], per_pool=1)

        def fail_while_holding_the_slot():
            with router.acquire():
                raise RuntimeError("boom")

        with self.assertRaises(RuntimeError):
            fail_while_holding_the_slot()
        with router.acquire() as pool:
            self.assertEqual(pool.name, "a")

    def test_a_queued_wait_gives_up_when_cancelled(self):
        # A cancelled RPC must not sit in the queue until a slot frees up,
        # only to submit a case nobody will collect.
        router = self._router(["a"], per_pool=1)
        cancelled = threading.Event()
        with router.acquire():
            threading.Timer(0.2, cancelled.set).start()
            with self.assertRaises(SlotWaitCancelled):
                with router.acquire(cancelled):
                    self.fail("must not get a slot while the only one is held")
        # The cancelled waiter took nothing, so the slot is free again.
        with router.acquire(cancelled) as pool:
            self.assertEqual(pool.name, "a")

    def test_a_cancel_event_does_not_matter_while_slots_are_free(self):
        router = self._router(["a"], per_pool=1)
        cancelled = threading.Event()
        cancelled.set()
        # Only a *queued* wait checks the event; with a free slot the caller
        # decides what to do with it.
        with router.acquire(cancelled) as pool:
            self.assertEqual(pool.name, "a")

    def test_never_exceeds_total_capacity(self):
        router = self._router(["a", "b"], per_pool=2)
        self.assertEqual(router.capacity, 4)

        peak = 0
        current = 0
        lock = threading.Lock()
        start = threading.Barrier(8, timeout=10)
        errors = []

        def worker():
            nonlocal peak, current
            try:
                start.wait()
                with router.acquire():
                    with lock:
                        current += 1
                        peak = max(peak, current)
                    with lock:
                        current -= 1
            except Exception as e:  # surfaced after join
                errors.append(e)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertLessEqual(peak, 4)

    def test_in_flight_is_tracked_per_pool(self):
        router = self._router(["a", "b"], per_pool=2)
        with router.acquire() as pool:
            self.assertEqual(router.in_flight()[pool.name], 1)
        self.assertEqual(sum(router.in_flight().values()), 0)

    def test_acquire_slot_and_release_slot_track_in_flight(self):
        router = self._router(["a", "b"], per_pool=1)
        first = router.acquire_slot()
        self.assertEqual(router.in_flight()[first.name], 1)
        router.release_slot(first)
        self.assertEqual(sum(router.in_flight().values()), 0)

    def test_queued_waiter_picks_up_another_pool_that_frees_first(self):
        # Both pools are full; the waiter queues on pool "a", then pool "b"
        # frees up while "a" stays held. The waiter must take "b".
        router = self._router(["a", "b"], per_pool=1)
        pool_a = router.acquire_slot()
        pool_b = router.acquire_slot()
        self.assertEqual({pool_a.name, pool_b.name}, {"a", "b"})
        threading.Timer(0.1, router.release_slot, args=(pool_b,)).start()
        try:
            with patch("container.pool_router._CANCEL_CHECK_SECONDS", 0.05):
                got = router.acquire_slot()
            self.assertEqual(got.name, pool_b.name)
            router.release_slot(got)
        finally:
            router.release_slot(pool_a)

    def test_rejects_slots_that_miss_a_pool(self):
        cfg = ContainerizationConfig(
            enabled=True,
            worker_pools=[WorkerPool(name="a"), WorkerPool(name="b")],
        )
        with self.assertRaises(ValueError):
            WorkerPoolRouter(cfg, slots={"a": threading.Semaphore(1)})

    def test_slot_wait_timeout_single_pool_clamps_wait_and_leaks_nothing(self):
        router = self._router(["a"], per_pool=1)
        with router.acquire():
            start = time.monotonic()
            with patch("container.pool_router._CANCEL_CHECK_SECONDS", 5.0):
                with self.assertRaises(SlotWaitTimedOut) as raised:
                    with router.acquire(timeout_seconds=0.1):
                        self.fail("must not acquire slot while held")
            elapsed = time.monotonic() - start
            self.assertNotIsInstance(raised.exception, SlotWaitCancelled)
            self.assertIn("a", str(raised.exception))
            self.assertIn("capacity: 1", str(raised.exception))
            # Must wake at deadline rather than overshooting _CANCEL_CHECK_SECONDS (5.0s).
            self.assertLess(elapsed, 2.0)
            self.assertEqual(router.in_flight(), {"a": 1})
        self.assertEqual(router.in_flight(), {"a": 0})
        with router.acquire(timeout_seconds=0.1) as pool:
            self.assertEqual(pool.name, "a")
        self.assertEqual(router.in_flight(), {"a": 0})

    def test_slot_wait_timeout_multi_pool_raises_and_leaks_nothing(self):
        router = self._router(["a", "b"], per_pool=1)
        pool_a = router.acquire_slot()
        pool_b = router.acquire_slot()
        try:
            start = time.monotonic()
            with patch("container.pool_router._CANCEL_CHECK_SECONDS", 5.0):
                with self.assertRaises(SlotWaitTimedOut) as raised:
                    router.acquire_slot(timeout_seconds=0.1)
            elapsed = time.monotonic() - start
            self.assertLess(elapsed, 2.0)
            self.assertIn("capacity: 2", str(raised.exception))
            self.assertEqual(router.in_flight(), {"a": 1, "b": 1})
        finally:
            router.release_slot(pool_a)
            router.release_slot(pool_b)
        self.assertEqual(router.in_flight(), {"a": 0, "b": 0})
        first = router.acquire_slot(timeout_seconds=0.1)
        second = router.acquire_slot(timeout_seconds=0.1)
        self.assertEqual({first.name, second.name}, {"a", "b"})
        router.release_slot(first)
        router.release_slot(second)
        self.assertEqual(router.in_flight(), {"a": 0, "b": 0})

    def test_slot_freed_before_deadline_succeeds(self):
        # Single-pool: slot frees while waiter is blocked on its semaphore.
        single = self._router(["a"], per_pool=1)
        held = single.acquire_slot()
        timer = threading.Timer(0.05, single.release_slot, args=(held,))
        timer.start()
        try:
            got = single.acquire_slot(timeout_seconds=2.0)
            self.assertEqual(got.name, "a")
            single.release_slot(got)
        finally:
            timer.join(timeout=2)
        self.assertEqual(single.in_flight(), {"a": 0})

        # Multi-pool: pool "b" frees before deadline while waiter queues on "a".
        multi = self._router(["a", "b"], per_pool=1)
        pool_a = multi.acquire_slot()
        pool_b = multi.acquire_slot()
        timer_b = threading.Timer(0.05, multi.release_slot, args=(pool_b,))
        timer_b.start()
        try:
            with patch("container.pool_router._CANCEL_CHECK_SECONDS", 0.03):
                got = multi.acquire_slot(timeout_seconds=2.0)
            self.assertEqual(got.name, pool_b.name)
            multi.release_slot(got)
        finally:
            timer_b.join(timeout=2)
            multi.release_slot(pool_a)
        self.assertEqual(multi.in_flight(), {"a": 0, "b": 0})

    def test_cancel_takes_precedence_over_slot_wait_timeout(self):
        router = self._router(["a"], per_pool=1)
        with router.acquire():
            already_cancelled = threading.Event()
            already_cancelled.set()
            for timeout in (0.0, -1.0, 0.5):
                with self.subTest(pre_cancelled_timeout=timeout):
                    with self.assertRaises(SlotWaitCancelled):
                        router.acquire_slot(
                            already_cancelled, timeout_seconds=timeout
                        )

            cancelled = threading.Event()
            timer = threading.Timer(0.05, cancelled.set)
            timer.start()
            try:
                with patch("container.pool_router._CANCEL_CHECK_SECONDS", 0.03):
                    with self.assertRaises(SlotWaitCancelled):
                        router.acquire_slot(cancelled, timeout_seconds=2.0)
            finally:
                timer.join(timeout=2)
        self.assertEqual(router.in_flight(), {"a": 0})

    def test_non_positive_and_invalid_timeout_seconds(self):
        router = self._router(["a"], per_pool=1)
        # When a slot is free, timeout_seconds <= 0 still acquires immediately.
        for timeout in (0, 0.0, -1.0):
            with router.acquire(timeout_seconds=timeout) as pool:
                self.assertEqual(pool.name, "a")
        # When saturated, timeout_seconds <= 0 fails immediately.
        with router.acquire():
            for timeout in (0, 0.0, -1.0):
                with self.subTest(timeout=timeout):
                    with self.assertRaises(SlotWaitTimedOut):
                        router.acquire_slot(timeout_seconds=timeout)
        self.assertEqual(router.in_flight(), {"a": 0})

        for bad in (float("nan"), float("-inf"), True, False, "5"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    router.acquire_slot(timeout_seconds=bad)

        # Positive infinity behaves as unbounded waiting.
        held = router.acquire_slot()
        timer = threading.Timer(0.05, router.release_slot, args=(held,))
        timer.start()
        try:
            got = router.acquire_slot(timeout_seconds=float("inf"))
            self.assertEqual(got.name, "a")
            router.release_slot(got)
        finally:
            timer.join(timeout=2)
        self.assertEqual(router.in_flight(), {"a": 0})


class TestSharedSlots(unittest.TestCase):
    """Capacity has to bound the cluster, not one eval session's view of it."""

    def setUp(self):
        reset_shared_slots()
        self.addCleanup(reset_shared_slots)

    def _config(self, names, per_pool=1, namespace="ns"):
        return ContainerizationConfig(
            enabled=True,
            namespace=namespace,
            worker_pools=[WorkerPool(name=n) for n in names],
            max_concurrent_per_pool=per_pool,
        )

    def test_two_sessions_share_one_budget(self):
        cfg = self._config(["a"], per_pool=1)
        first = WorkerPoolRouter(cfg, slots=shared_slots(cfg))
        second = WorkerPoolRouter(cfg, slots=shared_slots(cfg))

        acquired_by_second = threading.Event()

        def take_second():
            with second.acquire():
                acquired_by_second.set()

        with first.acquire():
            thread = threading.Thread(target=take_second)
            thread.start()
            # The single slot is held by `first`, so the second session must
            # block rather than dispatching a case of its own.
            self.assertFalse(acquired_by_second.wait(timeout=0.5))

        thread.join(timeout=5)
        self.assertTrue(acquired_by_second.is_set())

    def test_private_slots_do_not_share(self):
        cfg = self._config(["a"], per_pool=1)
        first = WorkerPoolRouter(cfg)
        second = WorkerPoolRouter(cfg)
        # Without the shared registry each router has its own semaphore, which
        # is exactly the over-dispatch the shared one exists to prevent.
        with first.acquire(), second.acquire():
            pass

    def test_namespaces_get_separate_budgets(self):
        one = self._config(["a"], per_pool=1, namespace="ns-1")
        two = self._config(["a"], per_pool=1, namespace="ns-2")
        router_one = WorkerPoolRouter(one, slots=shared_slots(one))
        router_two = WorkerPoolRouter(two, slots=shared_slots(two))
        with router_one.acquire(), router_two.acquire():
            pass

    def test_first_capacity_wins_and_warns(self):
        first = self._config(["a"], per_pool=1)
        shared_slots(first)
        second = self._config(["a"], per_pool=8)
        with self.assertLogs(level="WARNING") as logs:
            slots = shared_slots(second)
        self.assertIn("already capped at 1", "\n".join(logs.output))
        # Same semaphore object, so the original limit still applies.
        self.assertTrue(slots["a"].acquire(blocking=False))
        self.assertFalse(slots["a"].acquire(blocking=False))
        slots["a"].release()


class TestEphemeralStorageDefaults(unittest.TestCase):
    """A case must always declare disk, or it can evict its neighbours.

    Regression cover for a 100-case run that filled a node's ephemeral
    storage and got the eval server evicted: nothing requested disk, so the
    scheduler happily packed pods until the kubelet started shedding load.
    """

    def _pool(self, resources=None):
        return WorkerPool(name="a", resources=resources)

    def test_a_bare_config_still_requests_disk(self):
        config = ContainerizationConfig(worker_pools=[self._pool()])
        resources = config.pool_resources(config.worker_pools[0])
        self.assertEqual(resources["requests"]["cpu"], DEFAULT_CPU_REQUEST)
        self.assertEqual(resources["limits"]["cpu"], DEFAULT_CPU_LIMIT)
        self.assertEqual(
            resources["requests"]["memory"], DEFAULT_MEMORY_REQUEST)
        self.assertEqual(resources["limits"]["memory"], DEFAULT_MEMORY_LIMIT)
        self.assertEqual(
            resources["requests"]["ephemeral-storage"],
            DEFAULT_EPHEMERAL_STORAGE_REQUEST)
        self.assertEqual(
            resources["limits"]["ephemeral-storage"],
            DEFAULT_EPHEMERAL_STORAGE_LIMIT)

    def test_cpu_and_memory_survive_the_injection(self):
        config = ContainerizationConfig(
            worker_pools=[self._pool()],
            resources={
                "requests": {"cpu": "2", "memory": "8Gi"},
                "limits": {"cpu": "4", "memory": "16Gi"},
            },
        )
        resources = config.pool_resources(config.worker_pools[0])
        self.assertEqual(resources["requests"]["cpu"], "2")
        self.assertEqual(resources["requests"]["memory"], "8Gi")
        self.assertEqual(resources["limits"]["cpu"], "4")
        self.assertIn("ephemeral-storage", resources["requests"])

    def test_an_explicit_value_is_left_alone(self):
        config = ContainerizationConfig(
            worker_pools=[self._pool()],
            resources={"requests": {"ephemeral-storage": "64Gi"}},
        )
        resources = config.pool_resources(config.worker_pools[0])
        self.assertEqual(resources["requests"]["ephemeral-storage"], "64Gi")

    def test_no_default_is_placed_beside_a_value_the_run_chose(self):
        # A default request above the run's limit, or a default limit below
        # its request, is a pod spec Kubernetes rejects.
        config = ContainerizationConfig(
            worker_pools=[self._pool()],
            resources={
                "limits": {"cpu": "500m", "memory": "1Gi"},
                "requests": {"ephemeral-storage": "64Gi"},
            },
        )
        resources = config.pool_resources(config.worker_pools[0])
        self.assertEqual(resources["limits"], {"cpu": "500m", "memory": "1Gi"})
        self.assertEqual(resources["requests"], {"ephemeral-storage": "64Gi"})

    def test_the_caller_config_is_not_mutated(self):
        shared = {"requests": {"cpu": "1"}}
        config = ContainerizationConfig(
            worker_pools=[self._pool()], resources=shared)
        config.pool_resources(config.worker_pools[0])
        self.assertNotIn("ephemeral-storage", shared["requests"])
        self.assertNotIn("limits", shared)

    def test_pool_overrides_also_get_a_default(self):
        config = ContainerizationConfig(
            worker_pools=[self._pool(resources={"requests": {"cpu": "3"}})],
            resources={"requests": {"ephemeral-storage": "99Gi"}},
        )
        resources = config.pool_resources(config.worker_pools[0])
        # The pool override replaces the global block wholesale, so the
        # default has to be applied to it too rather than inherited.
        self.assertEqual(resources["requests"]["cpu"], "3")
        self.assertEqual(
            resources["requests"]["ephemeral-storage"],
            DEFAULT_EPHEMERAL_STORAGE_REQUEST)


class TestContainerizationKillSwitch(unittest.TestCase):

    def test_unset_empty_and_truthy_values_allow_containerization(self):
        self.assertTrue(is_containerization_allowed({}))
        for raw in ("", "   ", "1", "true", "TRUE", " yes ", "On"):
            with self.subTest(raw=raw):
                self.assertTrue(
                    is_containerization_allowed(
                        {CONTAINERIZATION_ENABLED_ENV: raw}
                    )
                )

    def test_falsy_values_disable_containerization(self):
        for raw in ("0", "false", "FALSE", " no ", "Off"):
            with self.subTest(raw=raw):
                self.assertFalse(
                    is_containerization_allowed(
                        {CONTAINERIZATION_ENABLED_ENV: raw}
                    )
                )

    def test_unrecognized_values_raise_value_error(self):
        for bad in ("flase", "disabled", "enabled", "2", "maybe"):
            with self.subTest(bad=bad):
                with self.assertRaisesRegex(
                    ValueError, CONTAINERIZATION_ENABLED_ENV
                ):
                    is_containerization_allowed(
                        {CONTAINERIZATION_ENABLED_ENV: bad}
                    )

    def test_loader_falls_back_with_warning_even_without_worker_pools(self):
        with patch.dict(
            os.environ, {CONTAINERIZATION_ENABLED_ENV: "false"}, clear=True
        ):
            for cfg in (
                {"containerization": True},
                {"containerization": {"enabled": True}},
                _raw(),
            ):
                with self.subTest(cfg=cfg):
                    with self.assertLogs(level="WARNING") as logs:
                        loaded = load_containerization_config(cfg)
                    self.assertFalse(loaded.enabled)
                    self.assertTrue(
                        any(
                            CONTAINERIZATION_ENABLED_ENV in m
                            and "in-process" in m
                            for m in logs.output
                        ),
                        logs.output,
                    )

    def test_in_process_runs_ignore_invalid_kill_switch_value(self):
        with patch.dict(
            os.environ, {CONTAINERIZATION_ENABLED_ENV: "flase"}, clear=True
        ):
            for cfg in ({}, {"containerization": False}):
                with self.subTest(cfg=cfg):
                    self.assertFalse(load_containerization_config(cfg).enabled)
            with self.assertRaisesRegex(
                ValueError, CONTAINERIZATION_ENABLED_ENV
            ):
                load_containerization_config({"containerization": True})

    def test_loader_stays_enabled_when_kill_switch_is_explicitly_truthy(self):
        with patch.dict(
            os.environ,
            {
                CONTAINERIZATION_ENABLED_ENV: "true",
                "EVALBENCH_WORKER_POOLS": "pool-a",
            },
            clear=True,
        ):
            loaded = load_containerization_config({"containerization": True})
        self.assertTrue(loaded.enabled)
        self.assertEqual(loaded.pool_names, ["pool-a"])

    def test_in_process_config_logs_no_warning_when_kill_switch_is_off(self):
        with patch.dict(
            os.environ, {CONTAINERIZATION_ENABLED_ENV: "false"}, clear=True
        ):
            with self.assertNoLogs(level="WARNING"):
                self.assertFalse(
                    load_containerization_config(
                        {"containerization": False}
                    ).enabled
                )

    def test_reported_config_records_kill_switch_override_without_mutating(self):
        import datetime
        from unittest.mock import MagicMock
        from util.config import config_to_df, with_containerization_override

        class _Orch:
            containerization_disabled_by_env = True

        class _NormalOrch:
            containerization_disabled_by_env = False

        for raw_val in (True, {"enabled": True}):
            with self.subTest(raw_val=raw_val):
                original = {"containerization": raw_val, "orchestrator": "agent"}
                reported = with_containerization_override(original, _Orch())
                self.assertIs(original["containerization"], raw_val)
                self.assertNotIn("containerization_disabled_by_env", original)
                self.assertIs(reported["containerization"], False)
                self.assertIs(reported["containerization_disabled_by_env"], True)

                df = config_to_df(
                    "job-1",
                    datetime.datetime(2026, 12, 10, 0, 0, 0),
                    reported,
                    {},
                    [],
                )
                kv = dict(zip(df["config"], df["value"]))
                self.assertEqual(kv["experiment_config.containerization"], "False")
                self.assertEqual(
                    kv["experiment_config.containerization_disabled_by_env"],
                    "True",
                )

        # Normal runs and MagicMock orchestrators pass through unchanged.
        normal = {"containerization": True}
        self.assertIs(
            with_containerization_override(normal, _NormalOrch()), normal
        )
        self.assertIs(with_containerization_override(normal, MagicMock()), normal)

    def test_run_config_guard_still_rejects_server_keys_when_disabled(self):
        with patch.dict(
            os.environ, {CONTAINERIZATION_ENABLED_ENV: "false"}, clear=True
        ):
            with self.assertRaisesRegex(
                ValueError, r"cannot set containerization\.worker_pools"
            ):
                reject_server_owned_settings(
                    {"containerization": {"enabled": True, "worker_pools": ["p"]}}
                )


if __name__ == "__main__":
    unittest.main()
