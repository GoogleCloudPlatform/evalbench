"""Validation tests for containerized eval deploy assets, RBAC, and docs."""

import ast
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import tempfile
import unittest
import unittest.mock
import yaml

from container.config import (
    DEFAULT_POOL_LABEL,
    DEFAULT_SERVICE_ACCOUNT,
    DEFAULT_TAINT_KEY,
    DEFAULT_TAINT_VALUE,
    load_containerization_config,
    reject_server_owned_settings,
)
from evaluator.containeragentevaluator import ContainerAgentEvaluator
from scorers.score import DEFAULT_SCORERS
from util.config import get_eval_case_timeout, load_yaml_config
from work.agentscorework import AgentScoreWork

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
)
_K8S_DIR = os.path.join(_REPO_ROOT, "evalbench_service", "k8s")
_WORKER_RBAC = os.path.join(_K8S_DIR, "worker_rbac.yaml")
_WORKER_POOLS_SH = os.path.join(_K8S_DIR, "worker_pools.sh")
_EVALBENCH_YAML = os.path.join(_K8S_DIR, "evalbench.yaml")
_EVALBENCH_TEST_YAML = os.path.join(_K8S_DIR, "evalbench-test.yaml")
_K8S_BACKEND_PY = os.path.join(
    _REPO_ROOT, "evalbench", "container", "k8s_backend.py"
)
_EXAMPLE_CONFIGS = {
    generator: os.path.join(
        _REPO_ROOT, "datasets", directory, "example_run_containerized_config.yaml"
    )
    for generator, directory in (
        ("agy_cli", "agy-cli-tools"),
        ("claude_code", "claude-code-tools"),
        ("codex_cli", "codex-cli-tools"),
        ("gemini_cli", "gemini-cli-tools"),
    )
}
_DOCS_FILE = os.path.join(_REPO_ROOT, "docs", "containerized_evals.md")

# Maps Kubernetes Python client method names used on `_core` / `_batch` to
# their exact (apiGroup, resource, verb) RBAC triple.
_K8S_METHOD_TO_RBAC = {
    ("_batch", "create_namespaced_job"): ("batch", "jobs", "create"),
    ("_batch", "list_namespaced_job"): ("batch", "jobs", "list"),
    ("_batch", "delete_namespaced_job"): ("batch", "jobs", "delete"),
    ("_core", "create_namespaced_config_map"): ("", "configmaps", "create"),
    ("_core", "list_namespaced_config_map"): ("", "configmaps", "list"),
    ("_core", "patch_namespaced_config_map"): ("", "configmaps", "patch"),
    ("_core", "delete_namespaced_config_map"): ("", "configmaps", "delete"),
    ("_core", "read_namespaced_pod"): ("", "pods", "get"),
    ("_core", "list_namespaced_pod"): ("", "pods", "list"),
    ("_core", "read_namespaced_pod_log"): ("", "pods/log", "get"),
    ("_core", "read_namespaced_service_account"): (
        "", "serviceaccounts", "get"
    ),
}


def _extract_k8s_backend_api_calls() -> tuple[
    set[tuple[str, str]], set[str], set[str]
]:
    """Returns (_core/_batch calls, *Api/ApiClient attrs, *_namespaced_* attrs)."""
    with open(_K8S_BACKEND_PY, encoding="utf-8") as f:
        tree = ast.parse(f.read(), filename=_K8S_BACKEND_PY)
    calls: set[tuple[str, str]] = set()
    api_clients: set[str] = set()
    namespaced_attrs: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute):
            continue
        if (
            isinstance(node.value, ast.Attribute)
            and node.value.attr in ("_core", "_batch")
        ):
            calls.add((node.value.attr, node.attr))
        if node.attr.endswith("Api") or node.attr == "ApiClient":
            api_clients.add(node.attr)
        if "_namespaced_" in node.attr:
            namespaced_attrs.add(node.attr)
    return calls, api_clients, namespaced_attrs


