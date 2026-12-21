"""The self-contained description of a single eval case.

An `EvalCaseSpec` is everything a fresh container needs to run one scenario and
score it: the scenario itself, the run config, and the model YAMLs the run
config points at. It is deliberately file-based (a flat set of small text
files) so it can be handed to a container as a Kubernetes ConfigMap, a bind
mount, or a temp directory without a second transport.
"""

from dataclasses import dataclass, field
from typing import Any, Optional
import copy
import json
import logging
import os
import re
import yaml

from util.config import is_yaml_env_expansion_enabled
from util.context import is_server_session_confinement_enabled
from util.safepath import (
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
    contained_path,
    open_confined_dir,
    read_confined_text,
    safe_session_path,
    validate_session_dir,
)

# Where the spec is mounted inside the case container.
CASE_DIR = "/etc/evalbench-case"

# Config keys whose value is a path to a model YAML. Each is inlined into the
# spec and rewritten to a container-local path.
MODEL_CONFIG_KEYS = frozenset({"model_config", "simulated_user_model_config"})

CONFIG_FILE = "config.yaml"
SCENARIO_FILE = "scenario.json"
META_FILE = "meta.json"

_MODEL_FILE_RE = re.compile(r"^model\.\d+\.yaml$")
_ENV_FILE_PREFIX = "envfile."
_RESOURCE_PREFIX = "res."
_UNSAFE_NAME_CHARS = re.compile(r"[^a-z0-9]+")
_UNSAFE_KEY_CHARS = re.compile(r"[^-._a-zA-Z0-9]+")

# Where the gRPC server materializes a session's uploaded resources
# (`util.sessionmgr.SESSION_RESOURCES_PATH`). `update_google3_relative_paths`
# rewrites every resource reference in the run config and model YAMLs to
# point here -- a volume on the eval server pod that case pods do not have.
SESSION_ROOTS = ("/tmp_sessions/", "/tmp_session_files/")
# Per-file cap for shipping a session resource in the spec ConfigMap. The
# whole ConfigMap is capped at 1 MiB; anything bigger belongs in the image.
MAX_SHIPPED_RESOURCE_BYTES = 256 * 1024

# Work dirs are re-rooted here: the host path from the dataset directory does
# not exist in a fresh container.
CONTAINER_WORK_DIR_ROOT = "/tmp/evalbench-work"

# Scenario keys needed to execute a case inside its container. Everything else
# (expected_trajectory, expected_skills, success_criteria, binary_rubric, or
# any custom golden fields) stays on the eval server for server-side scoring
# and is never mounted into `/etc/evalbench-case/scenario.json`.
POD_SCENARIO_KEYS = frozenset({
    "id",
    "starting_prompt",
    "max_turns",
    "env",
    "env_files",
    "resolved_work_dir",
    "eval_case_timeout",
    "prompt_id",
    "trial_index",
})

# Scorers that inspect the agent's local sandbox (`fake_home`) inside the case
# container and read no scenario answer keys. All other scorers run on the eval
# server against the trusted, unstripped scenario.
_ALWAYS_POD_SCORER_TYPES = frozenset({
    "dataform_compile",
    "dataform_run",
    "dbt_compile",
    "dbt_run",
})
_SANDBOX_OPTIONAL_POD_SCORER_TYPE = "skills_best_practices"
_POD_SCORER_TYPES = (
    _ALWAYS_POD_SCORER_TYPES | {_SANDBOX_OPTIONAL_POD_SCORER_TYPE}
)


def _needs_conversation_plan(scenario: dict) -> bool:
    """Returns True when a scenario can invoke SimulatedUser inside the pod."""
    raw = scenario.get("max_turns", 1)
    if isinstance(raw, bool):
        return False
    try:
        return int(raw) > 1
    except (TypeError, ValueError):
        return False


def _sanitize_scenario_for_pod(scenario: dict) -> dict:
    """Returns only the execution fields a case container needs."""
    allowed = set(POD_SCENARIO_KEYS)
    if _needs_conversation_plan(scenario):
        allowed.add("conversation_plan")
    return {
        key: copy.deepcopy(value)
        for key, value in scenario.items()
        if key in allowed
    }


