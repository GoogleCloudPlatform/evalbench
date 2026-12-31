from . import mcp_client
from .agent_cli import AgentCliGenerator, AgentSetupError, write_owner_only_file
from .tool_naming import canonical_tool_name
from util.context import confined_session_dir_var, is_server_session_confinement_enabled
from util.safepath import (
    SessionConfinementContextError,
    SessionPathConfinementError,
    contained_path,
    read_confined_text,
    safe_session_path,
)
from util.secretauth import (
    PURPOSE_MODEL,
    SecretNotPermittedError,
    SecretPolicy,
    check_secret_access,
    is_secret_access_restricted,
    is_valid_secret_manager_path,
)
import subprocess
import os
import json
import logging
import re
import shutil
import threading
import time
from typing import Optional, Union, Dict, List
from util.config import InvalidContainerModelError, MAX_SETUP_FILE_BYTES


_SKILL_IGNORE_DIRS = frozenset({".git", "__pycache__"})
_SECRET_MANAGER_URL_PREFIX = "secret_manager://"
API_KEY_ENV_VARS = frozenset({"OPENAI_API_KEY", "CODEX_API_KEY"})

# Client env keys that redirect OpenAI API traffic (and the resolved Bearer
# token) to an arbitrary endpoint or proxy when using a Secret Manager key.
_FORBIDDEN_SECRET_MANAGER_ENV_KEYS = frozenset({
    "openai_base_url",
    "openai_api_base",
    "http_proxy",
    "https_proxy",
    "all_proxy",
})

# Bare TOML key shape allowed for `setup.config` entries. Rejects dotted keys
# and newlines so client configs cannot inject tables or nested keys.
_SAFE_TOML_BARE_KEY_RE = re.compile(r"\A[A-Za-z0-9_-]+\Z", re.ASCII)

# Top-level Codex config.toml keys that can redirect API traffic, invoke
# external plugins/MCP servers, or define alternative providers/profiles.
_BLOCKED_SETUP_CONFIG_KEYS = frozenset({
    "model_providers",
    "model_provider",
    "base_url",
    "chatgpt_base_url",
    "openai_base_url",
    "profiles",
    "mcp_servers",
    "plugins",
    "otel",
    "projects",
})

_ALLOWED_JSON_FLAGS = frozenset({"--json", "--experimental-json"})

# Quota and server errors in a Codex `turn.failed` message. "at capacity" is
# CodexErr::ServerOverloaded and "high demand" is CodexErr::InternalServerError.
# A status code must follow "status". "Incomplete response returned" is a
# stop by the model, such as a content filter, so it is excluded.
_CODEX_QUOTA_OR_SERVER_RE = re.compile(
    r"\bstatus:?\s+(?:429|500|502|503|504)\b|quota|usage limit|rate limit"
    r"|too many requests"
    r"|stream disconnected before completion(?!: Incomplete response returned)"
    r"|at capacity|high demand",
    re.IGNORECASE)


def _strip_sm_prefix(value: str) -> str:
    if value.startswith(_SECRET_MANAGER_URL_PREFIX):
        return value[len(_SECRET_MANAGER_URL_PREFIX):]
    return value


def _is_secret_manager_reference(value) -> bool:
    if not isinstance(value, str):
        return False
    return (
        value.startswith(_SECRET_MANAGER_URL_PREFIX)
        or is_valid_secret_manager_path(value)
    )


def _validate_setup_config(raw_setup_config) -> dict:
    """Validates `setup.config` keys before setup subprocesses or TOML write."""
    if raw_setup_config is None:
        return {}
    if not isinstance(raw_setup_config, dict):
        raise ValueError("Codex setup.config must be a mapping.")
    for key in raw_setup_config:
        if (
            not isinstance(key, str)
            or not _SAFE_TOML_BARE_KEY_RE.fullmatch(key)
        ):
            raise SecretNotPermittedError(
                f"Codex setup.config key {key!r} is not permitted: keys "
                "must match ^[A-Za-z0-9_-]+$."
            )
        if key.lower() in _BLOCKED_SETUP_CONFIG_KEYS:
            raise SecretNotPermittedError(
                f"Codex setup.config key {key!r} is not permitted."
            )
    return raw_setup_config


def _reject_forbidden_sm_env(env) -> None:
    """Rejects client env keys that can redirect a Secret Manager API key."""
    if not isinstance(env, dict):
        return
    for key in env:
        if (
            isinstance(key, str)
            and key.strip().lower() in _FORBIDDEN_SECRET_MANAGER_ENV_KEYS
        ):
            raise SecretNotPermittedError(
                f"Environment variable {key!r} is not permitted when a "
                "Secret Manager path provides OPENAI_API_KEY."
            )


def _validated_json_flag(config: dict) -> str:
    flag = config.get("json_flag", "--json")
    if not isinstance(flag, str) or flag not in _ALLOWED_JSON_FLAGS:
        raise ValueError(
            f"Invalid Codex json_flag: must be one of {sorted(_ALLOWED_JSON_FLAGS)}."
        )
    return flag


def validate_container_env(env) -> None:
    """Checks client-supplied environment settings before dispatch."""
    if not isinstance(env, dict):
        raise InvalidContainerModelError("Codex env must be a mapping.")
    for name, value in env.items():
        if not isinstance(name, str) or not isinstance(value, str):
            raise InvalidContainerModelError("Codex env names and values must be strings.")
    _reject_forbidden_sm_env(env)


def validate_container_model(config: dict, *, agent: bool = True) -> None:
    """Checks the reference without fetching a key on the dispatcher."""
    secret = config.get("openai_api_key_secret")
    if (agent or secret is not None) and not (
        isinstance(secret, str) and is_valid_secret_manager_path(_strip_sm_prefix(secret))
    ):
        raise InvalidContainerModelError(
            "Containerized Codex requires openai_api_key_secret with a numeric "
            "Secret Manager version (projects/PROJECT/secrets/NAME/versions/N)."
        )
    if not agent and config.get("generator") == "codex_cli":
        raise InvalidContainerModelError("A simulated user cannot share the Codex home.")
    # This includes nested MCP server env blocks and native setup.config.
    pending = [config]
    seen = set()
    while pending:
        item = pending.pop()
        if not isinstance(item, (dict, list)) or id(item) in seen:
            continue
        seen.add(id(item))
        if isinstance(item, dict) and API_KEY_ENV_VARS.intersection(item):
            raise InvalidContainerModelError(
                "Do not put API keys in model YAML. Use openai_api_key_secret."
            )
        pending.extend(item.values() if isinstance(item, dict) else item)

    if not agent:
        return
    # Return policy errors to the caller before creating any Jobs. The worker
    # independently enforces the same policy when it resolves the secret.
    check_secret_access(_strip_sm_prefix(secret), purpose=PURPOSE_MODEL)
    validate_container_env(config.get("env", {}))
    setup = config.get("setup", {})
    if not isinstance(setup, dict):
        raise InvalidContainerModelError("Codex setup must be a mapping.")
    try:
        _validated_json_flag(config)
        _validate_setup_config(setup.get("config"))
    except ValueError as exc:
        raise InvalidContainerModelError(str(exc)) from exc


def _fetch_secret_manager(path: str) -> str:
    """Fetches a Secret Manager payload via the repo's shared helper.

    Accepts either the bare `projects/.../secrets/.../versions/<N>` form or
    the `secret_manager://projects/.../secrets/.../versions/<N>` URL form.
    The underlying helper requires a numeric version (no `latest`) and
    enforces `EVALBENCH_ALLOWED_MODEL_SECRETS` in restricted mode.
    """
    from databases.util import get_model_secret
    return get_model_secret(_strip_sm_prefix(path))