class TestWorkerRbacManifest(unittest.TestCase):

    def setUp(self):
        with open(_WORKER_RBAC, encoding="utf-8") as f:
            self.docs = [d for d in yaml.safe_load_all(f) if d]

    def test_defines_isolated_case_sa_and_dispatcher_binding(self):
        self.assertEqual(len(self.docs), 3)
        self.assertEqual(
            [d["kind"] for d in self.docs],
            ["ServiceAccount", "Role", "RoleBinding"],
        )
        by_kind = {d["kind"]: d for d in self.docs}

        sa = by_kind["ServiceAccount"]
        self.assertEqual(sa["metadata"]["name"], DEFAULT_SERVICE_ACCOUNT)
        self.assertEqual(sa["metadata"]["namespace"], "evalbench-namespace")
        self.assertIs(sa["automountServiceAccountToken"], False)
        self.assertNotIn("annotations", sa["metadata"])

        rb = by_kind["RoleBinding"]
        self.assertEqual(
            rb["subjects"],
            [{
                "kind": "ServiceAccount",
                "name": "evalbench-ksa",
                "namespace": "evalbench-namespace",
            }],
        )
        self.assertEqual(rb["roleRef"]["kind"], "Role")
        self.assertEqual(
            rb["roleRef"]["name"], by_kind["Role"]["metadata"]["name"]
        )

    def test_role_rules_match_k8s_backend_calls_exactly(self):
        role = next(d for d in self.docs if d["kind"] == "Role")
        rbac_triples: set[tuple[str, str, str]] = set()
        for rule in role["rules"]:
            for field in ("apiGroups", "resources", "verbs"):
                self.assertNotIn("*", rule[field])
            for group in rule["apiGroups"]:
                for res in rule["resources"]:
                    for verb in rule["verbs"]:
                        rbac_triples.add((group, res, verb))

        backend_calls, api_clients, namespaced_attrs = (
            _extract_k8s_backend_api_calls()
        )
        self.assertEqual(
            api_clients, {"ApiClient", "BatchV1Api", "CoreV1Api"}
        )
        mapped_methods = {method for _, method in _K8S_METHOD_TO_RBAC}
        self.assertEqual(namespaced_attrs, mapped_methods)
        unknown = backend_calls - set(_K8S_METHOD_TO_RBAC)
        self.assertEqual(
            unknown, set(), f"Unmapped k8s_backend API calls: {unknown}"
        )
        expected_triples = {_K8S_METHOD_TO_RBAC[c] for c in backend_calls}
        self.assertEqual(rbac_triples, expected_triples)


class TestServerDeploymentManifests(unittest.TestCase):

    @staticmethod
    def _load_manifest(path: str) -> dict:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f)

    @classmethod
    def _load_container(cls, path: str) -> dict:
        doc = cls._load_manifest(path)
        return doc["spec"]["template"]["spec"]["containers"][0]

    def test_evalbench_test_sets_pod_identity_server_container_and_hardening(self):
        container = self._load_container(_EVALBENCH_TEST_YAML)
        env = {item["name"]: item for item in container["env"]}
        for var in ("POD_NAME", "POD_UID", "POD_NAMESPACE"):
            self.assertIn(var, env)
        for var in (
            "EVAL_GCP_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
            "EVAL_GCP_PROJECT_REGION",
        ):
            self.assertTrue(env.get(var, {}).get("value"), var)
        self.assertEqual(container["name"], "evalbench-test-eval")
        self.assertEqual(
            env["EVALBENCH_SERVER_CONTAINER"]["value"], container["name"]
        )
        self.assertEqual(
            env["EVALBENCH_WORKER_POOLS"]["value"],
            "evalbench-worker-pool-1,evalbench-worker-pool-2",
        )
        # Keep the kill switch unset in manifests so redeploys never overwrite
        # an active `kubectl set env` rollback.
        self.assertNotIn("EVALBENCH_CONTAINERIZATION_ENABLED", env)

        sc = container["securityContext"]
        self.assertEqual(sc["runAsUser"], 65532)
        self.assertEqual(sc["runAsGroup"], 65532)
        self.assertIs(sc["readOnlyRootFilesystem"], True)
        self.assertIs(sc["allowPrivilegeEscalation"], False)
        self.assertEqual(sc["capabilities"]["drop"], ["ALL"])
        self.assertEqual(sc["seccompProfile"]["type"], "RuntimeDefault")

    def test_evalbench_prod_sets_pod_identity_and_default_container_name(self):
        container = self._load_container(_EVALBENCH_YAML)
        env = {item["name"]: item for item in container["env"]}
        self.assertTrue(
            {"POD_NAME", "POD_UID", "POD_NAMESPACE"}.issubset(env)
        )
        for var in (
            "EVAL_GCP_PROJECT_ID",
            "GOOGLE_CLOUD_PROJECT",
            "EVAL_GCP_PROJECT_REGION",
        ):
            self.assertTrue(env.get(var, {}).get("value"), var)
        self.assertEqual(container["name"], "evalbench-eval")
        self.assertEqual(
            env["EVALBENCH_WORKER_POOLS"]["value"],
            "evalbench-worker-pool-1,evalbench-worker-pool-2",
        )
        self.assertEqual(
            env["EVALBENCH_MAX_CONCURRENT_PER_POOL"]["value"], "150"
        )
        # Keep the kill switch unset in manifests so redeploys never overwrite
        # an active `kubectl set env` rollback.
        self.assertNotIn("EVALBENCH_CONTAINERIZATION_ENABLED", env)

    def test_evalbench_prod_sets_recreate_resources_and_ephemeral_uv_cache(self):
        doc = self._load_manifest(_EVALBENCH_YAML)
        spec = doc["spec"]
        self.assertEqual(spec["replicas"], 1)
        self.assertEqual(spec["strategy"], {"type": "Recreate"})

        pod_spec = spec["template"]["spec"]
        container = pod_spec["containers"][0]
        env = {item["name"]: item["value"] for item in container["env"] if "value" in item}
        self.assertEqual(env["UV_CACHE_DIR"], "/tmp/uv-cache")

        expected_resources = {"cpu": "30", "memory": "112Gi"}
        self.assertEqual(container["resources"]["requests"], expected_resources)
        self.assertEqual(container["resources"]["limits"], expected_resources)

        mounts = {m["name"]: m for m in container["volumeMounts"]}
        self.assertEqual(mounts["tmp-volume"]["mountPath"], "/tmp")
        self.assertEqual(mounts["uv-cache"]["mountPath"], "/tmp/uv-cache")
        self.assertEqual(mounts["uv-cache"]["subPath"], "uv-cache")

        volumes = {v["name"]: v for v in pod_spec["volumes"]}
        self.assertEqual(volumes["tmp-volume"], {"name": "tmp-volume", "emptyDir": {}})
        uv_claim_spec = volumes["uv-cache"]["ephemeral"]["volumeClaimTemplate"]["spec"]
        self.assertEqual(uv_claim_spec["storageClassName"], "standard-rwo")
        self.assertEqual(uv_claim_spec["accessModes"], ["ReadWriteOnce"])
        self.assertEqual(uv_claim_spec["resources"]["requests"]["storage"], "200Gi")

    def test_entrypoint_prunes_writable_uv_cache_on_gke_startup(self):
        entrypoint = os.path.join(_REPO_ROOT, "evalbench_service", "entrypoint.sh")
        with open(entrypoint, encoding="utf-8") as f:
            content = f.read()
        self.assertIn("UV_CACHE_DIR", content)
        self.assertIn("uv cache prune --no-progress", content)
        self.assertIn("timeout 60 uv cache prune", content)