# Built-in server-side scorers from `scorers.score.DEFAULT_SCORERS`. Matched
# before named-scorer `type` / nested-dict inspection so a built-in server
# scorer name is never misrouted into a case pod.
_BUILTIN_SERVER_SCORER_TYPES = frozenset({
    "exact_match",
    "recall_match",
    "set_match",
    "llmrater",
    "regexp_matcher",
    "returned_sql",
    "executable_sql",
    "trajectory_matcher",
    "skills_trajectory",
    "goal_completion",
    "behavioral_metrics",
    "parameter_analysis",
    "turn_count",
    "agent_steps",
    "end_to_end_latency",
    "tool_call_latency",
    "token_consumption",
    "tokens_processed",
    "effective_billed_tokens",
    "binary_rubric_scorer",
    "python_scorer",
    "dataform_cloud_compile",
    "dataform_cloud_run",
    "dataset_quality",
    "analytics_scorer",
})


def _pod_scorer_type_and_cfg(
    scorer_name: str, scorer_config: Any
) -> tuple[Optional[str], dict]:
    """Returns `(scorer_type, inner_cfg)` if the scorer needs pod `fake_home`."""
    cfg = scorer_config if isinstance(scorer_config, dict) else {}
    if cfg.get("delegated", False):
        return None, {}
    if scorer_name in _POD_SCORER_TYPES:
        return scorer_name, cfg
    if scorer_name in _BUILTIN_SERVER_SCORER_TYPES:
        return None, {}
    # Mirror `scorers.score.get_scorer_instance`: only inspect nested dicts
    # when `type` is falsy.
    target_type = cfg.get("type")
    if target_type:
        if isinstance(target_type, str) and target_type in _POD_SCORER_TYPES:
            return target_type, cfg
        return None, {}
    for pod_type in _POD_SCORER_TYPES:
        nested = cfg.get(pod_type)
        if isinstance(nested, dict):
            return pod_type, nested
    return None, {}


def is_pod_local_scorer(scorer_name: str, scorer_config: Any) -> bool:
    """Returns True when this scorer must run inside the case container."""
    if scorer_config is not None and not isinstance(
        scorer_config, (dict, bool)
    ):
        return False
    scorer_type, inner_cfg = _pod_scorer_type_and_cfg(
        scorer_name, scorer_config
    )
    if scorer_type is None:
        return False
    if scorer_type == _SANDBOX_OPTIONAL_POD_SCORER_TYPE:
        # Explicit `skills_dir` does not touch `fake_home` and runs on server.
        return not bool(inner_cfg.get("skills_dir"))
    return True