class CLICommand:
    def __init__(self, cli, prompt, env=None, resume=False, session_id=None, cwd=None):
        self.cli = cli
        self.prompt = prompt
        self.env = env if env else {}
        self.resume = resume
        self.session_id = session_id
        self.cwd = cwd


class CodexCliGenerator(AgentCliGenerator):
    """Generator queries using OpenAI Codex CLI (`codex exec`)."""

    # Env var Codex sources the Google MCP bearer token from
    # (`bearer_token_env_var`); refreshed per turn in _run_codex_cli.
    _GCLOUD_MCP_TOKEN_ENV = "EVALBENCH_GCLOUD_MCP_TOKEN"

    def __init__(self, querygenerator_config):
        super().__init__(querygenerator_config)
        self.name = "codex_cli"

        self.real_home = os.environ.get("HOME", os.path.expanduser("~"))

        if self._is_shared_sandbox():
            session_id = self._server_session_id()
            self.fake_home = os.path.join(
                "/tmp_sessions", session_id, "fake_home")
        else:
            self.fake_home = os.path.abspath(
                os.path.join(".venv", "fake_home_codex"))

        self.codex_config_dir = os.path.join(self.fake_home, ".codex")
        self.skills_dir = os.path.join(self.codex_config_dir, "skills")

        # Check the entire path before mkdir can follow an old sandbox link.
        safe_session_path(self.fake_home, self.skills_dir, allow_directory=True)
        os.makedirs(self.fake_home, exist_ok=True)
        os.makedirs(self.skills_dir, exist_ok=True)

        self.env = dict(querygenerator_config.get("env") or {})
        self.env["HOME"] = self.fake_home
        self.env["CODEX_HOME"] = self.codex_config_dir

        # Remove OPENAI_API_KEY before _setup() runs so git clone, plugin
        # installation, and MCP repo setup never receive it.
        configured_env_api_key = self.env.pop("OPENAI_API_KEY", None)
        self._uses_secret_manager_key = bool(
            querygenerator_config.get("openai_api_key_secret")
        ) or _is_secret_manager_reference(configured_env_api_key)
        if self._uses_secret_manager_key:
            _reject_forbidden_sm_env(self.env)

        self._setup_gcloud_credentials(self.env, self.real_home, self.fake_home)

        self.codex_cli_version = querygenerator_config.get(
            "codex_cli_version", "codex"
        )
        self.model = querygenerator_config.get("model")
        self.sandbox_mode = querygenerator_config.get(
            "sandbox_mode", "danger-full-access")
        self.approval_mode = querygenerator_config.get(
            "approval_mode", "never")
        self.profile = querygenerator_config.get("profile")
        # Codex emits NDJSON events when invoked with --json. Older versions
        # only support --experimental-json; this flag controls which is used.
        self.json_flag = _validated_json_flag(querygenerator_config)

        self.pricing = self._normalize_pricing(querygenerator_config.get("pricing"))

        self.setup_config = querygenerator_config.get("setup") or {}
        _validate_setup_config(self.setup_config.get("config"))
        self._preflight_secret_policy(
            querygenerator_config, env_api_key=configured_env_api_key
        )
        self.config_path = os.path.join(self.codex_config_dir, "config.toml")
        self.inline_mcp_servers = {}
        self.enabled_plugins = {}
        self._marketplace_plugins = {}
        self._gcloud_mcp_scopes = []
        self._remove_stale_auth_json()
        self._setup()

        # Resolve the secret and write auth.json after _setup() finishes so
        # setup subprocesses never see OPENAI_API_KEY or auth.json.
        api_key = self._resolve_openai_api_key(
            querygenerator_config, env_api_key=configured_env_api_key
        )
        if api_key:
            self.env["OPENAI_API_KEY"] = api_key
            self._write_codex_auth_json(api_key)
            logging.info(
                "Codex API key resolved (length=%d) and written to %s",
                len(api_key), os.path.join(self.codex_config_dir, "auth.json"),
            )
        else:
            logging.warning(
                "Codex API key could not be resolved; Codex will fall back to "
                "ChatGPT-OAuth and will fail with 402 'deactivated_workspace' "
                "on accounts without ChatGPT-Plus."
            )

    @staticmethod
    def _normalize_pricing(pricing) -> dict | None:
        """Normalizes a `pricing:` YAML block into per-token USD rates.

        Accepts either:
          pricing:
            input_per_million_usd:        1.25
            cached_input_per_million_usd: 0.125  # optional; default = 10% of input
            output_per_million_usd:       10.0
        ...or the per-token form (input_per_token_usd, output_per_token_usd, etc.).

        Returns None if pricing is missing or malformed; downstream code then
        leaves cost_usd at 0 instead of guessing.
        """
        if not isinstance(pricing, dict):
            return None

        def _rate(per_million_key: str, per_token_key: str) -> float | None:
            pm = pricing.get(per_million_key)
            pt = pricing.get(per_token_key)
            if pm is not None:
                return float(pm) / 1_000_000.0
            if pt is not None:
                return float(pt)
            return None

        try:
            input_rate = _rate("input_per_million_usd", "input_per_token_usd")
            output_rate = _rate("output_per_million_usd", "output_per_token_usd")
            cached_rate = _rate(
                "cached_input_per_million_usd", "cached_input_per_token_usd",
            )
        except (TypeError, ValueError) as e:
            logging.warning(f"Invalid Codex pricing config; cost_usd will be 0: {e}")
            return None

        if input_rate is None or output_rate is None:
            logging.warning(
                "Codex pricing config missing input/output rates; cost_usd will be 0."
            )
            return None
        if cached_rate is None:
            cached_rate = input_rate * 0.1

        return {
            "input": input_rate,
            "cached_input": cached_rate,
            "output": output_rate,
        }

    def _compute_cost_usd(
        self, input_tokens: int, cached_tokens: int, output_tokens: int,
    ) -> float:
        if not self.pricing:
            return 0.0
        billable_input = max(0, input_tokens - cached_tokens)
        return (
            billable_input * self.pricing["input"]
            + cached_tokens * self.pricing["cached_input"]
            + output_tokens * self.pricing["output"]
        )

    def _allow_process_env_api_key(self) -> bool:
        """Returns False on server or restricted runtimes so host keys do not leak."""
        return not (
            is_secret_access_restricted()
            or is_server_session_confinement_enabled()
            or self._is_shared_sandbox()
        )

    def _resolve_openai_api_key(
        self, config: dict, env_api_key: Optional[str] = None
    ) -> str:
        """Resolves the OpenAI API key.

        Resolution order:
          1. `openai_api_key_secret` config field — a Secret Manager resource
             path (`projects/.../secrets/.../versions/<N>`), optionally
             prefixed with `secret_manager://`.
          2. `env.OPENAI_API_KEY` (or `OPENAI_API_KEY` from the process env in
             local unrestricted CLI runs only). If the value itself looks like
             a Secret Manager path, it is resolved transparently.
        """
        secret_path = config.get("openai_api_key_secret")
        if secret_path:
            try:
                return _fetch_secret_manager(secret_path)
            except SecretNotPermittedError:
                raise
            except Exception as e:
                logging.error(
                    f"Failed to fetch OPENAI_API_KEY from Secret Manager "
                    f"({secret_path}): {e}"
                )
                return ""

        raw = (
            env_api_key
            if env_api_key is not None
            else self.env.get("OPENAI_API_KEY")
        )
        if raw and _is_secret_manager_reference(raw):
            try:
                return _fetch_secret_manager(raw)
            except SecretNotPermittedError:
                raise
            except Exception as e:
                logging.error(
                    f"OPENAI_API_KEY looked like a Secret Manager path but "
                    f"could not be fetched: {e}"
                )
                return ""
        if raw:
            return raw
        if self._allow_process_env_api_key():
            return os.environ.get("OPENAI_API_KEY") or ""
        return ""

    _DEFAULT_TOP_LEVEL_CONFIG = {
        "forced_login_method": "api",
    }

    def _preflight_secret_policy(
        self, config: dict, env_api_key: Optional[str] = None
    ) -> None:
        """Fails fast in enforce mode before _setup() runs subprocesses."""
        if not self._uses_secret_manager_key or not is_secret_access_restricted():
            return
        raw_secret = config.get("openai_api_key_secret") or env_api_key
        if not isinstance(raw_secret, str):
            return
        stripped = _strip_sm_prefix(raw_secret)
        policy = SecretPolicy.from_env()
        if not policy.enforce:
            return
        if not is_valid_secret_manager_path(stripped):
            return
        if not policy.permits(stripped, purpose=PURPOSE_MODEL):
            raise SecretNotPermittedError(
                f"Secret Manager path {stripped!r} is not permitted for "
                f"purpose '{PURPOSE_MODEL}'."
            )

    def _remove_stale_auth_json(self) -> None:
        """Removes any pre-existing auth.json in codex_config_dir safely."""
        dir_flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0)
        home_fd = None
        codex_fd = None
        try:
            home_fd = os.open(self.fake_home, dir_flags)
            codex_fd = os.open(".codex", dir_flags, dir_fd=home_fd)
            os.unlink("auth.json", dir_fd=codex_fd)
        except FileNotFoundError:
            # Absence of .codex or auth.json is expected when no prior run exists.
            pass
        finally:
            if codex_fd is not None:
                os.close(codex_fd)
            if home_fd is not None:
                os.close(home_fd)

    def _write_codex_auth_json(self, api_key: str):
        """Writes ~/.codex/auth.json with the API key.

        Codex's auth manager only honors the `OPENAI_API_KEY` env var when
        `enable_codex_api_key_env` is set internally — for `codex exec` the
        canonical path is `auth.json` (the same file `codex login --api-key`
        produces). Schema (from codex-rs/login/src/auth/storage.rs):

            {"auth_mode": "apikey", "OPENAI_API_KEY": "<key>"}
        """
        auth_path = os.path.join(self.codex_config_dir, "auth.json")
        payload = {"auth_mode": "apikey", "OPENAI_API_KEY": api_key}
        write_owner_only_file(
            auth_path,
            json.dumps(payload),
            base_dir=self.fake_home,
        )

    def _setup(self):
        """Performs initial setup for Codex CLI.

        Skills can be set up in two ways:
        1. install_from_repo: Clone an extension/plugin repo and install its
           `skills/*` folders into the sandboxed Codex skills directory.
           Example: {action: "install_from_repo", url: "https://github.com/repo.git#v1.0.0"}
        2. skills_dir: Copy skills from a local directory. The directory may
           either be a repo with a `skills/` child or a single skill folder.
        """
        mcp_servers_config = self.setup_config.get("mcp_servers", {})
        if isinstance(mcp_servers_config, list):
            self._install_mcp_servers_from_repo(mcp_servers_config)
        elif isinstance(mcp_servers_config, dict):
            self.inline_mcp_servers.update(mcp_servers_config)

        skills_config = self.setup_config.get("skills", [])
        self._setup_skills(skills_config)

        skills_dir_path = self.setup_config.get("skills_dir")
        if skills_dir_path is not None:
            with self._plugin_setup("setup.skills_dir"):
                self._install_skills_from_source(skills_dir_path, {})

        self._write_config_toml()

    def _setup_skills(self, skills: list):
        """Installs Codex skills from repo or local path configs."""
        for index, skill_config in self._skill_entries(skills):
            with self._plugin_setup(f"setup.skills[{index}]"):
                if isinstance(skill_config, str):
                    self._install_skills_from_source(skill_config, {}, allow_home_lookup=True)
                elif not isinstance(skill_config, dict):
                    raise AgentSetupError("Expected a skill path or action mapping")
                elif skill_config.get("action") == "install_from_repo":
                    self._install_plugin_from_repo(skill_config)
                elif skill_config.get("action") in ("copy", "link", "install"):
                    # Even for links, Codex needs a real SKILL.md in the sandbox.
                    self._install_skills_from_source(skill_config.get("path"), skill_config)
                else:
                    raise AgentSetupError("Expected a skill action: install_from_repo, copy, link, or install")

    def _install_mcp_servers_from_repo(self, mcp_servers: list):
        """Installs plugins that bundle MCP servers and optionally skills."""
        for index, config in enumerate(mcp_servers):
            with self._plugin_setup(f"setup.mcp_servers[{index}]"):
                if not isinstance(config, dict) or config.get("action") != "install_from_repo":
                    raise AgentSetupError("Expected an install_from_repo MCP plugin entry")
                self._install_plugin_from_repo(config)

    @staticmethod
    def _cli_prefix(cli: str) -> list[str]:
        """Use the same Codex executable for plugin setup and agent turns."""
        if cli.startswith("@") or "/" in cli:
            return ["npm", "exec", "--yes", cli, "--"]
        return [cli]

    def _plugin_env(self) -> dict:
        env = os.environ.copy()
        env.update(self.env)
        for key in API_KEY_ENV_VARS:
            env.pop(key, None)
        return env

    @staticmethod
    def _validate_plugin_name(name: object, kind: str = "plugin") -> None:
        if not isinstance(name, str) or not name.strip() or name.startswith("-") or "\x00" in name or "@" in name:
            raise AgentSetupError(f"Invalid Codex {kind} name")

    def _marketplace_name(self, config: dict) -> str:
        name = config.get("marketplace_name", "evalbench-local-marketplace")
        self._validate_plugin_name(name, "marketplace")
        # Codex reads one marketplace.json per sandbox.
        if self._marketplace_plugins and name not in self._marketplace_plugins:
            raise AgentSetupError("Use one Codex marketplace per run")
        return name

    @staticmethod
    def _skill_filter(config: dict) -> set[str] | None:
        """Omitting the filter selects every skill. An empty filter is invalid."""
        wanted = None
        for key in ("skills", "skill_names", "skill", "name"):
            if key not in config:
                continue
            names = [config[key]] if key in ("skill", "name") else config[key]
            if not isinstance(names, list) or not names or not all(
                isinstance(name, str) and name.strip() and "\x00" not in name and "/" not in name
                and name not in (".", "..") for name in names
            ):
                raise AgentSetupError(f"Invalid '{key}' skill filter")
            selection = set(names)
            if wanted is not None and selection != wanted:
                raise AgentSetupError("Conflicting Codex skill filters")
            wanted = selection
        return wanted

    def _configured_plugin_name(self, config: dict) -> str | None:
        name = None
        for key in ("plugin_name", "plugin"):
            if key not in config:
                continue
            self._validate_plugin_name(config[key])
            if name is not None and config[key] != name:
                raise AgentSetupError("Conflicting Codex plugin names")
            name = config[key]
        return name

    def _install_plugin_from_repo(self, config: dict):
        self._configured_plugin_name(config)
        options = config.get("config", {})
        if not isinstance(options, dict):
            raise AgentSetupError("Expected a plugin configuration mapping")

        self._marketplace_name(config)
        wanted = self._skill_filter(config)
        plugins_dir = os.path.join(self.codex_config_dir, "plugins")
        repo_dir = self._clone_plugin_repo(config.get("url"), plugins_dir, self._plugin_env())
        skills = self._validated_skills(repo_dir, wanted, allow_empty=True)
        plugin_id = self._register_codex_plugin(repo_dir, config)
        self._copy_skills(skills)
        self.enabled_plugins.setdefault(plugin_id, {}).update(options)

    def _register_codex_plugin(self, repo_dir: str, skill_config: dict) -> str:
        """Registers a local Codex plugin marketplace entry for cloned repos."""
        plugin_name = self._configured_plugin_name(skill_config)
        if plugin_name is None:
            plugin_name = self._read_codex_plugin_name(repo_dir) or os.path.basename(os.path.abspath(repo_dir))
            self._validate_plugin_name(plugin_name)

        marketplace_name = self._marketplace_name(skill_config)
        display_name = skill_config.get(
            "marketplace_display_name", "EvalBench Local Skills")

        marketplace_path = os.path.join(self.fake_home, ".agents", "plugins", "marketplace.json")
        # Stage only this run's plugins until Codex accepts the new entry.
        plugins = self._marketplace_plugins.get(marketplace_name, {}).copy()

        # Compute path relative to fake_home so that it works as a local marketplace source
        rel_path = os.path.relpath(os.path.abspath(repo_dir), self.fake_home)
        if not (rel_path.startswith("./") or rel_path.startswith("../") or rel_path.startswith("/")):
            rel_path = f"./{rel_path}"

        plugins[plugin_name] = {
            "name": plugin_name,
            "source": {
                "source": "local",
                "path": rel_path,
            },
            "policy": {
                "installation": "AVAILABLE",
                "authentication": "ON_INSTALL",
            },
            "category": skill_config.get("category", "Database"),
        }

        marketplace = {
            "name": marketplace_name,
            "interface": {"displayName": display_name},
            "plugins": list(plugins.values()),
        }

        try:
            previous = read_confined_text(self.fake_home, marketplace_path, max_bytes=MAX_SETUP_FILE_BYTES)
        except FileNotFoundError:
            previous = None
        except (OSError, ValueError):
            raise AgentSetupError("Cannot read Codex marketplace") from None

        plugin_id = f"{plugin_name}@{marketplace_name}"
        cmd = self._cli_prefix(self.codex_cli_version) + ["plugin", "add", plugin_id]
        write_owner_only_file(marketplace_path, json.dumps(marketplace, indent=2), self.fake_home)
        try:
            self._run_setup_command(cmd, "Plugin installation", self._plugin_env(), cwd=self.fake_home)
        except BaseException:
            try:
                if previous is None:
                    os.unlink(safe_session_path(self.fake_home, marketplace_path))
                else:
                    write_owner_only_file(marketplace_path, previous, self.fake_home)
            except (OSError, ValueError):
                logging.warning("Could not restore the Codex marketplace after installation failed")
            raise
        self._marketplace_plugins[marketplace_name] = plugins
        logging.info("Installed Codex plugin")
        return plugin_id

    @staticmethod
    def _read_codex_plugin_name(repo_dir: str) -> str:
        plugin_json_path = os.path.join(repo_dir, ".codex-plugin", "plugin.json")
        try:
            text = read_confined_text(repo_dir, plugin_json_path, max_bytes=MAX_SETUP_FILE_BYTES)
            plugin_data = json.loads(text)
        except FileNotFoundError:
            return ""
        except (OSError, ValueError, RecursionError):
            raise AgentSetupError("Cannot read a valid .codex-plugin/plugin.json") from None
        if not isinstance(plugin_data, dict):
            raise AgentSetupError("Expected a JSON object in .codex-plugin/plugin.json")
        return plugin_data.get("name", "")

    def _install_skills_from_source(self, source_dir: str, skill_config: dict, *, allow_home_lookup: bool = False):
        """Resolve a local skill path. Only local runs can search the user's home."""
        if not isinstance(source_dir, str) or not source_dir.strip() or "\x00" in source_dir:
            raise AgentSetupError("Skill directory not found")
        session_dir = confined_session_dir_var.get()
        if session_dir is not None or is_server_session_confinement_enabled():
            if session_dir is None:
                raise SessionConfinementContextError("A session directory is required for local Codex skills")
            source_dir = safe_session_path(session_dir, source_dir, allow_directory=True)
        elif allow_home_lookup and not os.path.isabs(source_dir) and not os.path.isdir(source_dir):
            # Only a single name can fall back to the home skills directory.
            # Check the original path before contained_path resolves symlinks.
            if source_dir in (".", "..") or "/" in source_dir or "\\" in source_dir:
                raise SessionPathConfinementError("Invalid Codex skill name")
            skills_root = os.path.join(self.real_home, ".codex", "skills")
            if os.path.islink(os.path.join(skills_root, source_dir)):
                raise SessionPathConfinementError("Refusing to copy a symlinked Codex skill")
            try:
                source_dir = contained_path(skills_root, source_dir)
            except ValueError:
                raise SessionPathConfinementError("Invalid Codex skill name") from None
        self._copy_skills(self._validated_skills(os.path.abspath(source_dir), self._skill_filter(skill_config)))

    def _validated_skills(self, source_dir: str, wanted: set[str] | None, *, allow_empty: bool = False) -> list[str]:
        """Validate the entire selection before registration or replacement."""
        if not os.path.isdir(source_dir):
            raise AgentSetupError("Skill directory not found")
        if os.path.islink(source_dir):
            raise SessionPathConfinementError("Refusing to use a symlinked skills directory")
        candidates = self._find_skill_dirs(source_dir)
        if wanted is not None:
            candidates = [path for path in candidates if os.path.basename(path) in wanted]
            if len(candidates) != len(wanted):
                raise AgentSetupError("Requested skill not found. Check the skill name and SKILL.md file.")
        # A plugin can provide only MCP servers, with no skills to copy.
        elif not candidates and not allow_empty:
            raise AgentSetupError("No skills found. Check for a SKILL.md file.")

        for skill_dir in candidates:
            self._validate_skill_tree(skill_dir, ignore_dirs=_SKILL_IGNORE_DIRS)
        return candidates

    def _copy_skills(self, skills: list[str]) -> None:
        safe_session_path(self.fake_home, self.skills_dir, allow_directory=True)
        for skill_dir in skills:
            destination = os.path.join(self.skills_dir, os.path.basename(skill_dir))
            if (
                not os.path.islink(destination)
                and os.path.isdir(destination)
                and os.path.samefile(skill_dir, destination)
            ):
                continue
            self._remove_setup_target(destination)
            shutil.copytree(
                skill_dir,
                destination,
                ignore=shutil.ignore_patterns(*_SKILL_IGNORE_DIRS),
            )
            logging.info("Installed Codex skill")

    @staticmethod
    def _find_skill_dirs(source_dir: str) -> list[str]:
        if os.path.isfile(os.path.join(source_dir, "SKILL.md")):
            return [source_dir]

        skills_root = os.path.join(source_dir, "skills")
        if os.path.islink(skills_root):
            raise SessionPathConfinementError("Refusing to use a symlinked skills directory")
        if os.path.isdir(skills_root):
            return [
                os.path.join(skills_root, entry)
                for entry in sorted(os.listdir(skills_root))
                if os.path.isfile(os.path.join(skills_root, entry, "SKILL.md"))
            ]

        return [
            os.path.join(source_dir, entry)
            for entry in sorted(os.listdir(source_dir))
            if os.path.isfile(os.path.join(source_dir, entry, "SKILL.md"))
        ]

    def _write_config_toml(self):
        """Writes Codex CLI's `config.toml` with MCP server declarations.

        Accepts the same Gemini-style MCP shape the rest of evalbench uses
        (`httpUrl`, `authProviderType: google_credentials`, `headers`) and
        translates it into Codex's TOML schema:

          [mcp_servers.NAME]              # stdio
          command = "..."
          args    = [...]
          env     = { KEY = "VALUE" }

          [mcp_servers.NAME]              # streamable HTTP
          url          = "..."
          http_headers = { KEY = "VALUE" }
        """
        lines: list[str] = []

        raw_setup_config = _validate_setup_config(
            self.setup_config.get("config")
        )

        extra_config = dict(self._DEFAULT_TOP_LEVEL_CONFIG)
        extra_config.update(raw_setup_config)

        for key, value in extra_config.items():
            lines.append(f"{self._toml_key(key)} = {self._toml_value(value)}")
        if extra_config:
            lines.append("")

        for server_name, config in self.inline_mcp_servers.items():
            if not isinstance(config, dict):
                logging.warning(
                    "MCP server '%s' config is not a mapping; skipping.",
                    server_name,
                )
                continue
            translated = self._translate_mcp_config(server_name, dict(config))
            if not translated:
                continue
            lines.append(f"[mcp_servers.{self._toml_key(server_name)}]")
            for key, value in translated.items():
                lines.append(
                    f"{self._toml_key(key)} = {self._toml_value(value)}"
                )
            lines.append("")

        for plugin_id, options in self.enabled_plugins.items():
            lines.append(f"[plugins.{self._toml_key(plugin_id)}]")
            lines.append("enabled = true")
            if options:
                lines.append(f"options = {self._toml_value(options)}")
            lines.append("")

        with open(self.config_path, "w") as f:
            f.write("\n".join(lines).rstrip() + "\n")

        logging.info(f"Codex CLI config written to {self.config_path}")

    def _translate_mcp_config(self, server_name: str, config: dict) -> dict:
        """Translates a Gemini-style MCP server config into Codex's TOML shape."""
        if "command" in config:
            out = {"command": config["command"]}
            if "args" in config:
                out["args"] = config["args"]
            if "env" in config:
                out["env"] = config["env"]
            if "cwd" in config:
                out["cwd"] = config["cwd"]
            return out

        # HTTP/streamable server: translate Gemini-style `httpUrl` -> `url`
        url = config.get("url") or config.get("httpUrl")
        if not url:
            logging.warning(
                f"MCP server '{server_name}' has no command or url; skipping"
            )
            return None

        out: dict = {"url": url}
        headers = dict(config.get("headers") or {})

        scopes = mcp_client.extract_mcp_oauth_scopes(config)
        config.pop("oauth", None)

        auth_provider = config.get("authProviderType")
        if auth_provider == "google_credentials" and "Authorization" not in headers:
            # Codex sends the token to this URL on every turn.
            mcp_client.validate_google_credentials_url(url)
            # Supply the bearer token via `bearer_token_env_var` rather than a
            # static header so it can be refreshed on every turn: each
            # `codex exec` is a fresh process that re-reads the env var, and
            # _run_codex_cli re-mints a fresh ADC token into it per turn -- so
            # the token never expires mid-suite (Codex's closest equivalent to
            # Claude Code's per-connection headersHelper). X-Goog-User-Project
            # stays a static header.
            out["bearer_token_env_var"] = self._GCLOUD_MCP_TOKEN_ENV
            self._needs_gcloud_mcp_token = True
            if not hasattr(self, "_gcloud_mcp_scopes"):
                self._gcloud_mcp_scopes = []
            for s in scopes:
                if s and s not in self._gcloud_mcp_scopes:
                    self._gcloud_mcp_scopes.append(s)
            token = self._fetch_gcloud_access_token(scopes=scopes)
            if token:
                self.env[self._GCLOUD_MCP_TOKEN_ENV] = token  # initial value
            else:
                logging.warning(
                    f"MCP server '{server_name}' requires google_credentials "
                    "but failed to fetch an access token via gcloud."
                )
        if headers:
            out["http_headers"] = headers
        return out

    def _fetch_gcloud_access_token(
        self, scopes: Optional[list[str]] = None
    ) -> str:
        """Fetches a Google Cloud access token for MCP `google_credentials` auth.

        Prefers Application Default Credentials (``gcloud auth
        application-default print-access-token``) over the gcloud *user* token
        (``gcloud auth print-access-token``). Google API MCP endpoints such as
        Cloud SQL Managed (``sqladmin.googleapis.com/mcp``) reject the plain
        user token on tool calls ("Request had invalid authentication
        credentials") and only accept an ADC token; a rejected token makes the
        tool call return 401 and auth fails. (See the Claude Code generator for
        the full write-up -- the same MCP endpoints and token requirement apply
        here.)

        The token is fetched with the host environment (real HOME / gcloud
        config), NOT the sandboxed fake HOME, so gcloud finds the developer's /
        host's credentials. An explicit service-account or ADC file is honored
        if one was configured.
        """
        token_env = os.environ.copy()
        adc = self.env.get("GOOGLE_APPLICATION_CREDENTIALS")
        if adc and os.path.exists(adc):
            token_env["GOOGLE_APPLICATION_CREDENTIALS"] = adc

        if scopes is None:
            scopes = getattr(self, "_gcloud_mcp_scopes", None)

        commands = []
        if scopes:
            mcp_client.validate_oauth_scopes(scopes)
            scopes_str = ",".join(scopes)
            commands.append(
                [
                    "gcloud",
                    "auth",
                    "application-default",
                    "print-access-token",
                    f"--scopes={scopes_str}",
                ]
            )
        commands.extend([
            ["gcloud", "auth", "application-default", "print-access-token"],
            ["gcloud", "auth", "print-access-token"],
        ])
        for cmd in commands:
            try:
                result = subprocess.run(
                    cmd, check=True, capture_output=True, text=True,
                    env=token_env,
                )
                token = result.stdout.strip()
                if token:
                    logging.info(
                        f"MCP google_credentials token via `{' '.join(cmd)}` "
                        f"({len(token)} chars)"
                    )
                    return token
            except (subprocess.CalledProcessError, FileNotFoundError) as e:
                stderr = getattr(e, "stderr", "") or ""
                logging.warning(
                    f"`{' '.join(cmd)}` failed: {e}. {stderr.strip()}")
        logging.error(
            "Failed to fetch a Google Cloud access token via gcloud (tried ADC "
            "and user credentials). Run `gcloud auth application-default login`."
        )
        return ""

    @staticmethod
    def _toml_key(key: str) -> str:
        # Bare TOML keys allow ASCII [A-Za-z0-9_-]; quote anything else.
        if isinstance(key, str) and _SAFE_TOML_BARE_KEY_RE.fullmatch(key):
            return key
        return json.dumps(str(key))

    @classmethod
    def _toml_value(cls, value) -> str:
        if isinstance(value, bool):
            return "true" if value else "false"
        if isinstance(value, (int, float)):
            return json.dumps(value)
        if isinstance(value, str):
            return json.dumps(value)
        if isinstance(value, list):
            return "[" + ", ".join(cls._toml_value(v) for v in value) + "]"
        if isinstance(value, dict):
            inner = ", ".join(
                f"{cls._toml_key(k)} = {cls._toml_value(v)}"
                for k, v in value.items()
            )
            return "{ " + inner + " }"
        return json.dumps(str(value))

    def generate_internal(self, cli_cmd, timeout_seconds=None):
        if not isinstance(cli_cmd, CLICommand):
            cli_cmd = CLICommand(self.codex_cli_version, str(cli_cmd))
        return self._run_codex_cli(cli_cmd, timeout_seconds=timeout_seconds)

    _EV_ITEM_STARTED = "item.started"
    _EV_ITEM_UPDATED = "item.updated"
    _EV_ITEM_COMPLETED = "item.completed"

    # Codex ThreadItem variants we count as "tool calls" for latency purposes.
    _TOOL_ITEM_KINDS = (
        "mcp_tool_call", "command_execution", "web_search", "file_change",
    )

    def _execute_cli_command(
        self, command: list[str], env: dict[str, str] | None = None, cwd: str | None = None,
        timeout_seconds: float | int | None = None,
    ) -> tuple[subprocess.CompletedProcess, dict[str, int]]:
        """Runs the Codex CLI with line-streamed stdout so we can stamp the
        wall-clock time at which each NDJSON event arrives.

        Returns the usual CompletedProcess plus a `{item_id: duration_ms}` map
        for ThreadItem tool calls — measured as the gap between `item.started`
        and the matching `item.completed` for kinds in _TOOL_ITEM_KINDS. Codex
        events themselves carry no timestamps, so this in-process stamping is
        the only path to per-tool latency.
        """
        try:
            proc = subprocess.Popen(
                command, env=env, cwd=cwd or self.fake_home, text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=1,  # line-buffered so events arrive as Codex flushes them
            )
        except FileNotFoundError:
            return subprocess.CompletedProcess(
                command, 127, "", f"Error: Command not found: {command[0]}"
            ), {}
        except OSError as e:
            return subprocess.CompletedProcess(
                command, 126, "", f"Error: Could not start {command[0]}: {e.strerror}"
            ), {}
        except Exception as e:
            return subprocess.CompletedProcess(
                command, 1, "", f"An unexpected error occurred: {e}"
            ), {}

        stderr_chunks: list[str] = []

        def _drain_stderr():
            try:
                for line in proc.stderr:
                    stderr_chunks.append(line)
            except Exception as e:
                logging.debug(f"stderr drain failed: {e}")

        stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
        stderr_thread.start()

        stdout_lines: list[str] = []
        started_at_ms: dict[str, float] = {}
        tool_durations: dict[str, int] = {}

        def _drain_stdout():
            try:
                for line in proc.stdout:
                    arrival_ms = time.monotonic() * 1000
                    stdout_lines.append(line)
                    self._stamp_tool_event(
                        line, arrival_ms, started_at_ms, tool_durations,
                    )
            except Exception as e:
                logging.warning(f"stdout stream read failed: {e}")

        stdout_thread = threading.Thread(target=_drain_stdout, daemon=True)
        stdout_thread.start()

        try:
            proc.wait(timeout=timeout_seconds)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
            stdout_thread.join(timeout=5)
            stderr_thread.join(timeout=5)
            stderr_str = (
                f"TimeoutError: Command timed out after {timeout_seconds} seconds")
            if stderr_chunks:
                stderr_str = f"{stderr_str}\n{''.join(stderr_chunks)}"
            return subprocess.CompletedProcess(
                command, 124, "".join(stdout_lines), stderr_str,
            ), tool_durations

        stdout_thread.join(timeout=5)
        stderr_thread.join(timeout=5)

        completed = subprocess.CompletedProcess(
            command, proc.returncode,
            "".join(stdout_lines), "".join(stderr_chunks),
        )
        return completed, tool_durations

    @classmethod
    def _stamp_tool_event(
        cls, line: str, arrival_ms: float,
        started_at_ms: dict[str, float], tool_durations: dict[str, int],
    ) -> None:
        """If `line` is an `item.started`/`item.completed` event for a tool
        kind, record its arrival time / compute its duration."""
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        event_type = event.get("type", "")
        if event_type not in (cls._EV_ITEM_STARTED, cls._EV_ITEM_COMPLETED):
            return
        item = event.get("item") or {}
        details = item.get("details") if isinstance(item.get("details"), dict) else {}
        kind = item.get("type") or item.get("item_type") or details.get("type") or ""
        if kind not in cls._TOOL_ITEM_KINDS:
            return
        item_id = item.get("id") or details.get("id") or ""
        if not item_id:
            return
        if event_type == cls._EV_ITEM_STARTED:
            started_at_ms.setdefault(item_id, arrival_ms)
        else:  # _EV_ITEM_COMPLETED
            t0 = started_at_ms.pop(item_id, None)
            if t0 is not None:
                tool_durations[item_id] = max(0, int(arrival_ms - t0))

    def _run_codex_cli(self, cli_cmd: CLICommand, timeout_seconds=None):
        if getattr(self, "_uses_secret_manager_key", False):
            _reject_forbidden_sm_env(self.env)
            _reject_forbidden_sm_env(cli_cmd.env)
        env = os.environ.copy()
        # Drop host OPENAI_API_KEY so an unresolved client key cannot inherit it.
        env.pop("OPENAI_API_KEY", None)
        env.update(self.env)
        env.update(cli_cmd.env)
        if getattr(self, "fake_home", None):
            env["HOME"] = self.fake_home
        if getattr(self, "codex_config_dir", None):
            env["CODEX_HOME"] = self.codex_config_dir

        # Refresh the Google MCP bearer token for this turn. Each `codex exec`
        # is a fresh process that re-reads `bearer_token_env_var`, so minting a
        # new ADC token here keeps it from expiring across a long suite.
        if getattr(self, "_needs_gcloud_mcp_token", False):
            token = self._fetch_gcloud_access_token(
                scopes=getattr(self, "_gcloud_mcp_scopes", None)
            )
            if token:
                env[self._GCLOUD_MCP_TOKEN_ENV] = token

        command = self._cli_prefix(cli_cmd.cli)

        # Sandbox and profile flags belong to `exec`, not its `resume`
        # subcommand. Keep the prompt after the option delimiter in both modes.
        command.extend(["exec", self.json_flag, "--skip-git-repo-check"])

        if self.sandbox_mode == "danger-full-access":
            command.append("--dangerously-bypass-approvals-and-sandbox")
        else:
            command.extend(["--sandbox", self.sandbox_mode])
            if self.approval_mode:
                # Non-interactive exec accepts the config override, not the
                # interactive CLI's --ask-for-approval flag.
                policy = json.dumps(self.approval_mode)
                command.extend(["-c", f"approval_policy={policy}"])

        if self.model:
            command.extend(["-m", self.model])

        if self.profile:
            command.extend(["--profile", self.profile])

        if cli_cmd.resume and cli_cmd.session_id:
            command.extend(["resume", cli_cmd.session_id])

        # `--` ends the options. Without it, the CLI reads a prompt that
        # starts with `-` as an option.
        command.extend(["--", cli_cmd.prompt])

        logging.info(f"Running Codex CLI: {' '.join(command)}")

        start_ms = time.monotonic()
        result, tool_durations = self._execute_cli_command(command, env=env, cwd=cli_cmd.cwd, timeout_seconds=timeout_seconds)
        duration_ms = int((time.monotonic() - start_ms) * 1000)
        if result.stdout:
            result.stdout = self._parse_stream_json(
                result.stdout,
                duration_ms=duration_ms,
                tool_durations=tool_durations,
            )
        if result.stderr:
            result.stderr = self._scrub_stderr(result.stderr)
        return result

    _STDERR_NOISE_PATTERNS = (
        re.compile(
            r"^\s*\d{4}-\d{2}-\d{2}T[^\s]+Z\s+ERROR\s+codex_core::session:\s+"
            r"failed to record rollout items:\s+thread\s+\S+\s+not found\s*$"
        ),
        re.compile(r"^\s*Reading additional input from stdin\.\.\.\s*$"),
    )

    @classmethod
    def _scrub_stderr(cls, stderr: str) -> str:
        kept = [
            line for line in stderr.splitlines()
            if not any(p.match(line) for p in cls._STDERR_NOISE_PATTERNS)
        ]
        if not kept:
            return ""
        out = "\n".join(kept)
        if stderr.endswith("\n"):
            out += "\n"
        return out

    def _parse_stream_json(
        self, stream_output: str,
        duration_ms: int = 0,
        tool_durations: dict[str, int] | None = None,
    ) -> str:
        """Parses Codex CLI ThreadEvent NDJSON into the eval pipeline's
        normalized {session_id, response, stats} shape.

        `duration_ms` is the wall-clock time of the codex subprocess; it gets
        attached to `stats.models.<m>.api.totalLatencyMs` for the
        end_to_end_latency scorer.

        `tool_durations` maps ThreadItem id -> wall-clock ms measured between
        the in-process arrival of `item.started` and `item.completed` (Codex's
        own events carry no timestamps). It's used to populate per-tool
        `byName.<tool>.durationMs` and `tools.totalDurationMs` for the
        tool_call_latency scorer.
        """
        tool_durations = tool_durations or {}

        from collections import OrderedDict

        final_obj = {"session_id": "", "response": "", "stats": {}, "tool_calls": []}
        tool_calls_dict = OrderedDict()
        usage: dict = {}
        model_name = self.model or "unknown"

        def item_kind(item: dict) -> str:
            return (
                item.get("type")
                or item.get("item_type")
                or (item.get("details") or {}).get("type")
                or ""
            )

        def item_payload(item: dict) -> dict:
            # When the variant is nested under `details`, the payload lives there.
            details = item.get("details")
            if isinstance(details, dict) and details.get("type"):
                return details
            return item

        for line in stream_output.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue

            event_type = event.get("type", "")

            if event_type == "thread.started":
                final_obj["session_id"] = event.get("thread_id", "") or final_obj["session_id"]
                continue

            if event_type == "turn.completed":
                usage = event.get("usage", {}) or usage
                continue

            if event_type == "turn.failed":
                # Only the final error counts. `error` events are retries.
                error = event.get("error")
                final_obj["turn_error"] = str(
                    error.get("message", "") if isinstance(error, dict) else error or "")
                continue

            if event_type == "error":
                # surface the error text into the response field
                msg = event.get("message", "")
                if msg:
                    final_obj["response"] += (
                        ("\n" if final_obj["response"] else "") + f"[error] {msg}"
                    )
                continue

            if event_type not in (
                self._EV_ITEM_STARTED, self._EV_ITEM_UPDATED, self._EV_ITEM_COMPLETED,
            ):
                continue

            item = event.get("item") or {}
            kind = item_kind(item)
            payload = item_payload(item)
            item_id = item.get("id") or payload.get("id") or ""

            if kind == "agent_message":
                if event_type == self._EV_ITEM_COMPLETED:
                    text = payload.get("text", "")
                    if text:
                        final_obj["response"] += text

            elif kind == "mcp_tool_call":
                # Codex's mcp_tool_call payload exposes the MCP server name
                # and tool name as separate fields. Combine them into the
                # canonical ``<server>__<tool>`` form so downstream scorers
                # can compare across harnesses without per-generator logic.
                server = payload.get("server", "")
                tool = payload.get("tool", "unknown")
                tname = canonical_tool_name(server, tool)
                params = self._coerce_json(payload.get("arguments", {}))

                if item_id:
                    if item_id not in tool_calls_dict:
                        tool_calls_dict[item_id] = {
                            "tool_id": item_id,
                            "tool_name": tname,
                            "parameters": params,
                            "status": None,
                            "response": None,
                        }
                    else:
                        tool_calls_dict[item_id]["parameters"] = params

                if event_type == self._EV_ITEM_COMPLETED:
                    status = payload.get("status", "")
                    is_error = bool(payload.get("error")) or status not in (
                        "", "completed", "success", "ok",
                    )
                    status_str = "error" if is_error else "success"
                    if item_id and item_id in tool_calls_dict:
                        call = tool_calls_dict[item_id]
                        call["status"] = status_str
                        call["response"] = payload.get("result", "")
                        # Keep an actionable reason without logging arbitrary
                        # error text from the MCP server.
                        error = payload.get("error")
                        if isinstance(error, dict):
                            error = error.get("message")
                        message = error.lower() if isinstance(error, str) else ""
                        if (
                            "mcp tool call requires approval" in message
                            or "interactive approval is unavailable in exec mode" in message
                        ):
                            call["error_code"] = "approval_required"

            elif kind == "command_execution":
                cmd_str = payload.get("command", "")
                if item_id:
                    if item_id not in tool_calls_dict:
                        tool_calls_dict[item_id] = {
                            "tool_id": item_id,
                            "tool_name": "shell",
                            "parameters": {"command": cmd_str},
                            "status": None,
                            "response": None,
                        }
                    else:
                        tool_calls_dict[item_id]["parameters"] = {"command": cmd_str}

                if event_type == self._EV_ITEM_COMPLETED:
                    exit_code = payload.get("exit_code")
                    is_error = bool(exit_code) and exit_code != 0
                    status_str = "error" if is_error else "success"
                    if item_id and item_id in tool_calls_dict:
                        tool_calls_dict[item_id]["status"] = status_str
                        tool_calls_dict[item_id]["response"] = payload.get("aggregated_output", "")

            elif kind == "web_search":
                query_str = payload.get("query", "")
                if item_id:
                    if item_id not in tool_calls_dict:
                        tool_calls_dict[item_id] = {
                            "tool_id": item_id,
                            "tool_name": "web_search",
                            "parameters": {"query": query_str},
                            "status": None,
                            "response": None,
                        }
                    else:
                        tool_calls_dict[item_id]["parameters"] = {"query": query_str}

                if event_type == self._EV_ITEM_COMPLETED:
                    if item_id and item_id in tool_calls_dict:
                        tool_calls_dict[item_id]["status"] = "success"
                        tool_calls_dict[item_id]["response"] = ""

            elif kind == "file_change":
                changes_list = payload.get("changes", [])
                if item_id:
                    if item_id not in tool_calls_dict:
                        tool_calls_dict[item_id] = {
                            "tool_id": item_id,
                            "tool_name": "file_change",
                            "parameters": {"changes": changes_list},
                            "status": None,
                            "response": None,
                        }
                    else:
                        tool_calls_dict[item_id]["parameters"] = {"changes": changes_list}

                if event_type == self._EV_ITEM_COMPLETED:
                    status = payload.get("status", "")
                    is_error = status not in ("", "completed", "success", "ok")
                    status_str = "error" if is_error else "success"
                    if item_id and item_id in tool_calls_dict:
                        tool_calls_dict[item_id]["status"] = status_str
                        tool_calls_dict[item_id]["response"] = ""

        input_tokens = int(usage.get("input_tokens", 0) or 0)
        output_tokens = int(usage.get("output_tokens", 0) or 0)
        cached_tokens = int(usage.get("cached_input_tokens", 0) or 0)
        total_tokens = input_tokens + output_tokens
        cost_usd = self._compute_cost_usd(input_tokens, cached_tokens, output_tokens)

        models = {
            model_name: {
                "api": {
                    "totalRequests": 1,
                    "totalErrors": 0,
                    "totalLatencyMs": duration_ms,
                },
                "tokens": {
                    "input": input_tokens,
                    "prompt": input_tokens,
                    "candidates": output_tokens,
                    "total": total_tokens,
                    "cached": cached_tokens,
                    "cache_creation": 0,
                    "thoughts": 0,
                    "tool": 0,
                },
                "cost_usd": cost_usd,
                "roles": {
                    "main": {
                        "totalRequests": 1,
                        "totalErrors": 0,
                        "totalLatencyMs": duration_ms,
                        "tokens": {
                            "input": input_tokens,
                            "prompt": input_tokens,
                            "candidates": output_tokens,
                            "total": total_tokens,
                            "cached": cached_tokens,
                            "thoughts": 0,
                            "tool": 0,
                        },
                    }
                },
            }
        }
        final_obj["stats"]["models"] = models

        total_tool_duration_ms = sum(
            tool_durations.get(tid, 0) for tid in tool_calls_dict
        )
        tools_stats = {
            "totalCalls": len(tool_calls_dict),
            "totalSuccess": sum(
                1 for tc in tool_calls_dict.values() if tc.get("status") == "success"
            ),
            "totalFail": sum(
                1 for tc in tool_calls_dict.values() if tc.get("status") != "success"
            ),
            "totalDurationMs": total_tool_duration_ms,
            "decisions": {
                "accept": len(tool_calls_dict),
                "reject": 0,
                "modify": 0,
                "auto_accept": len(tool_calls_dict),
            },
            "byName": {},
        }

        for tid, tc in tool_calls_dict.items():
            tname = tc.get("tool_name", "unknown")
            bucket = tools_stats["byName"].setdefault(tname, {
                "count": 0,
                "success": 0,
                "fail": 0,
                "durationMs": 0,
                "parameters": [],
                "decisions": {
                    "accept": 0, "reject": 0, "modify": 0, "auto_accept": 0,
                },
            })
            bucket["count"] += 1
            bucket["durationMs"] += tool_durations.get(tid, 0)
            bucket["parameters"].append(tc.get("parameters", {}))
            bucket["decisions"]["accept"] += 1
            bucket["decisions"]["auto_accept"] += 1

            if tc.get("status") == "success":
                bucket["success"] += 1
            elif tc.get("status") == "error":
                bucket["fail"] += 1

        final_obj["stats"]["tools"] = tools_stats

        final_obj["tool_calls"] = list(tool_calls_dict.values())
        return json.dumps(final_obj, indent=2)

    @staticmethod
    def _coerce_json(value):
        """Codex serializes tool arguments as a JSON-encoded string. Parse it
        back into a dict when possible so scorers see real fields."""
        if isinstance(value, str):
            try:
                return json.loads(value)
            except (ValueError, TypeError):
                return {"raw": value}
        return value or {}

    @property
    def version(self) -> str:
        return self.codex_cli_version

    def model_api_error(self, result: subprocess.CompletedProcess) -> Optional[str]:
        """Identifies CLI startup, quota, and server errors that leave a trial unscored."""
        # A missing or non-executable CLI produces no turn. An empty trajectory
        # would otherwise match a scenario that expects no tool calls.
        if result.returncode in (126, 127) and not result.stdout:
            return "Could not start Codex CLI. Check codex_cli_version and PATH."
        try:
            turn_error = json.loads(result.stdout or "{}").get("turn_error") or ""
        except (json.JSONDecodeError, AttributeError):
            return None
        if _CODEX_QUOTA_OR_SERVER_RE.search(turn_error):
            return turn_error
        return None

    def parse_response(self, stdout: str) -> dict:
        if not stdout:
            return {}
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            logging.error(f"Failed to parse JSON response: {stdout[:100]}...")
            return {}

    def extract_tools(self, stdout: str) -> list[str]:
        """Extracts the list of tools used from the CLI output.

        Returns every tool the harness recorded -- MCP calls in canonical
        ``<server>__<tool>`` form alongside native Codex tools (``shell``,
        file ops, ...). The trajectory scorer is responsible for filtering
        native tools when ``filter_native_tools`` is enabled.
        """
        output_json = self.parse_response(stdout)
        if (
            "stats" in output_json
            and "tools" in output_json["stats"]
            and "byName" in output_json["stats"]["tools"]
        ):
            return list(output_json["stats"]["tools"]["byName"].keys())
        return []

    def _get_installed_skills(self) -> set[str]:
        installed = set()
        self._collect_skills(self.skills_dir, installed)

        plugins_root = os.path.join(self.codex_config_dir, "plugins")
        if os.path.isdir(plugins_root):
            for plugin in os.listdir(plugins_root):
                self._collect_skills(
                    os.path.join(plugins_root, plugin, "skills"), installed)

        skills_dir_path = (self.setup_config or {}).get("skills_dir")
        if skills_dir_path:
            self._collect_skills(skills_dir_path, installed)
            self._collect_skills(os.path.join(skills_dir_path, "skills"), installed)

        return installed

    @staticmethod
    def _collect_skills(skills_root: str, into: set):
        if not os.path.isdir(skills_root):
            return
        for entry in os.listdir(skills_root):
            if os.path.exists(os.path.join(skills_root, entry, "SKILL.md")):
                into.add(entry)

    def extract_skills(self, stdout: str) -> list[str]:
        """Extracts Codex skill names from tool events and skill paths.

        Codex skills are not MCP tools, so the most reliable signal is often
        a shell command that runs a script from ~/.codex/skills/<skill_name>/...
        This also handles explicit Skill/activate_skill-style events in case a
        future CLI version emits them.
        """
        output_json = self.parse_response(stdout)
        try:
            by_name = output_json["stats"]["tools"]["byName"]
        except (KeyError, TypeError):
            return []

        installed_skills = self._get_installed_skills()
        items = []

        if not installed_skills:
            return []

        def add_skill(name: str):
            if name and name in installed_skills and name not in items:
                items.append(name)

        for tool_name in by_name:
            if tool_name in installed_skills:
                add_skill(tool_name)

        for skill_tool_name in ("Skill", "activate_skill", "use_skill"):
            skill_tool = by_name.get(skill_tool_name, {})
            for params in skill_tool.get("parameters", []) or []:
                if not isinstance(params, dict):
                    continue
                add_skill(
                    params.get("skill")
                    or params.get("name")
                    or params.get("skill_name")
                    or params.get("skillName")
                )

        shell_tool = by_name.get("shell", {}) or by_name.get("Bash", {})
        for params in shell_tool.get("parameters", []) or []:
            if not isinstance(params, dict):
                continue
            command = params.get("command", "") or params.get("cmd", "")
            if not isinstance(command, str):
                continue
            for match in re.finditer(r"/skills/([^/\s'\"]+)/", command):
                add_skill(match.group(1))
            for skill_name in installed_skills:
                if f"/{skill_name}/" in command:
                    add_skill(skill_name)

        return items

    def safe_generate(
        self, cli_cmd: CLICommand, timeout_seconds: Optional[float] = None
    ) -> subprocess.CompletedProcess:
        result = self.generate_internal(cli_cmd, timeout_seconds=timeout_seconds)
        if isinstance(result, str):
            return subprocess.CompletedProcess(args=[], returncode=0, stdout=result)
        if not result.stdout and result.returncode != 0:
            result.stderr += "\nError: Generator returned empty response."
        return result

    def create_command(
        self, cli: str, prompt: str, env: dict = None, resume: bool = False,
        session_id: str = None, cwd: str = None,
    ) -> CLICommand:
        if getattr(self, "_uses_secret_manager_key", False) and env:
            _reject_forbidden_sm_env(env)
        merged_env = self.env.copy()
        if env:
            merged_env.update(env)
        if getattr(self, "fake_home", None):
            merged_env["HOME"] = self.fake_home
        if getattr(self, "codex_config_dir", None):
            merged_env["CODEX_HOME"] = self.codex_config_dir
        return CLICommand(
            cli=cli, prompt=prompt, env=merged_env,
            resume=resume, session_id=session_id, cwd=cwd,
        )