class TestExampleContainerizedConfig(unittest.TestCase):

    def test_passes_server_validation_and_references_existing_files(self):
        for generator, path in _EXAMPLE_CONFIGS.items():
            with self.subTest(generator=generator):
                self._check_example(load_yaml_config(path), generator)

    def test_gemini_example_scores_the_native_write_file_call(self):
        self._check_tool_score("gemini_cli", "write_file")

    def test_agy_example_scores_the_native_run_command_call(self):
        self._check_tool_score("agy_cli", "run_command")

    def test_codex_example_waits_for_the_cloud_sql_mcp_server(self):
        cfg = load_yaml_config(_EXAMPLE_CONFIGS["codex_cli"])
        model = load_yaml_config(os.path.join(_REPO_ROOT, cfg["model_config"]))
        self.assertEqual(model["setup"]["config"]["mcp_optional_startup_grace_ms"], 0)
        self.assertEqual(model["sandbox_mode"], "read-only")
        self.assertEqual(model["approval_mode"], "never")
        self.assertEqual(
            model["fake_mcp_tools"]["cloud-sql"][0]["annotations"],
            {"readOnlyHint": True},
        )

    def test_codex_example_scores_the_cloud_sql_mcp_call(self):
        self._check_tool_score("codex_cli", "cloud-sql__list_instances")

    def _check_tool_score(self, generator, tool):
        cfg = load_yaml_config(_EXAMPLE_CONFIGS[generator])
        with open(os.path.join(_REPO_ROOT, cfg["dataset_config"]), encoding="utf-8") as f:
            scenario, = json.load(f)["scenarios"]

        # Check the negative case too: filtering out the expected tool can
        # otherwise turn two empty trajectories into a perfect match.
        for tools, expected in (([], 0), ([tool], 100)):
            with self.subTest(tools=tools):
                row = {
                    "eval_id": scenario["id"],
                    "scenario": scenario,
                    "accumulated_tools": tools,
                }
                scores = []
                AgentScoreWork(cfg, row, scores).run()
                metrics = {s["comparator"]: s["score"] for s in scores}
                self.assertEqual(metrics["trajectory_matcher"], expected)

    def _check_example(self, cfg, generator):
        self.assertIs(cfg.get("containerization"), True)
        reject_server_owned_settings(cfg)
        with unittest.mock.patch.dict(os.environ, {}, clear=True):
            with self.assertRaisesRegex(ValueError, "EVALBENCH_WORKER_POOLS"):
                load_containerization_config(cfg)
        with unittest.mock.patch.dict(
            os.environ,
            {
                "EVALBENCH_WORKER_POOLS": (
                    "evalbench-worker-pool-1,evalbench-worker-pool-2"
                )
            },
            clear=True,
        ):
            c_cfg = load_containerization_config(cfg)
        self.assertTrue(c_cfg.enabled)
        self.assertEqual(
            c_cfg.pool_names,
            ["evalbench-worker-pool-1", "evalbench-worker-pool-2"],
        )
        self.assertEqual(c_cfg.service_account, DEFAULT_SERVICE_ACCOUNT)
        self.assertEqual(c_cfg.secrets, [])

        # Resolve relative paths against repo root so this works from any cwd.
        resolved = dict(cfg)
        resolved["model_config"] = os.path.join(_REPO_ROOT, cfg["model_config"])
        self.assertEqual(
            ContainerAgentEvaluator._validate_generator(resolved), generator
        )
        for key in (
            "dataset_config", "model_config", "simulated_user_model_config"
        ):
            self.assertTrue(
                os.path.isfile(os.path.join(_REPO_ROOT, cfg[key])), cfg[key]
            )
        for scorer_name, scorer_cfg in (cfg.get("scorers") or {}).items():
            self.assertIn(scorer_name, DEFAULT_SCORERS)
            if isinstance(scorer_cfg, dict) and scorer_cfg.get("model_config"):
                rel = scorer_cfg["model_config"]
                self.assertTrue(os.path.isfile(os.path.join(_REPO_ROOT, rel)), rel)
        self.assertEqual(get_eval_case_timeout(cfg), 1800.0)