def partition_scorers(
    scorers: Optional[dict],
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Splits `config['scorers']` into `(pod_scorers, server_scorers)`."""
    if not isinstance(scorers, dict):
        return {}, {}
    pod_scorers: dict[str, Any] = {}
    server_scorers: dict[str, Any] = {}
    for name, cfg in scorers.items():
        if is_pod_local_scorer(name, cfg):
            pod_scorers[name] = cfg
        else:
            server_scorers[name] = cfg
    return pod_scorers, server_scorers


def expected_pod_comparators(pod_scorers: Optional[dict]) -> frozenset[str]:
    """Returns the exact `comparator` names allowed back from a case pod."""
    if not isinstance(pod_scorers, dict):
        return frozenset()
    names: set[str] = set()
    for scorer_name, cfg in pod_scorers.items():
        if scorer_name in _POD_SCORER_TYPES:
            names.add(scorer_name)
        elif (
            isinstance(cfg, dict)
            and isinstance(cfg.get("scorer_name"), str)
            and cfg["scorer_name"]
        ):
            names.add(cfg["scorer_name"])
        else:
            names.add(scorer_name)
    return frozenset(names)


def sanitize_case_id(case_id: str, max_len: int = 40) -> str:
    """Turns an arbitrary scenario id into a DNS-1123 safe name fragment."""
    slug = _UNSAFE_NAME_CHARS.sub("-", str(case_id).lower()).strip("-")
    if not slug:
        slug = "case"
    return slug[:max_len].strip("-") or "case"


@dataclass
class EvalCaseSpec:
    """One eval case, packaged for execution in a fresh container."""

    case_id: str
    job_id: str
    run_time_iso: str
    scenario: dict
    config: dict
    # Container-relative filename -> YAML text, for every model config the run
    # config references.
    model_files: dict[str, str] = field(default_factory=dict)
    # Declared `env_files` for the scenario, name -> content.
    env_files: dict[str, str] = field(default_factory=dict)
    # Session-uploaded files the config or model YAMLs reference, shipped
    # alongside them. Container-relative filename -> content.
    resource_files: dict[str, str] = field(default_factory=dict)
    # Whether the case container may expand !ENV tags in YAML configs.
    allow_yaml_env: bool = True

    @classmethod
    def build(
        cls,
        scenario: dict,
        config: dict,
        job_id: str,
        run_time_iso: str,
        session_dir: Optional[str] = None,
        allowed_root: Optional[str] = None,
    ) -> "EvalCaseSpec":
        """Packages `scenario` plus everything the run config depends on.

        `session_dir` is the directory whose `env_files/` subdirectory holds
        the scenario's declared env files (the parent of the generator's
        sandbox home). When None, env files are not shipped.

        When `allowed_root` is set, every model config, shipped session
        resource, env file, and `resolved_work_dir` probe is confined strictly
        inside `allowed_root`. When server session confinement is enabled,
        omitting `allowed_root` raises `SessionConfinementContextError`.
        """
        if allowed_root is None and is_server_session_confinement_enabled():
            raise SessionConfinementContextError(
                "session directory confinement is required in server mode"
            )
        if allowed_root is not None:
            validate_session_dir(allowed_root)

        case_id = str(scenario.get("id") or "case")
        child_config = copy.deepcopy(config)

        # The child must not try to containerize again.
        child_config.pop("containerization", None)
        # The child gets its scenario directly; it never loads the dataset.
        child_config.pop("dataset_config", None)
        # Setup/teardown are run once per *run* by the caller that owns the
        # shared fixtures. Re-running them in every case container would race
        # N ways and tear down state other in-flight cases still need.
        child_config.pop("set_up_script", None)
        child_config.pop("tear_down_script", None)
        # One scenario per container: in-process fan-out and multi-trial loops
        # happen in the dispatcher (one container per trial), never inside the
        # pod where they would re-multiply trials or compete for CPU.
        child_config.pop("num_trials", None)
        child_config["runners"] = {
            **(child_config.get("runners") or {}), "agent_runners": 1}

        # Only sandbox-filesystem scorers (which need pod-local `fake_home` and
        # read no answer keys) travel to the pod; all other scorers run on the
        # eval server against the unstripped scenario. Always keep a dict
        # because `scorers.score.compare` indexes `experiment_config["scorers"]`.
        pod_scorers, _ = partition_scorers(child_config.get("scorers"))
        child_config["scorers"] = pod_scorers

        model_files: dict[str, str] = {}
        _inline_model_configs(
            child_config, model_files, allowed_root=allowed_root
        )

        # Anything else pointing into the session volume -- a skills_dir in a
        # model YAML, a rubric file in a scorer block -- would silently not
        # exist in the case pod, and the case would be scored as if the
        # agent, not the harness, had failed.
        shipper = _ResourceShipper(allowed_root=allowed_root)
        shipper.ship_tree(child_config)
        for name in list(model_files):
            model_files[name] = shipper.ship_yaml(model_files[name])
        if shipper.unshippable:
            if shipper.has_confinement_error:
                exc_cls = SessionPathConfinementError
            elif shipper.has_size_error:
                exc_cls = ConfinedFileTooLargeError
            else:
                exc_cls = ValueError
            raise exc_cls(
                f"Containerized case {case_id} references session resources "
                f"that cannot be shipped to its container: "
                f"{shipper.unshippable}. "
                f"Only regular UTF-8 text files up to "
                f"{MAX_SHIPPED_RESOURCE_BYTES // 1024} KiB travel with the "
                f"case spec. Upload regular UTF-8 files under the session "
                f"directory, bake non-model fixture assets into the eval "
                f"server image, or use a git URL instead -- or run this suite "
                f"with `containerization.enabled: false`.")

        child_scenario = _sanitize_scenario_for_pod(scenario)
        _rewrite_work_dir(child_scenario, case_id, allowed_root=allowed_root)

        env_files = _collect_env_files(
            child_scenario, session_dir, allowed_root=allowed_root
        )

        return cls(
            case_id=case_id,
            job_id=job_id,
            run_time_iso=run_time_iso,
            scenario=child_scenario,
            config=child_config,
            model_files=model_files,
            env_files=env_files,
            resource_files=shipper.files,
            allow_yaml_env=is_yaml_env_expansion_enabled(),
        )

    def to_files(self) -> dict[str, str]:
        """Renders the spec as flat `filename -> text`.

        Keys are ConfigMap-safe (`[-._a-zA-Z0-9]+`) and mount as plain files in
        a single directory.
        """
        files = {
            CONFIG_FILE: yaml.safe_dump(self.config, sort_keys=False),
            SCENARIO_FILE: json.dumps(self.scenario, indent=2, default=str),
            META_FILE: json.dumps(
                {
                    "case_id": self.case_id,
                    "job_id": self.job_id,
                    "run_time": self.run_time_iso,
                    "env_files": sorted(self.env_files),
                    "allow_yaml_env": self.allow_yaml_env,
                },
                indent=2,
            ),
        }
        files.update(self.model_files)
        files.update(self.resource_files)
        for name, content in self.env_files.items():
            files[_env_file_key(name)] = content
        return files

    @property
    def size_bytes(self) -> int:
        return sum(len(v.encode("utf-8")) for v in self.to_files().values())

    def write_to_dir(self, target_dir: str) -> str:
        os.makedirs(target_dir, exist_ok=True)
        for name, content in self.to_files().items():
            with open(os.path.join(target_dir, name), "w", encoding="utf-8") as f:
                f.write(content)
        return target_dir

    @classmethod
    def load_from_dir(cls, case_dir: str) -> "EvalCaseSpec":
        """Reads back a spec written by `write_to_dir` / mounted as a ConfigMap."""
        with open(os.path.join(case_dir, CONFIG_FILE), encoding="utf-8") as f:
            config = yaml.safe_load(f) or {}
        with open(os.path.join(case_dir, SCENARIO_FILE), encoding="utf-8") as f:
            scenario = json.load(f)

        meta = {}
        meta_path = os.path.join(case_dir, META_FILE)
        if os.path.exists(meta_path):
            with open(meta_path, encoding="utf-8") as f:
                meta = json.load(f)

        # `_env_file_key` flattens `/` to `__`, which is not reversible on its
        # own. meta.json carries the original names, so recover them from
        # there and only fall back to the flattened key if meta is missing.
        original_names = {
            _env_file_key(name): name for name in (meta.get("env_files") or [])
        }

        model_files, env_files, resource_files = {}, {}, {}
        for name in sorted(os.listdir(case_dir)):
            path = os.path.join(case_dir, name)
            if not os.path.isfile(path):
                continue
            if _MODEL_FILE_RE.match(name):
                with open(path, encoding="utf-8") as f:
                    model_files[name] = f.read()
            elif name.startswith(_RESOURCE_PREFIX):
                with open(path, encoding="utf-8") as f:
                    resource_files[name] = f.read()
            elif name.startswith(_ENV_FILE_PREFIX):
                key = original_names.get(name, name[len(_ENV_FILE_PREFIX):])
                with open(path, encoding="utf-8") as f:
                    env_files[key] = f.read()

        return cls(
            case_id=meta.get("case_id") or str(scenario.get("id") or "case"),
            job_id=meta.get("job_id", ""),
            run_time_iso=meta.get("run_time", ""),
            scenario=scenario,
            config=config,
            model_files=model_files,
            env_files=env_files,
            resource_files=resource_files,
            allow_yaml_env=bool(meta.get("allow_yaml_env", True)),
        )

    def resolve_model_paths(self, case_dir: str) -> dict:
        """Returns `config` with model paths pointed at `case_dir`.

        `build` rewrites them to `CASE_DIR`; a caller that mounted the spec
        somewhere else (a temp dir in tests, a bind mount) re-anchors them here.
        References *inside* model YAMLs to shipped resources are not
        re-anchored: they assume the spec is mounted at `CASE_DIR`, as it
        always is in a case pod.
        """
        config = copy.deepcopy(self.config)
        if os.path.abspath(case_dir) != os.path.abspath(CASE_DIR):
            _reanchor_paths(config, case_dir)
        return config


def _env_file_key(name: str) -> str:
    """ConfigMap key for an env file, with `/` flattened to `__`."""
    return _ENV_FILE_PREFIX + name.replace("/", "__")


def _inline_model_configs(
    node: Any,
    model_files: dict[str, str],
    allowed_root: Optional[str] = None,
) -> None:
    """Replaces every model-config path in `node` with an inlined copy.

    Walks the whole config, so scorer-level `model_config` keys (goal_completion,
    behavioral_metrics, ...) are picked up alongside the top-level ones. The
    same path referenced twice is inlined once.
    """
    seen: dict[str, str] = {}

    def visit(obj: Any) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if key in MODEL_CONFIG_KEYS and isinstance(value, str) and value:
                    obj[key] = _inline_one(
                        value, model_files, seen, allowed_root=allowed_root
                    )
                else:
                    visit(value)
        elif isinstance(obj, list):
            for item in obj:
                visit(item)

    visit(node)


def _inline_one(
    path: str,
    model_files: dict[str, str],
    seen: dict[str, str],
    allowed_root: Optional[str] = None,
) -> str:
    if allowed_root is not None:
        try:
            key = safe_session_path(allowed_root, path)
        except SessionPathConfinementError as e:
            raise SessionPathConfinementError(
                f"{path} (outside session directory)"
            ) from e
        if key in seen:
            return seen[key]
        try:
            content = read_confined_text(
                allowed_root, path, max_bytes=MAX_SHIPPED_RESOURCE_BYTES
            )
        except (SessionPathConfinementError, IsADirectoryError) as e:
            raise SessionPathConfinementError(
                f"{path} (outside session directory)"
            ) from e
        except ConfinedFileTooLargeError as e:
            raise ConfinedFileTooLargeError(
                f"{path} (exceeds {MAX_SHIPPED_RESOURCE_BYTES} bytes)"
            ) from e
        except UnicodeDecodeError as e:
            raise ValueError(f"{path} (binary)") from e
        except FileNotFoundError:
            logging.warning(
                "Model config %r is not a readable file; leaving it "
                "unresolved in the containerized case spec.", path)
            return path
    else:
        key = os.path.abspath(path)
        if key in seen:
            return seen[key]
        if not os.path.isfile(path):
            # Not a readable path (already container-local, or a URI the child
            # resolves itself). Leave it alone rather than guessing.
            logging.warning(
                "Model config %r is not a readable file; leaving it "
                "unresolved in the containerized case spec.", path)
            return path
        with open(path, encoding="utf-8") as f:
            content = f.read()
    filename = f"model.{len(model_files)}.yaml"
    model_files[filename] = content
    container_path = os.path.join(CASE_DIR, filename)
    seen[key] = container_path
    return container_path


def _reanchor_paths(node: Any, case_dir: str) -> None:
    """Points every `CASE_DIR/<file>` string in `node` at `case_dir` instead."""
    def visit(obj: Any) -> None:
        if isinstance(obj, dict):
            for key, value in obj.items():
                if isinstance(value, str) and os.path.dirname(value) == CASE_DIR:
                    obj[key] = os.path.join(case_dir, os.path.basename(value))
                else:
                    visit(value)
        elif isinstance(obj, list):
            for i, item in enumerate(obj):
                if isinstance(item, str) and os.path.dirname(item) == CASE_DIR:
                    obj[i] = os.path.join(case_dir, os.path.basename(item))
                else:
                    visit(item)

    visit(node)


class _ResourceShipper:
    """Copies session-volume files a config refers to into the case spec.

    Rewrites each reference to the shipped copy's `CASE_DIR` path, and
    records references it cannot ship so the caller can refuse the case.
    """

    def __init__(self, allowed_root: Optional[str] = None) -> None:
        self._allowed_root = allowed_root
        self.files: dict[str, str] = {}
        self.unshippable: list[str] = []
        self.has_confinement_error = False
        self.has_size_error = False
        self._shipped: dict[str, str] = {}
        roots = list(SESSION_ROOTS)
        if allowed_root is not None:
            norm_root = validate_session_dir(allowed_root)
            prefix = norm_root + os.sep
            if prefix not in roots:
                roots.append(prefix)
            # Match canonical parent-symlink paths for the same session dir,
            # without following a symlinked `allowed_root` itself.
            if not os.path.islink(norm_root):
                real_root = os.path.realpath(norm_root)
                real_prefix = real_root + os.sep
                if (
                    real_root != norm_root
                    and real_root != os.path.dirname(real_root)
                    and real_prefix not in roots
                ):
                    roots.append(real_prefix)
            self._bare_roots = frozenset(
                r.rstrip("/") for r in roots if r.rstrip("/")
            )
            self._yaml_markers = tuple(sorted(self._bare_roots))
        else:
            self._bare_roots = frozenset()
            self._yaml_markers = tuple(roots)
        self._roots = tuple(roots)

    def _is_session_path(self, value: str) -> bool:
        if value.startswith(self._roots):
            return True
        if self._allowed_root is None:
            return False
        candidate = "/" + value.lstrip("/") if value.startswith("//") else value
        if candidate.startswith(self._roots):
            return True
        return candidate.rstrip("/") in self._bare_roots

    def _record_confinement_error(self, path: str) -> None:
        self.has_confinement_error = True
        self.unshippable.append(f"{path} (outside session directory)")

    def ship_tree(self, node: Any) -> bool:
        """Rewrites session paths throughout `node`. Returns if any changed."""
        if isinstance(node, dict):
            keys = list(node)
        elif isinstance(node, list):
            keys = range(len(node))
        else:
            return False
        changed = False
        for key in keys:
            value = node[key]
            if isinstance(value, str) and self._is_session_path(value):
                node[key] = self._ship(value)
                changed |= node[key] != value
            else:
                changed |= self.ship_tree(value)
        return changed

    def ship_yaml(self, text: str) -> str:
        """`ship_tree` for a YAML document held as text."""
        if not any(marker in text for marker in self._yaml_markers):
            return text  # Keep the operator's YAML byte-for-byte.
        data = yaml.safe_load(text)
        if not self.ship_tree(data):
            return text
        return yaml.safe_dump(data, sort_keys=False)

    def _ship(self, path: str) -> str:
        if self._allowed_root is not None:
            return self._ship_confined(path)
        if path in self._shipped:
            return self._shipped[path]
        if not os.path.exists(path):
            # Not an uploaded resource -- e.g. a sandbox path a generator
            # creates at runtime. Nothing to ship.
            return path
        if not os.path.isfile(path):
            self.unshippable.append(f"{path} (directory)")
            return path
        size = os.path.getsize(path)
        if size > MAX_SHIPPED_RESOURCE_BYTES:
            self.unshippable.append(f"{path} ({size} bytes)")
            return path
        try:
            with open(path, encoding="utf-8") as f:
                content = f.read()
        except UnicodeDecodeError:
            self.unshippable.append(f"{path} (binary)")
            return path
        return self._store(path, path, content)

    def _ship_confined(self, path: str) -> str:
        assert self._allowed_root is not None
        if path.endswith(("/", os.sep)):
            try:
                fd = open_confined_dir(self._allowed_root, path)
            except FileNotFoundError:
                return path
            except SessionPathConfinementError:
                self._record_confinement_error(path)
                return path
            os.close(fd)
            self.unshippable.append(f"{path} (directory)")
            return path
        try:
            canonical = safe_session_path(
                self._allowed_root, path, allow_directory=True
            )
        except SessionPathConfinementError:
            self._record_confinement_error(path)
            return path
        if canonical in self._shipped:
            return self._shipped[canonical]
        try:
            content = read_confined_text(
                self._allowed_root,
                path,
                max_bytes=MAX_SHIPPED_RESOURCE_BYTES,
            )
        except SessionPathConfinementError:
            self._record_confinement_error(path)
            return path
        except FileNotFoundError:
            # Not an uploaded resource -- e.g. a sandbox path strictly inside
            # the session directory that a generator creates at runtime.
            return path
        except IsADirectoryError:
            self.unshippable.append(f"{path} (directory)")
            return path
        except ConfinedFileTooLargeError:
            self.has_size_error = True
            self.unshippable.append(
                f"{path} (exceeds {MAX_SHIPPED_RESOURCE_BYTES} bytes)"
            )
            return path
        except UnicodeDecodeError:
            self.unshippable.append(f"{path} (binary)")
            return path
        return self._store(canonical, canonical, content)

    def _store(self, cache_key: str, basename_src: str, content: str) -> str:
        name = (f"{_RESOURCE_PREFIX}{len(self.files)}."
                f"{_UNSAFE_KEY_CHARS.sub('-', os.path.basename(basename_src))}")
        self.files[name] = content
        self._shipped[cache_key] = os.path.join(CASE_DIR, name)
        return self._shipped[cache_key]


def _rewrite_work_dir(
    scenario: dict,
    case_id: str,
    allowed_root: Optional[str] = None,
) -> None:
    """Re-roots `resolved_work_dir` to a path that exists in the container.

    The dataset loader resolves `work_dir` against the dataset directory on the
    orchestrator's filesystem. That path is meaningless in a fresh container,
    and its *contents* are not shipped -- a scenario that relies on fixture
    files in its work dir needs them baked into the image or mounted, so warn
    loudly rather than silently handing the agent an empty directory.
    """
    original = scenario.get("resolved_work_dir")
    if not original:
        return
    scenario["resolved_work_dir"] = os.path.join(
        CONTAINER_WORK_DIR_ROOT, sanitize_case_id(case_id))
    if allowed_root is not None:
        try:
            fd = open_confined_dir(allowed_root, original)
        except (FileNotFoundError, SessionPathConfinementError, OSError):
            return
        try:
            with os.scandir(fd) as it:
                has_contents = any(it)
        except OSError:
            has_contents = False
        finally:
            os.close(fd)
    else:
        try:
            if os.path.isdir(original):
                with os.scandir(original) as it:
                    has_contents = any(it)
            else:
                has_contents = False
        except (OSError, ValueError):
            has_contents = False
    if has_contents:
        logging.warning(
            "Scenario %s work_dir %s is not empty, but its contents are not "
            "shipped to the case container; the agent will see an empty %s. "
            "Bake the fixtures into the case image or mount them into the "
            "worker pool.",
            case_id, original, scenario["resolved_work_dir"],
        )


def _collect_env_files(
    scenario: dict,
    session_dir: Optional[str],
    allowed_root: Optional[str] = None,
) -> dict[str, str]:
    declared = scenario.get("env_files") or []
    if not declared:
        return {}
    if not session_dir:
        logging.warning(
            "Scenario %s declares env_files %s but no session directory is "
            "available to read them from; they will be missing in the case "
            "container.", scenario.get("id"), declared)
        return {}

    collected: dict[str, str] = {}
    env_dir = os.path.join(session_dir, "env_files")
    for name in declared:
        # The scenario comes from the dataset, so the name is untrusted.
        try:
            src = contained_path(env_dir, name)
        except ValueError as e:
            logging.warning(
                "Skipped an env file of containerized case %s: %s",
                scenario.get("id"), e)
            continue
        if allowed_root is not None:
            candidate = os.path.join(env_dir, name)
            try:
                collected[name] = read_confined_text(
                    allowed_root,
                    candidate,
                    max_bytes=MAX_SHIPPED_RESOURCE_BYTES,
                )
            except (FileNotFoundError, IsADirectoryError):
                logging.warning(
                    "Declared env file not found for containerized case %s: %s",
                    scenario.get("id"), candidate)
            except ConfinedFileTooLargeError as e:
                raise ConfinedFileTooLargeError(
                    f"Declared env file {name!r} for containerized case "
                    f"{scenario.get('id')} exceeds "
                    f"{MAX_SHIPPED_RESOURCE_BYTES} bytes."
                ) from e
            except UnicodeDecodeError:
                raise
            except ValueError as e:
                logging.warning(
                    "Skipped an env file of containerized case %s: %s",
                    scenario.get("id"), e)
            continue
        if not os.path.isfile(src):
            logging.warning(
                "Declared env file not found for containerized case %s: %s",
                scenario.get("id"), src)
            continue
        with open(src, encoding="utf-8") as f:
            collected[name] = f.read()
    return collected