class TestWorkerPoolsScript(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        # Stub gcloud/kubectl that fail hard if DRY_RUN=1 ever invokes them.
        for tool in ("gcloud", "kubectl"):
            stub = os.path.join(self.tmp, tool)
            with open(stub, "w", encoding="utf-8") as f:
                f.write("#!/bin/bash\necho 'UNEXPECTED EXEC' >&2\nexit 99\n")
            os.chmod(stub, stat.S_IRWXU)

    def _run(self, *args, **extra_env) -> subprocess.CompletedProcess:
        env = {
            "PATH": f"{self.tmp}:{os.environ.get('PATH', '')}",
            "DRY_RUN": "1",
        }
        env.update(extra_env)
        return subprocess.run(
            [_WORKER_POOLS_SH, *args],
            capture_output=True,
            text=True,
            env=env,
            timeout=30,
        )

    def test_executable_and_valid_bash_syntax(self):
        self.assertTrue(os.access(_WORKER_POOLS_SH, os.X_OK))
        res = subprocess.run(
            ["bash", "-n", _WORKER_POOLS_SH], capture_output=True, text=True
        )
        self.assertEqual(res.returncode, 0, res.stderr)

    def test_fails_fast_on_missing_or_invalid_inputs(self):
        self.assertNotEqual(self._run().returncode, 0)
        self.assertNotEqual(self._run("create").returncode, 0)
        self.assertNotEqual(
            self._run("delete", PROJECT="p", CLUSTER="c").returncode, 0
        )
        self.assertNotEqual(
            self._run("list", PROJECT="p", LOCATION="us-central1").returncode, 0
        )
        # Missing PROJECT with CASE_GSA must fail BEFORE calling kubectl apply.
        rbac_missing_proj = self._run(
            "rbac", DRY_RUN="0", CASE_GSA="case@p.iam.gserviceaccount.com"
        )
        self.assertEqual(rbac_missing_proj.returncode, 1)
        self.assertNotIn("UNEXPECTED EXEC", rbac_missing_proj.stderr)
        # Extra positional args must fail instead of executing live mutations.
        base = dict(PROJECT="p", CLUSTER="c", LOCATION="us-central1-c")
        self.assertEqual(
            self._run("delete", "--dry-run", DRY_RUN="0", **base).returncode, 1
        )
        self.assertEqual(
            self._run("create", "--help", **base).returncode, 1
        )
        for bad in (
            dict(POOL_COUNT="0"),
            dict(POOL_COUNT="two"),
            dict(MAX_NODES="0"),
            dict(TOTAL_MAX_NODES="0"),
            dict(MIN_NODES="08"),
            dict(MIN_NODES="010", MAX_NODES="9"),
            dict(MIN_NODES="5", MAX_NODES="2"),
            dict(NUM_NODES="20", MAX_NODES="10"),
            dict(NUM_NODES="0", MIN_NODES="5", MAX_NODES="10"),
            dict(
                LOCATION="us-central1",
                NODE_LOCATIONS="us-central1-a,us-central1-b",
                NUM_NODES="6",
                TOTAL_MAX_NODES="10",
            ),
            dict(
                LOCATION="us-central1",
                NUM_NODES="12",
                TOTAL_MAX_NODES="10",
            ),
            dict(LOCATION_POLICY="BALANCED"),
            dict(MACHINE_TYPE="e2 standard"),
            dict(DISK_TYPE="-pd"),
            dict(TAINT_KEY="-bad"),
            dict(TAINT_KEY="bad=key"),
            dict(TAINT_VALUE="bad value"),
            dict(TAINT_VALUE="bad:val"),
            dict(TAINT_VALUE="a,b"),
            dict(POOL_PREFIX="1pool"),
            dict(POOL_PREFIX="a" * 39),
            dict(NAMESPACE="../bad"),
            dict(NAMESPACE="Bad_Name"),
            dict(CASE_KSA="evalbench-ksa"),
            dict(KUBE_CONTEXT="-bad"),
            dict(LOCATION_POLICY="INVALID"),
            dict(NODE_LOCATIONS="us-central1-a, us-central1-b"),
            dict(NODE_LOCATIONS="us-central1-a,"),
            dict(CASE_GSA="@"),
            dict(CASE_GSA="foo@"),
            dict(CASE_GSA="foo@bar"),
            dict(CASE_GSA="has space@p.iam.gserviceaccount.com"),
            dict(CASE_GSA="-evil@p.iam.gserviceaccount.com"),
            dict(DRY_RUN="true"),
        ):
            res = self._run("create", **{**base, **bad})
            self.assertEqual(res.returncode, 1, bad)

    def test_non_dry_run_fails_loudly_on_gcloud_errors(self):
        base = dict(
            DRY_RUN="0",
            PROJECT="p",
            CLUSTER="c",
            LOCATION="us-central1-c",
            KUBE_CONTEXT="stub-ctx",
        )
        for subcmd in ("delete", "create"):
            res = self._run(subcmd, **base)
            # Exit 99 proves the failing gcloud stub ran (not an early check).
            self.assertEqual(res.returncode, 99, subcmd)

    def test_non_dry_run_kube_context_mismatch_aborts_before_mutation(self):
        kubectl_stub = os.path.join(self.tmp, "kubectl")
        with open(kubectl_stub, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                "if [[ \"$1\" == \"config\" && \"$2\" == \"current-context\" ]]; then\n"
                "  echo 'gke_prod-proj_us-central1-c_prod-cluster'\n"
                "  exit 0\n"
                "fi\n"
                "echo 'UNEXPECTED KUBECTL MUTATION' >&2\n"
                "exit 99\n"
            )
        os.chmod(kubectl_stub, stat.S_IRWXU)

        create_res = self._run(
            "create",
            DRY_RUN="0",
            PROJECT="staging-proj",
            CLUSTER="staging-cluster",
            LOCATION="us-central1-c",
        )
        self.assertEqual(create_res.returncode, 1)
        self.assertIn("does not match target cluster", create_res.stderr)
        self.assertNotIn("UNEXPECTED", create_res.stderr)

        rbac_res = self._run(
            "rbac",
            DRY_RUN="0",
            PROJECT="staging-proj",
            CASE_GSA="case@staging-proj.iam.gserviceaccount.com",
        )
        self.assertEqual(rbac_res.returncode, 1)
        self.assertIn("does not match target project", rbac_res.stderr)
        self.assertNotIn("UNEXPECTED", rbac_res.stderr)

    def test_non_dry_run_create_and_delete_idempotency(self):
        log_path = os.path.join(self.tmp, "invocations.log")
        gcloud_stub = os.path.join(self.tmp, "gcloud")
        with open(gcloud_stub, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                f"echo \"gcloud $*\" >> {shlex.quote(log_path)}\n"
                "if [[ \"$1\" == \"container\" && \"$2\" == \"node-pools\" "
                "&& \"$3\" == \"list\" ]]; then\n"
                "  echo 'evalbench-worker-pool-1'\n"
                "fi\n"
                "exit 0\n"
            )
        os.chmod(gcloud_stub, stat.S_IRWXU)
        kubectl_stub = os.path.join(self.tmp, "kubectl")
        with open(kubectl_stub, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                "if [[ \"$1\" == \"config\" && \"$2\" == \"current-context\" ]]; then\n"
                "  echo 'gke_p_us-central1-c_c'\n"
                "  exit 0\n"
                "fi\n"
                f"echo \"kubectl $*\" >> {shlex.quote(log_path)}\n"
                "exit 0\n"
            )
        os.chmod(kubectl_stub, stat.S_IRWXU)

        base = dict(
            DRY_RUN="0",
            PROJECT="p",
            CLUSTER="c",
            LOCATION="us-central1-c",
            POOL_COUNT="2",
        )
        create_res = self._run("create", **base)
        self.assertEqual(create_res.returncode, 0, create_res.stderr)
        with open(log_path, encoding="utf-8") as f:
            create_log = f.read()
        self.assertNotIn(
            "node-pools create evalbench-worker-pool-1", create_log
        )
        self.assertIn(
            "node-pools create evalbench-worker-pool-2", create_log
        )
        self.assertIn("kubectl apply -f -", create_log)

        os.remove(log_path)
        del_res = self._run("delete", **base)
        self.assertEqual(del_res.returncode, 0, del_res.stderr)
        with open(log_path, encoding="utf-8") as f:
            del_log = f.read()
        self.assertIn(
            "node-pools delete evalbench-worker-pool-1", del_log
        )
        self.assertNotIn(
            "node-pools delete evalbench-worker-pool-2", del_log
        )

    def test_dry_run_create_single_zone_and_snippet_passes_validation(self):
        # Also exercises ZONE=... backward-compatible alias for LOCATION.
        res = self._run(
            "create", PROJECT="my-proj", CLUSTER="my-cluster", ZONE="us-central1-c"
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        out = res.stdout
        cmd_tokens = [
            token
            for line in out.splitlines()
            if line.startswith(("gcloud ", "kubectl "))
            for token in shlex.split(line)
        ]
        self.assertIn("--location=us-central1-c", cmd_tokens)
        self.assertIn("--min-nodes=0", cmd_tokens)
        self.assertIn("--max-nodes=10", cmd_tokens)
        self.assertFalse(
            any(t.startswith("--total-min-nodes=") for t in cmd_tokens)
        )
        self.assertFalse(
            any(t.startswith("--total-max-nodes=") for t in cmd_tokens)
        )
        self.assertIn(
            f"--node-labels={DEFAULT_POOL_LABEL}=evalbench-worker-pool-1",
            cmd_tokens,
        )
        self.assertIn(
            f"--node-taints={DEFAULT_TAINT_KEY}={DEFAULT_TAINT_VALUE}:NoSchedule",
            cmd_tokens,
        )
        self.assertIn("--workload-metadata=GKE_METADATA", cmd_tokens)
        self.assertFalse(
            any(t.startswith("--service-account=") for t in cmd_tokens)
        )
        self.assertIn("Next step: bind evalbench-namespace/evalbench-case-ksa", out)

        env_match = re.search(r"EVALBENCH_WORKER_POOLS=(\S+)", out)
        self.assertIsNotNone(env_match, out)
        self.assertEqual(
            env_match.group(1),
            "evalbench-worker-pool-1,evalbench-worker-pool-2",
        )
        snippet_yaml = out[out.index("containerization:"):]
        parsed = yaml.safe_load(snippet_yaml)
        self.assertEqual(parsed, {"containerization": True})
        reject_server_owned_settings(parsed)
        with unittest.mock.patch.dict(
            os.environ, {"EVALBENCH_WORKER_POOLS": env_match.group(1)}, clear=True
        ):
            self.assertEqual(
                load_containerization_config(parsed).pool_names,
                ["evalbench-worker-pool-1", "evalbench-worker-pool-2"],
            )

    def test_dry_run_create_regional_and_bounds_handling(self):
        # Regional cluster without NODE_LOCATIONS must use pool-wide total
        # bounds and location-policy instead of per-zone min/max flags.
        reg_res = self._run(
            "create",
            PROJECT="my-proj",
            CLUSTER="my-cluster",
            LOCATION="us-central1",
            TOTAL_MAX_NODES="5",
            LOCATION_POLICY="BALANCED",
            KUBE_CONTEXT="my-ctx",
        )
        self.assertEqual(reg_res.returncode, 0, reg_res.stderr)
        reg_lines = [
            shlex.split(line)
            for line in reg_res.stdout.splitlines()
            if line.startswith(("gcloud ", "kubectl "))
        ]
        pool_cmd = next(
            tokens for tokens in reg_lines if "node-pools" in tokens
        )
        self.assertIn("--location=us-central1", pool_cmd)
        self.assertIn("--location-policy=BALANCED", pool_cmd)
        self.assertIn("--total-min-nodes=0", pool_cmd)
        self.assertIn("--total-max-nodes=5", pool_cmd)
        self.assertFalse(
            any(t.startswith(("--min-nodes=", "--max-nodes=", "--node-locations="))
                for t in pool_cmd)
        )
        self.assertIn("kubectl --context=my-ctx apply -f - <<'EOF'", reg_res.stdout)

        # Multi-zone mode must not fail unused per-zone MIN_NODES <= MAX_NODES.
        mz_res = self._run(
            "create",
            PROJECT="my-proj",
            CLUSTER="my-cluster",
            LOCATION="us-central1",
            NODE_LOCATIONS="us-central1-a,us-central1-b",
            MIN_NODES="12",
            TOTAL_MAX_NODES="20",
        )
        self.assertEqual(mz_res.returncode, 0, mz_res.stderr)
        self.assertIn("--total-min-nodes=12", mz_res.stdout)
        self.assertIn("--total-max-nodes=20", mz_res.stdout)

        # Single-zone MIN_NODES > 0 defaults NUM_NODES to MIN_NODES.
        min_res = self._run(
            "create",
            PROJECT="my-proj",
            CLUSTER="my-cluster",
            LOCATION="us-central1-c",
            MIN_NODES="5",
            MAX_NODES="10",
        )
        self.assertEqual(min_res.returncode, 0, min_res.stderr)
        self.assertIn("--num-nodes=5", min_res.stdout)
        self.assertIn("--min-nodes=5", min_res.stdout)
        self.assertIn("--max-nodes=10", min_res.stdout)

        # Zonal cluster with explicit TOTAL_MAX_NODES uses pool-wide flags
        # without --location-policy.
        tot_res = self._run(
            "create",
            PROJECT="my-proj",
            CLUSTER="my-cluster",
            LOCATION="us-central1-c",
            TOTAL_MAX_NODES="5",
        )
        self.assertEqual(tot_res.returncode, 0, tot_res.stderr)
        self.assertIn("--total-max-nodes=5", tot_res.stdout)
        self.assertNotIn("--max-nodes=", tot_res.stdout)
        self.assertNotIn("--location-policy=", tot_res.stdout)

    def test_dry_run_create_multizone_with_case_gsa_and_cross_project(self):
        res = self._run(
            "create",
            PROJECT="cluster-proj",
            CLUSTER="my-cluster",
            LOCATION="us-central1",
            NODE_LOCATIONS="us-central1-a,us-central1-b",
            NODE_SERVICE_ACCOUNT="node@cluster-proj.iam.gserviceaccount.com",
            CASE_GSA="case@gsa-proj.iam.gserviceaccount.com",
            CASE_GSA_PROJECT="gsa-proj",
            KUBE_CONTEXT="cluster-ctx",
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        cmd_lines = [
            shlex.split(line)
            for line in res.stdout.splitlines()
            if line.startswith(("gcloud ", "kubectl "))
        ]
        pool_cmd = next(
            tokens for tokens in cmd_lines if "node-pools" in tokens
        )
        iam_cmd = next(
            tokens for tokens in cmd_lines
            if "add-iam-policy-binding" in tokens
        )
        annotate_cmd = next(
            tokens for tokens in cmd_lines if "annotate" in tokens
        )
        self.assertIn("--project=cluster-proj", pool_cmd)
        self.assertIn("--location=us-central1", pool_cmd)
        self.assertIn("--node-locations=us-central1-a,us-central1-b", pool_cmd)
        self.assertIn("--location-policy=ANY", pool_cmd)
        self.assertIn("--total-min-nodes=0", pool_cmd)
        self.assertIn("--total-max-nodes=10", pool_cmd)
        self.assertFalse(any(t.startswith("--min-nodes=") for t in pool_cmd))
        self.assertFalse(any(t.startswith("--max-nodes=") for t in pool_cmd))
        self.assertIn(
            "--service-account=node@cluster-proj.iam.gserviceaccount.com",
            pool_cmd,
        )
        self.assertIn("--context=cluster-ctx", annotate_cmd)
        self.assertIn(
            "iam.gke.io/gcp-service-account=case@gsa-proj.iam.gserviceaccount.com",
            annotate_cmd,
        )
        self.assertIn("--project=gsa-proj", iam_cmd)
        self.assertIn(
            "--member=serviceAccount:cluster-proj.svc.id.goog[evalbench-namespace/evalbench-case-ksa]",
            iam_cmd,
        )

    def test_dry_run_rbac_delete_and_list(self):
        rbac_res = self._run(
            "rbac",
            NAMESPACE="evalbench-test-namespace",
            KSA="evalbench-test-ksa",
        )
        self.assertEqual(rbac_res.returncode, 0, rbac_res.stderr)
        start = rbac_res.stdout.index("<<'EOF'\n") + len("<<'EOF'\n")
        end = rbac_res.stdout.index("\nEOF", start)
        docs = [d for d in yaml.safe_load_all(rbac_res.stdout[start:end]) if d]
        by_kind = {d["kind"]: d for d in docs}
        self.assertEqual(
            by_kind["ServiceAccount"]["metadata"]["name"], DEFAULT_SERVICE_ACCOUNT
        )
        self.assertEqual(
            by_kind["ServiceAccount"]["metadata"]["namespace"],
            "evalbench-test-namespace",
        )
        self.assertEqual(
            by_kind["Role"]["metadata"]["namespace"],
            "evalbench-test-namespace",
        )
        self.assertEqual(
            by_kind["RoleBinding"]["metadata"]["namespace"],
            "evalbench-test-namespace",
        )
        self.assertEqual(
            by_kind["RoleBinding"]["subjects"][0]["name"], "evalbench-test-ksa"
        )
        self.assertEqual(
            by_kind["RoleBinding"]["subjects"][0]["namespace"],
            "evalbench-test-namespace",
        )

        # Single-pass awk rendering must never chain KSA into CASE_KSA.
        swap_res = self._run(
            "rbac",
            KSA="evalbench-case-ksa",
            CASE_KSA="my-case-ksa",
        )
        self.assertEqual(swap_res.returncode, 0, swap_res.stderr)
        s2 = swap_res.stdout.index("<<'EOF'\n") + len("<<'EOF'\n")
        e2 = swap_res.stdout.index("\nEOF", s2)
        swap_docs = {
            d["kind"]: d
            for d in yaml.safe_load_all(swap_res.stdout[s2:e2]) if d
        }
        self.assertEqual(
            swap_docs["ServiceAccount"]["metadata"]["name"], "my-case-ksa"
        )
        self.assertEqual(
            swap_docs["RoleBinding"]["subjects"][0]["name"], "evalbench-case-ksa"
        )

        del_res = self._run(
            "delete", PROJECT="p", CLUSTER="c", LOCATION="us-central1-c"
        )
        self.assertEqual(del_res.returncode, 0, del_res.stderr)
        self.assertIn("node-pools delete evalbench-worker-pool-1", del_res.stdout)

        list_res = self._run(
            "list",
            PROJECT="p",
            CLUSTER="c",
            LOCATION="us-central1",
            KUBE_CONTEXT="list-ctx",
        )
        self.assertEqual(list_res.returncode, 0, list_res.stderr)
        self.assertIn("--context=list-ctx", list_res.stdout)
        self.assertIn(DEFAULT_POOL_LABEL, list_res.stdout)


class TestDeployPortability(unittest.TestCase):

    def test_deploy_files_contain_no_concrete_project_identities(self):
        # Static manifests, scripts, example config, and docs must stay
        # project-agnostic: only placeholder emails (<...>@<...>) and
        # placeholder GCS URIs (gs://<...>) are allowed.
        concrete_gsa = re.compile(
            r"[a-zA-Z0-9._-]+@[a-zA-Z0-9._-]+\.iam\.gserviceaccount\.com"
        )
        concrete_gcs = re.compile(r"gs://[a-zA-Z0-9._-]+")
        for path in (
            _WORKER_RBAC,
            _WORKER_POOLS_SH,
            *_EXAMPLE_CONFIGS.values(),
            _DOCS_FILE,
        ):
            with open(path, encoding="utf-8") as f:
                text = f.read()
            self.assertIsNone(
                concrete_gsa.search(text),
                f"Concrete GCP service account email found in {path}",
            )
            self.assertIsNone(
                concrete_gcs.search(text),
                f"Concrete gs:// bucket URI found in {path}",
            )


if __name__ == "__main__":
    unittest.main()
