from .agent_cli import AgentCliGenerator, open_confined_dir_fd
from . import mcp_client
from .tool_naming import canonicalize_agy_tool_name, parse_agy_mcp_tool_call
import subprocess
import os
import glob
import json
import logging
import re
import secrets
import shutil
import stat
import sys
import tempfile
import threading
import time
import weakref
from typing import Optional, Union, Dict, List
from util.context import rpc_id_var
from util.sessionmgr import validate_session_id
from util.config import parse_timeout_seconds

# Agent version label, and its prefix in ``agy@<version>``. It is not a path.
# The harness runs the per-session binary at self.agy_bin.
AGY_CLI = "agy"

AGY_INSTALL_URL = "https://antigravity.google/cli/install.sh"

# Turns off agy's background self-update when exactly "true".
_DISABLE_AUTO_UPDATE_ENV = "AGY_CLI_DISABLE_AUTO_UPDATE"

# Limits how long `agy update` can delay startup. A timeout during the
# download is safe: agy downloads to a staging file and replaces its binary
# only after it verifies the download.
_AGY_UPDATE_TIMEOUT_S = 120

# agy binaries this process already installed or updated.
_UPDATED_AGY_BINS: set[str] = set()
_UPDATED_AGY_BINS_LOCK = threading.Lock()

# Makes agy authenticate from Application Default Credentials
# instead of its interactive OAuth login. See _setup_auth.
ADC_AUTH_ENV_VAR = "AGY_ADC_AUTH"

# Quota project for agy when it authenticates from the metadata server.
QUOTA_PROJECT_ENV_VAR = "GOOGLE_CLOUD_QUOTA_PROJECT"

_CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# Google OAuth access tokens expire after 3600s; refresh after 50 minutes.
_SCOPED_TOKEN_REFRESH_INTERVAL_S = 3000

# Bounds how long a scoped `gcloud` token mint can hold `_mcp_config_lock`.
_GCLOUD_TOKEN_TIMEOUT_S = 30

# `<...>/skills/<name>/<file>`. The trailing segment is required so that
# listing the skills root is not read as activation.
_SKILL_PATH_PATTERN = re.compile(r"/skills/([^/\s\"']+)/[^\s\"']")


def _tail(text: str, limit: int = 2000) -> str:
    """Returns the last `limit` characters, where the useful errors are."""
    text = (text or "").strip()
    if not text:
        return "  (empty)"
    if len(text) > limit:
        text = "...\n" + text[-limit:]
    return "\n".join(f"  {line}" for line in text.splitlines())


def _shred_credential(path: str) -> None:
    """Deletes a temporary credential copy. Module-level and instance-free so
    weakref.finalize can hold it without keeping the generator alive."""
    try:
        os.unlink(path)
    except OSError as e:
        logging.warning("Failed to remove temporary agy ADC %s: %s", path, e)


class CLICommand:
    def __init__(self, cli, prompt, env=None, resume=False, cwd=None,
                 session_id=None):
        self.cli = cli
        self.prompt = prompt
        self.env = env if env else {}
        self.resume = resume
        self.cwd = cwd
        self.session_id = session_id


class AgyCliGenerator(AgentCliGenerator):
    """Generator that queries via the Antigravity CLI (``agy``).

    Each turn runs ``agy -p <prompt> --output-format stream-json`` (full argv
    in _base_agy_command). Tool calls, the response, token usage, and latency
    come from that event stream (see _parse_stream_json).

    agy keeps its data under ``~/.gemini/antigravity-cli/`` (``appDataDir``
    in the binary). Skills are installed as plugins (see _setup_skills).
    """

    APP_DATA_SUBPATH = os.path.join(".gemini", "antigravity-cli")

    def __init__(self, querygenerator_config):
        super().__init__(querygenerator_config)
        self.name = "agy_cli"

        self.env = querygenerator_config.get("env") or {}

        # Top-level `model` key, applied per-invocation via agy's `--model`
        # flag (None -> flag omitted). See _base_agy_command for the value
        # format and resolution semantics.
        self.model = querygenerator_config.get("model")
        self.timeout = querygenerator_config.get("timeout")

        self._validate_timeout(self.timeout)

        # Keep these calls in this order. The sandbox directories must exist
        # before install and auth write into them. self.env must carry HOME
        # before the installer and auth run. The version needs the installed
        # binary.
        self._init_paths(querygenerator_config)
        self.env["HOME"] = self.fake_home
        # Stop agy from replacing its binary mid-run. _ensure_agy_installed
        # updates it once, before the version is read.
        self.env.setdefault(_DISABLE_AUTO_UPDATE_ENV, "true")
        self._ensure_agy_installed()
        # The viewer shows this as the CLI version.
        self.agy_cli_version = self._resolve_agy_version()
        self._setup_auth()

        self._scoped_mcp_servers: dict[str, list[str]] = {}
        self._scoped_token_cache: dict[tuple[str, ...], tuple[str, float]] = {}
        self._mcp_config_stat: Optional[tuple[int, int, int, int]] = None
        self._mcp_config_lock = threading.Lock()
        self.setup_config = querygenerator_config.get("setup", {})
        if self.setup_config:
            self._setup_tools()

        # Fail fast. Without this check, bad auth, an unusable model, or a
        # dead MCP server does not stop the run, and the eval scores the
        # fault as poor model behaviour.
        self._verify_runtime(self._configured_mcp_servers())

    @staticmethod
    def _validate_timeout(timeout):
        if timeout is not None:
            if not isinstance(timeout, str):
                raise TypeError(
                    "timeout must be a string (e.g., '20m', '1h30m', '300s')"
                )
            # Strict regex for common units (s, m, h).
            # Allows things like "20m", "1h30m", "300s".
            if not re.match(r"^(\d+(s|m|h))+$", timeout):
                raise ValueError(
                    f"Invalid timeout format: '{timeout}'. "
                    "Must be a valid duration string (e.g., '20m', '1h30m', '300s')."
                )

    def _init_paths(self, querygenerator_config):
        """Resolves the sandbox ``HOME`` and all derived agy paths, and
        creates the directories agy will read/write."""
        self.real_home = os.environ.get("HOME", os.path.expanduser("~"))

        if sys.argv[0].endswith("eval_server.py"):
            session_id = querygenerator_config.get("session_id")
            if not session_id:
                ctx_id = rpc_id_var.get()
                session_id = ctx_id if ctx_id != "default" else "default"
            validate_session_id(session_id)
            self.fake_home = os.path.join(
                "/tmp_sessions", session_id, "fake_home"
            )
        else:
            self.fake_home = os.path.abspath(
                os.path.join(".venv", "fake_home_agy")
            )

        # The agy binary is installed per-session under fake_home (not on the
        # host PATH or in the Docker image) -- see _ensure_agy_installed. The
        # installer's default target is $HOME/.local/bin, which we pin
        # explicitly via --dir so it does not depend on HOME resolution.
        self.bin_dir = os.path.join(self.fake_home, ".local", "bin")
        self.agy_bin = os.path.join(self.bin_dir, "agy")

        self.app_data_dir = os.path.join(self.fake_home, self.APP_DATA_SUBPATH)
        # Deterministic CLI log path passed to agy via --log-file, so model
        # detection reads exactly this run's log rather than guessing the
        # newest file (which races under concurrency).
        self.cli_log_path = os.path.join(self.app_data_dir, "log", "eval-cli.log")
        self.config_dir = os.path.join(self.fake_home, ".gemini", "config")
        self.mcp_config_path = os.path.join(self.config_dir, "mcp_config.json")
        # agy records installed plugins (which carry the skills) here.
        self.plugin_manifest_path = os.path.join(
            self.config_dir, "import_manifest.json"
        )

        os.makedirs(self.fake_home, exist_ok=True)
        os.makedirs(self.bin_dir, exist_ok=True)
        os.makedirs(self.app_data_dir, exist_ok=True)
        os.makedirs(os.path.dirname(self.cli_log_path), exist_ok=True)
        os.makedirs(self.config_dir, exist_ok=True)

    def _ensure_agy_installed(self):
        """Installs agy into ``fake_home`` if absent, else updates it once
        per process.

        Local runs reuse ``.venv/fake_home_agy``, so the binary is usually
        present. In the gRPC service, each session has its own ``fake_home``.
        """
        if os.path.exists(self.agy_bin) and os.access(self.agy_bin, os.X_OK):
            logging.info("agy binary already present at %s.", self.agy_bin)
            # Generators built in parallel threads must not update twice.
            with _UPDATED_AGY_BINS_LOCK:
                if self.agy_bin not in _UPDATED_AGY_BINS:
                    self._update_agy()
                    _UPDATED_AGY_BINS.add(self.agy_bin)
            return

        env = self._merged_env()
        staging_dir = os.path.join(self.fake_home, ".cache", "agy_install")
        os.makedirs(staging_dir, exist_ok=True)
        script_path = os.path.join(staging_dir, "install.sh")

        # Two argv-list steps (no shell): fetch the installer to a file, then
        # run it with an explicit --dir. The canonical ``curl | bash`` pipe
        # would need a shell, which would interpolate the session-derived
        # install dir into a command string; argv lists avoid that entirely.
        steps = (
            (["curl", "-fsSL", "-o", script_path, AGY_INSTALL_URL],
             "download agy installer"),
            (["bash", script_path, "--dir", self.bin_dir],
             "install agy binary"),
        )
        for cmd, what in steps:
            try:
                result = subprocess.run(
                    cmd, env=env, stdin=subprocess.DEVNULL,
                    capture_output=True, text=True,
                    timeout=300, check=False,
                )
            except (FileNotFoundError, subprocess.TimeoutExpired) as e:
                raise RuntimeError(f"Failed to {what}: {e}") from e
            if result.returncode != 0:
                raise RuntimeError(
                    f"Failed to {what} (rc={result.returncode}): "
                    f"{(result.stderr or result.stdout or '').strip()}"
                )

        if not (os.path.exists(self.agy_bin)
                and os.access(self.agy_bin, os.X_OK)):
            raise RuntimeError(
                f"agy installer ran but produced no executable at "
                f"{self.agy_bin}."
            )
        logging.info("Installed agy into session sandbox at %s.", self.agy_bin)
        # A fresh install is already the latest release.
        _UPDATED_AGY_BINS.add(self.agy_bin)

    def _update_agy(self):
        """Runs `agy update`, which finishes before it returns.

        Auto-update is off, so this is how a reused sandbox gets new
        releases. On failure, the current binary stays.
        """
        try:
            result = subprocess.run(
                [self.agy_bin, "update"], env=self._merged_env(),
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=_AGY_UPDATE_TIMEOUT_S, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logging.warning(
                "agy update failed; keeping the current binary: %s", e)
            return
        output = _tail((result.stdout or "") + (result.stderr or ""), 500)
        if result.returncode != 0:
            logging.warning(
                "agy update failed (rc=%s); keeping the current binary: %s",
                result.returncode, output,
            )
            return
        logging.info("agy update: %s", output.strip())

    def _resolve_agy_version(self) -> str:
        """Returns ``agy@<version>`` from ``agy --version``, or ``agy`` if the
        binary does not report a version. The installer fetches the latest
        release, so this is the only record of which build ran."""
        try:
            result = subprocess.run(
                [self.agy_bin, "--version"], env=self._merged_env(),
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=30, check=False,
            )
        except (OSError, subprocess.TimeoutExpired) as e:
            logging.warning("agy --version failed: %s", e)
            return AGY_CLI
        lines = (result.stdout or "").strip().splitlines()
        version = lines[0].strip() if lines else ""
        if result.returncode != 0 or not version:
            logging.warning(
                "agy --version returned no version (rc=%s).", result.returncode,
            )
            return AGY_CLI
        logging.info("agy version: %s", version)
        return f"{AGY_CLI}@{version}"

    def _setup_auth(self):
        """Stages gcloud ADC into the sandbox so the sandboxed CLI
        authenticates without an interactive login.

        ``AGY_ADC_AUTH`` is what makes agy read ADC instead of its own OAuth
        token, and is set unconditionally: the harness overrides ``HOME``, so
        the sandbox has no token and agy would otherwise block on the
        device-code URL.

        A credential file is optional. Without one, agy uses the metadata
        server (Cloud Build, GCE, GKE Workload Identity). See
        _ensure_metadata_quota_project for the quota project in that mode.
        """
        self.env[ADC_AUTH_ENV_VAR] = "true"
        self._setup_gcloud_credentials(self.env, self.real_home, self.fake_home)

        # agy reads the merged env, where a shell-exported path counts just as
        # much as a config-supplied one.
        adc_path = (self.env.get("GOOGLE_APPLICATION_CREDENTIALS")
                    or os.environ.get("GOOGLE_APPLICATION_CREDENTIALS"))

        if adc_path and os.path.exists(adc_path):
            self.adc_path = adc_path
            logging.info("agy ADC resolved from %s", self.adc_path)
            self._ensure_quota_project()
            return

        # agy does not fall back when the variable names a missing file, so
        # a stale path would fail every turn with a generic login prompt.
        if adc_path:
            raise RuntimeError(
                f"GOOGLE_APPLICATION_CREDENTIALS is set to {adc_path}, which "
                "does not exist. Fix or unset it. If it is unset, agy uses "
                "the metadata server."
            )

        self.adc_path = None
        self._ensure_metadata_quota_project()
        logging.info(
            "agy found no ADC file; using the metadata server (quota project: "
            "%s).", self.env.get(QUOTA_PROJECT_ENV_VAR)
            or os.environ.get(QUOTA_PROJECT_ENV_VAR) or "metadata project",
        )

    def _ensure_metadata_quota_project(self) -> None:
        """Sets ``GOOGLE_CLOUD_QUOTA_PROJECT`` from ``env.GOOGLE_CLOUD_PROJECT``
        when no quota project is set.

        Without it, agy uses the metadata project. This keeps the quota
        project the same as on the credential-file path
        (_ensure_quota_project). A value set in the model config or the shell
        is kept.
        """
        if (self.env.get(QUOTA_PROJECT_ENV_VAR)
                or os.environ.get(QUOTA_PROJECT_ENV_VAR)):
            return
        project = self.env.get("GOOGLE_CLOUD_PROJECT")
        if project:
            self.env[QUOTA_PROJECT_ENV_VAR] = project

    def _ensure_quota_project(self) -> None:
        """Adds ``quota_project_id`` to the resolved ADC file when it is
        missing.

        With a credential file, agy reads its entitlement project from that
        field alone -- not GOOGLE_CLOUD_PROJECT, not GOOGLE_CLOUD_QUOTA_PROJECT,
        not settings.json. A stock service-account key has none, and without
        it agy's model registry comes back empty and every ``--model`` value,
        including its own default, is rejected as unknown.

        Raises on every path that cannot deliver the field: a run without it
        fails every turn.
        """
        try:
            with open(self.adc_path) as f:
                credentials = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            raise RuntimeError(
                f"agy ADC at {self.adc_path} is unreadable, so its "
                f"quota_project_id cannot be confirmed: {e}"
            ) from e

        if credentials.get("quota_project_id"):
            return

        project = (self.env.get("GOOGLE_CLOUD_PROJECT")
                   or credentials.get("project_id"))
        if not project:
            raise RuntimeError(
                f"agy ADC {self.adc_path} has no quota_project_id and no "
                "project is configured, so agy would list no models. Set "
                "GOOGLE_CLOUD_PROJECT in the model config's 'env' block, or "
                "add quota_project_id to the credential."
            )

        credentials["quota_project_id"] = project
        # Node-local scratch: a service-account key copy must not land on the
        # shared-PVC sandbox.
        try:
            fd, augmented = tempfile.mkstemp(prefix="agy-adc-", suffix=".json")
            with os.fdopen(fd, "w") as f:
                json.dump(credentials, f)
        except OSError as e:
            logging.warning("Failed to write augmented agy ADC: %s", e)
            return

        self.adc_path = augmented
        self.env["GOOGLE_APPLICATION_CREDENTIALS"] = augmented
        # Plaintext key on shared scratch: bound its lifetime to the generator
        # rather than leaving one behind per session for the life of the node.
        self._adc_cleanup = weakref.finalize(self, _shred_credential, augmented)
        logging.info(
            "agy ADC had no quota_project_id; using augmented copy at %s "
            "with project %s.", augmented, project,
        )

    def _setup_tools(self):
        """Writes the configured MCP servers and installs the skills."""
        mcp_servers_config = self.setup_config.get("mcp_servers", {})
        self._setup_mcp_servers(mcp_servers_config)
        if "fake_mcp_servers" in self.setup_config:
            self._setup_mcp_servers(self.setup_config["fake_mcp_servers"])

        skills_config = self.setup_config.get("skills", [])
        self._setup_skills(skills_config)

    def _configured_mcp_servers(self) -> list:
        return list(self.setup_config.get("mcp_servers") or {}) + list(
            self.setup_config.get("fake_mcp_servers") or {}
        )

    # stream-json event/step markers (agy --output-format stream-json).
    # Each line is one JSON object: an ``init`` event, many ``step_update``
    # events, then a final ``result`` event.
    _EVENT_RESULT = "result"
    # The ``status`` on the final ``result`` event; anything else (e.g.
    # "ERROR" from a timed-out/failed run) counts as a model error.
    _STATUS_SUCCESS = "SUCCESS"
    _STEP_TYPE_TOOL = "tool"
    # A tool step is emitted twice: ACTIVE when dispatched, then DONE
    # (success) or ERROR (failure) -- both carry the same ``step_index``.
    _STATE_DONE = "DONE"

    # cli.log line agy emits once it has resolved the model for a run, e.g.
    #   model_config_manager.go:157] Propagating selected model override to
    #   backend: label="Gemini 3.5 Flash (High)"
    # This is the only on-disk record of the *resolved* model: it appears
    # whether the model came from --model, settings.json, or agy's own default.
    # Used to label the stats bucket when no model is configured -- see
    # _detect_model_from_log.
    _MODEL_LABEL_RE = re.compile(
        r'Propagating selected model override to backend: label="([^"]+)"'
    )

    # Bucket label when the resolved model can't be determined from any source.
    _DEFAULT_MODEL_LABEL = "agy"

    # Fallback token bucket when the stream-json result carries no usage.
    _ZERO_TOKENS = {
        "input": 0, "prompt": 0, "candidates": 0,
        "total": 0, "cached": 0, "thoughts": 0, "tool": 0,
    }

    # Fatal log-line markers that mean MCP will not work in this run.
    _MCP_FATAL_MARKERS = (
        "Account ineligible",
        "failed to read mcp_config",
        "invalid mcp_config",
        "failed to start mcp instance",
        "failed to parse mcp_config_json",
    )

    # agy resolves --model only after it has populated the MCP schema cache, so
    # an unrecognized model leaves tool discovery looking healthy while every
    # turn exits 1 with an empty response and scores as poor model behaviour.
    _MODEL_FATAL_MARKER = "invalid model selection"

    # agy reports every ADC failure as the same generic stderr line. The cause
    # (missing file, revoked grant, metadata error) is only in the log.
    _AUTH_REQUIRED_MARKER = "authentication required"
    _AUTH_LOG_MARKER = "adcAuth:"
    _AUTH_OK_MARKER = "authenticated successfully"

    def _verify_runtime(self, configured_servers: list):
        """Runs a short ``agy -p`` probe. Confirms that ADC auth works, agy
        accepts the configured model, and each configured MCP server
        discovered at least one tool.

        Attachment is read from the schema cache
        (``<appDataDir>/mcp/<server>/<tool>.json``). agy can accept a bad
        server config, expose zero tools, and log no fatal error. The probe
        clears the cache first, so a stale cache cannot pass. MCP log markers
        only add detail to the error.
        """
        mcp_schema_root = os.path.join(self.app_data_dir, "mcp")
        for server in configured_servers:
            stale = os.path.join(mcp_schema_root, server)
            if os.path.isdir(stale):
                shutil.rmtree(stale, ignore_errors=True)

        log_dir = os.path.join(self.app_data_dir, "log")
        before = set(os.listdir(log_dir)) if os.path.isdir(log_dir) else set()

        env = self._merged_env()
        cmd = self._base_agy_command(
            self.agy_bin, "ping", model=self.model
        )
        try:
            probe = subprocess.run(
                cmd, env=env, cwd=self.fake_home,
                stdin=subprocess.DEVNULL, capture_output=True, text=True,
                timeout=120, check=False,
            )
        except (FileNotFoundError, subprocess.TimeoutExpired) as e:
            raise RuntimeError(
                f"agy startup probe failed to run: {e}. "
                f"Configured MCP servers: {configured_servers}.\n"
                f"STDOUT: \n{getattr(e, 'stdout', '')}\n"
                f"STDERR: \n{getattr(e, 'stderr', '')}"
            ) from e

        # Collect fatal log markers (diagnostic context for any failure).
        after = set(os.listdir(log_dir)) if os.path.isdir(log_dir) else set()
        new_logs = sorted(after - before)
        marker_hits = []
        model_hits = []
        auth_failures = []
        auth_ok = False
        if new_logs:
            probe_log = os.path.join(log_dir, new_logs[-1])
            try:
                with open(probe_log, "r") as f:
                    for line in f:
                        if any(m in line for m in self._MCP_FATAL_MARKERS):
                            marker_hits.append(line.rstrip())
                        if self._MODEL_FATAL_MARKER in line:
                            model_hits.append(line.rstrip())
                        if self._AUTH_LOG_MARKER in line:
                            entry = line[line.index(self._AUTH_LOG_MARKER):]
                            entry = entry.rstrip()
                            if self._AUTH_OK_MARKER in entry:
                                auth_ok = True
                            elif entry not in auth_failures:
                                auth_failures.append(entry)
            except OSError as e:
                logging.warning(
                    "agy startup probe log %s unreadable: %s", probe_log, e,
                )

        if (self._AUTH_REQUIRED_MARKER in (probe.stderr or "")
                or (auth_failures and not auth_ok)):
            msg = (
                "agy failed to authenticate with ADC. ADC in use: "
                f"{self.adc_path or 'metadata server (no ADC file)'}"
            )
            if auth_failures:
                msg += "\nProbe log auth errors:\n" + "\n".join(
                    f"  {h}" for h in auth_failures
                )
            msg += f"\nProbe STDERR:\n{_tail(probe.stderr)}"
            raise RuntimeError(msg)

        if model_hits:
            raise RuntimeError(
                f"agy rejected the configured model {self.model!r}. Check "
                "docs/agy_cli_agent_testing.md for ADC-supported models and "
                "accepted labels, or omit 'model' to use agy's default.\n"
                + "\n".join(f"  {h}" for h in model_hits)
            )

        # Authoritative check: each server must have discovered >=1 tool.
        failed = []
        loaded = {}
        for server in configured_servers:
            server_dir = os.path.join(mcp_schema_root, server)
            tools = []
            if os.path.isdir(server_dir):
                for f in sorted(os.listdir(server_dir)):
                    if not f.endswith(".json"):
                        continue
                    path = os.path.join(server_dir, f)
                    if self._is_tool_schema_file(path):
                        tools.append(f[:-len(".json")])
                    else:
                        logging.warning(
                            "agy MCP schema cache file %s is not a valid "
                            "tool schema; not counting it as a discovered "
                            "tool.", path,
                        )
            if tools:
                loaded[server] = sorted(tools)
            else:
                failed.append(server)

        if failed:
            msg = (
                f"agy MCP server(s) {failed} attached no tools "
                f"(no schemas under {mcp_schema_root}/<server>/). The "
                "server likely failed to load -- check the URL field "
                "(use 'httpUrl'; 'serverUrl' and 'url' also work), auth, and "
                "reachability. agy degrades silently to shell-outs when "
                "MCP tools are missing."
            )
            msg += (f"\nADC in use: "
                    f"{self.adc_path or 'metadata server (no ADC file)'}")
            if marker_hits:
                msg += "\nProbe log fatal markers:\n" + "\n".join(
                    f"  {h}" for h in marker_hits
                )
            # The only evidence left when the probe exits before writing a log.
            msg += f"\nProbe exit code: {probe.returncode}"
            msg += f"\nProbe STDOUT:\n{_tail(probe.stdout)}"
            msg += f"\nProbe STDERR:\n{_tail(probe.stderr)}"
            raise RuntimeError(msg)

        for server, tools in loaded.items():
            logging.info(
                "agy MCP server '%s' attached %d tools: %s",
                server, len(tools), tools,
            )

    @staticmethod
    def _is_tool_schema_file(path: str) -> bool:
        """Return True iff ``path`` holds a real agy tool-schema cache entry.

        agy writes one JSON file per discovered tool at attach time, each a
        JSON object carrying at least the tool's ``name``. We validate that
        shape rather than trusting any ``*.json`` present so a stray sidecar
        file or leftover junk in ``<appDataDir>/mcp/<server>/`` can't be
        miscounted as a discovered tool -- which would let a silent attach
        failure pass verification.
        """
        try:
            with open(path, "r") as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError):
            return False
        return isinstance(data, dict) and bool(data.get("name"))

    # A target is a git URL (to be cloned) rather than a local path when it
    # carries a remote scheme or ends in ``.git``.
    _GIT_URL_PATTERN = re.compile(r"^(https?|git|ssh)://|^git@|\.git(#.*)?$")

    def _setup_skills(self, skills: list):
        """Installs skill-bearing plugins via ``agy plugin install``.

        Skills are delivered as plugins -- there is no ``agy skills``
        subcommand -- so the harness shells out to ``agy plugin install``
        for each entry. Two input shapes are supported, matching codex_cli
        and claude_code:

        * ``"<target>"`` -- a local plugin directory or a git URL (cloned
          first; ``agy plugin install`` requires a directory target).
        * ``{"action": "install_from_repo", "url"|"path": "..."}`` -- same,
          via an explicit dict.

        A ``plugin@marketplace`` spec is not a reliable target; use a git
        URL or local directory. See docs/agy_cli_agent_testing.md.
        """
        if not skills:
            return

        clone_workdir = os.path.join(self.app_data_dir, ".skill_clones")
        os.makedirs(clone_workdir, exist_ok=True)

        setup_env = self._merged_env()

        installed_any = False
        for skill_config in skills:
            target = self._resolve_skill_target(skill_config)
            if not target:
                continue
            if self._GIT_URL_PATTERN.search(target):
                target = self._clone_skill_repo(
                    target, clone_workdir, setup_env
                )
                if not target:
                    continue
            if self._install_agy_plugin(target, setup_env):
                installed_any = True

        if installed_any:
            self._log_installed_plugins()

    def _resolve_skill_target(self, skill_config) -> str:
        """Maps a skills-config entry to an ``agy plugin install`` target.

        Returns an install target (local dir or git URL) or an empty
        string when the entry is unusable.
        """
        if isinstance(skill_config, str):
            return skill_config
        if isinstance(skill_config, dict):
            action = skill_config.get("action")
            if action == "install_from_repo":
                target = skill_config.get("url") or skill_config.get("path")
                if not target:
                    logging.warning(
                        "install_from_repo requires 'url' or 'path': %s",
                        skill_config,
                    )
                return target or ""
            logging.warning(
                "Unsupported skill action %r; use a string target or "
                "install_from_repo.",
                action,
            )
            return ""
        logging.warning("Unsupported skill config entry: %r", skill_config)
        return ""

    def _install_agy_plugin(self, target: str, env: dict) -> bool:
        """Runs ``agy plugin install <target>``; returns True on success."""
        cmd = [self.agy_bin, "plugin", "install", target]
        result = self._execute_cli_command(cmd, env=env, cwd=self.fake_home)
        if result.returncode != 0:
            logging.error(
                "agy plugin install '%s' failed (rc=%s): %s",
                target, result.returncode,
                (result.stderr or result.stdout or "").strip(),
            )
            return False
        logging.info("Installed agy plugin from '%s'", target)
        return True

    def _log_installed_plugins(self):
        """Logs plugin names registered in the agy import manifest."""
        try:
            with open(self.plugin_manifest_path, "r") as f:
                manifest = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logging.warning(
                "Could not read agy plugin manifest at %s: %s",
                self.plugin_manifest_path, e,
            )
            return
        # The manifest is ``{"imports": [{"name": ...}, ...]}``; older/other
        # shapes may use a ``plugins`` list or a name-keyed dict.
        plugins = manifest.get("imports", manifest.get("plugins", manifest))
        if isinstance(plugins, list):
            names = sorted(
                p.get("name", str(p)) if isinstance(p, dict) else str(p)
                for p in plugins
            )
        elif isinstance(plugins, dict):
            names = sorted(plugins.keys())
        else:
            names = []
        logging.info("agy registered plugins: %s", names)

    def _clone_skill_repo(self, url: str, workdir: str, env: dict):
        """Clones a skill repo and returns the clone directory, or None on
        failure.

        ``<url>#<ref>`` pins the clone with ``git clone --depth 1 --branch
        <ref>``. ``<ref>`` must be a branch or tag. A commit SHA fails: a
        shallow fetch by SHA needs ``uploadpack.allowAnySHA1InWant`` on the
        server, and common hosts such as GitHub do not enable it.
        """
        clone_url, _, version_tag = url.partition("#")
        repo_name = re.sub(r"\.git$", "", clone_url.rstrip("/").split("/")[-1])
        clone_target = os.path.join(workdir, repo_name)
        if os.path.exists(clone_target):
            shutil.rmtree(clone_target)

        cmd = ["git", "clone", "--depth", "1"]
        if version_tag:
            cmd.extend(["--branch", version_tag])
        cmd.extend([clone_url, clone_target])

        try:
            result = subprocess.run(
                cmd, stdin=subprocess.DEVNULL, capture_output=True,
                text=True, check=False, env=env, timeout=120,
            )
            if result.returncode != 0:
                logging.error(
                    "Failed to clone repo '%s': %s", url, result.stderr.strip()
                )
                return None
            logging.info("Cloned agy skill repo '%s' to %s", url, clone_target)
            return clone_target
        except subprocess.TimeoutExpired:
            logging.error("Cloning repo '%s' timed out", url)
            return None

    def _setup_mcp_servers(self, mcp_servers_config: dict):
        """Writes MCP servers into ``<HOME>/.gemini/config/mcp_config.json``
        under the ``mcpServers`` key. The agy binary defines this path and
        key.

        This step only writes the config. _verify_runtime confirms that each
        server attaches.
        """
        if not mcp_servers_config:
            return

        current_config = {}
        try:
            raw = self._read_mcp_config_text()
            if raw is not None and raw.strip():
                current_config = json.loads(raw)
        except json.JSONDecodeError:
            logging.warning(
                "Invalid JSON in agy mcp_config at %s; overwriting.",
                self.mcp_config_path,
            )

        existing = current_config.setdefault("mcpServers", {})
        for stale in [k for k in existing if k not in mcp_servers_config]:
            logging.info("Removing stale MCP server configuration: %s", stale)
            del existing[stale]
        for server_name, config in mcp_servers_config.items():
            existing[server_name] = self._translate_mcp_config(
                server_name, dict(config)
            )
            logging.info("Configured MCP server: %s", server_name)

        self._write_mcp_config_atomically(current_config)

    def _translate_mcp_config(self, server_name: str, config: dict) -> dict:
        """Normalizes a cross-harness MCP server config into agy's schema.

        Maps the common gemini-style ``httpUrl`` alias to ``serverUrl``, agy's
        native field. ``serverUrl`` and ``url`` are accepted by agy
        directly and need no translation.

        When ``authProviderType: google_credentials`` is paired with
        ``oauth.scopes``, agy's built-in ADC provider ignores ``oauth.scopes``
        and hardcodes the ``cloud-platform`` scope. In that case, we mint a
        scoped Bearer token via ``gcloud`` and inject it into
        ``headers.Authorization`` (which overrides agy's built-in token header
        while preserving ``x-goog-user-project`` and skipping OAuth discovery).
        """
        if "httpUrl" in config and "serverUrl" not in config:
            config["serverUrl"] = config.pop("httpUrl")

        if config.get("authProviderType") == "google_credentials":
            scopes = mcp_client.extract_mcp_oauth_scopes(config)
            if scopes:
                oauth_block = config.get("oauth")
                if isinstance(oauth_block, dict):
                    oauth_block = dict(oauth_block)
                    oauth_block.pop("scopes", None)
                    if oauth_block:
                        config["oauth"] = oauth_block
                    else:
                        config.pop("oauth", None)

                has_custom_scopes = any(
                    s != _CLOUD_PLATFORM_SCOPE for s in scopes
                )
                if has_custom_scopes:
                    headers = dict(config.get("headers") or {})
                    if "Authorization" not in headers:
                        self._scoped_mcp_servers[server_name] = scopes
                        token, _ = self._get_scoped_gcloud_access_token(scopes)
                        if token:
                            headers["Authorization"] = f"Bearer {token}"
                            config["headers"] = headers
                        else:
                            logging.warning(
                                "MCP server '%s' requires google_credentials "
                                "with scopes %s, but failed to fetch an "
                                "access token via gcloud.",
                                server_name,
                                scopes,
                            )

        return config

    def _get_scoped_gcloud_access_token(
        self, scopes: list[str]
    ) -> tuple[str, bool]:
        """Returns ``(token, from_cache)`` for ``scopes``, re-minting near expiry."""
        cache_key = tuple(scopes)
        now = time.monotonic()
        cached = self._scoped_token_cache.get(cache_key)
        if cached is not None:
            token, minted_at = cached
            if now - minted_at < _SCOPED_TOKEN_REFRESH_INTERVAL_S:
                return token, True
        token = self._fetch_gcloud_access_token(scopes=scopes)
        if token:
            self._scoped_token_cache[cache_key] = (token, time.monotonic())
        return token, False

    def _fetch_gcloud_access_token(
        self, scopes: Optional[list[str]] = None
    ) -> str:
        """Fetches a Google Cloud access token for scoped MCP `google_credentials` auth."""
        if not scopes:
            return ""
        mcp_client.validate_oauth_scopes(scopes)
        token_env = os.environ.copy()
        adc = self.env.get("GOOGLE_APPLICATION_CREDENTIALS")
        if adc and os.path.exists(adc):
            token_env["GOOGLE_APPLICATION_CREDENTIALS"] = adc

        cmd = [
            "gcloud",
            "auth",
            "application-default",
            "print-access-token",
            f"--scopes={','.join(scopes)}",
        ]
        try:
            result = subprocess.run(
                cmd,
                stdin=subprocess.DEVNULL,
                check=True,
                capture_output=True,
                text=True,
                env=token_env,
                timeout=_GCLOUD_TOKEN_TIMEOUT_S,
            )
            return result.stdout.strip()
        except subprocess.TimeoutExpired:
            logging.warning(
                "gcloud print-access-token timed out after %ss for scopes %s",
                _GCLOUD_TOKEN_TIMEOUT_S,
                scopes,
            )
            return ""
        except subprocess.CalledProcessError as e:
            logging.warning(
                "gcloud print-access-token failed for scopes %s (rc=%s): %s",
                scopes,
                e.returncode,
                (e.stderr or "").strip(),
            )
            return ""
        except FileNotFoundError as e:
            logging.warning(
                "gcloud binary not found while minting scoped MCP token: %s",
                e,
            )
            return ""

    @staticmethod
    def _mcp_config_stat_key(st: os.stat_result) -> tuple[int, int, int, int]:
        return (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)

    def _read_mcp_config_text(
        self, *, dir_fd: Optional[int] = None, filename: Optional[str] = None
    ) -> Optional[str]:
        """Reads ``mcp_config.json`` without following symlinks.

        Returns ``None`` if the file or a parent directory does not exist.
        Raises ``OSError`` if any path segment or the file is a symlink or
        non-regular file.
        """
        owns_dir_fd = dir_fd is None
        if owns_dir_fd:
            try:
                dir_fd, filename = open_confined_dir_fd(
                    self.mcp_config_path, self.fake_home, create=False
                )
            except FileNotFoundError:
                return None
        try:
            file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            if hasattr(os, "O_CLOEXEC"):
                file_flags |= os.O_CLOEXEC
            try:
                fd = os.open(filename, file_flags, dir_fd=dir_fd)
            except FileNotFoundError:
                return None
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise OSError(
                        f"Refusing to read non-regular file: "
                        f"{self.mcp_config_path}"
                    )
                with os.fdopen(fd, "r", encoding="utf-8") as f:
                    fd = -1
                    return f.read()
            finally:
                if fd != -1:
                    os.close(fd)
        finally:
            if owns_dir_fd:
                os.close(dir_fd)

    def _write_mcp_config_atomically(
        self,
        cfg: dict,
        *,
        dir_fd: Optional[int] = None,
        filename: Optional[str] = None,
    ) -> None:
        """Atomically writes ``mcp_config.json`` with mode 0600 inside
        ``self.fake_home`` without following symlinks."""
        owns_dir_fd = dir_fd is None
        if owns_dir_fd:
            dir_fd, filename = open_confined_dir_fd(
                self.mcp_config_path, self.fake_home, create=True
            )
        tmp_name = None
        try:
            try:
                existing_st = os.stat(
                    filename, dir_fd=dir_fd, follow_symlinks=False
                )
            except FileNotFoundError:
                existing_st = None
            if existing_st is not None and not stat.S_ISREG(
                existing_st.st_mode
            ):
                raise OSError(
                    f"Refusing to overwrite non-regular file: "
                    f"{self.mcp_config_path}"
                )

            data = json.dumps(cfg, indent=2).encode("utf-8")
            file_flags = (
                os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            )
            if hasattr(os, "O_CLOEXEC"):
                file_flags |= os.O_CLOEXEC

            fd = -1
            for _ in range(16):
                candidate = f".mcp_config_{secrets.token_hex(8)}.tmp"
                try:
                    fd = os.open(candidate, file_flags, 0o600, dir_fd=dir_fd)
                    tmp_name = candidate
                    break
                except FileExistsError:
                    continue
            if fd == -1 or tmp_name is None:
                raise OSError(
                    f"Failed to create unique temp file for "
                    f"{self.mcp_config_path}"
                )

            try:
                os.fchmod(fd, 0o600)
                with os.fdopen(fd, "wb") as f:
                    fd = -1
                    f.write(data)
                    f.flush()
                    written_stat = self._mcp_config_stat_key(
                        os.fstat(f.fileno())
                    )
            finally:
                if fd != -1:
                    os.close(fd)

            os.replace(
                tmp_name, filename, src_dir_fd=dir_fd, dst_dir_fd=dir_fd
            )
            tmp_name = None
            self._mcp_config_stat = written_stat
        finally:
            if tmp_name is not None:
                try:
                    os.unlink(tmp_name, dir_fd=dir_fd)
                except OSError:
                    pass
            if owns_dir_fd:
                os.close(dir_fd)

    def _refresh_scoped_mcp_tokens(self) -> None:
        """Refreshes Bearer tokens in mcp_config.json for scoped MCP servers."""
        if not self._scoped_mcp_servers:
            return
        with self._mcp_config_lock:
            now = time.monotonic()
            try:
                dir_fd, filename = open_confined_dir_fd(
                    self.mcp_config_path, self.fake_home, create=False
                )
            except FileNotFoundError:
                return
            except (OSError, ValueError) as e:
                logging.warning(
                    "Refusing to refresh scoped MCP tokens in %s: %s",
                    self.mcp_config_path,
                    e,
                )
                return

            try:
                try:
                    st = os.stat(
                        filename, dir_fd=dir_fd, follow_symlinks=False
                    )
                except FileNotFoundError:
                    return
                except OSError as e:
                    logging.warning(
                        "Refusing to refresh scoped MCP tokens in %s: %s",
                        self.mcp_config_path,
                        e,
                    )
                    return
                if not stat.S_ISREG(st.st_mode):
                    logging.warning(
                        "Refusing to refresh scoped MCP tokens in non-regular "
                        "file %s",
                        self.mcp_config_path,
                    )
                    return

                current_stat = self._mcp_config_stat_key(st)
                file_changed = (
                    self._mcp_config_stat is None
                    or current_stat != self._mcp_config_stat
                )
                cache_stale = any(
                    (cached := self._scoped_token_cache.get(tuple(scopes)))
                    is None
                    or now - cached[1] >= _SCOPED_TOKEN_REFRESH_INTERVAL_S
                    for scopes in self._scoped_mcp_servers.values()
                )
                if not file_changed and not cache_stale:
                    return

                try:
                    raw = self._read_mcp_config_text(
                        dir_fd=dir_fd, filename=filename
                    )
                    if raw is None:
                        return
                    cfg = json.loads(raw)
                except (OSError, ValueError, json.JSONDecodeError) as e:
                    logging.warning(
                        "Failed to read %s while refreshing scoped MCP "
                        "tokens: %s",
                        self.mcp_config_path,
                        e,
                    )
                    return

                mcp_servers = cfg.get("mcpServers")
                if not isinstance(mcp_servers, dict):
                    return

                updated = False
                for server_name, scopes in self._scoped_mcp_servers.items():
                    server_cfg = mcp_servers.get(server_name)
                    if not isinstance(server_cfg, dict):
                        continue
                    token, _ = self._get_scoped_gcloud_access_token(scopes)
                    if token:
                        headers = dict(server_cfg.get("headers") or {})
                        headers["Authorization"] = f"Bearer {token}"
                        server_cfg["headers"] = headers
                        updated = True
                    else:
                        logging.warning(
                            "Failed to refresh scoped MCP token for '%s'; "
                            "keeping existing Authorization header.",
                            server_name,
                        )

                if updated:
                    try:
                        self._write_mcp_config_atomically(
                            cfg, dir_fd=dir_fd, filename=filename
                        )
                    except (OSError, ValueError) as e:
                        logging.warning(
                            "Failed to refresh scoped MCP token in %s: %s",
                            self.mcp_config_path,
                            e,
                        )
            finally:
                os.close(dir_fd)

    def _merged_env(self, extra: dict | None = None) -> dict:
        """Returns the process environment overlaid with the generator's
        configured env (and an optional per-call ``extra``)."""
        env = os.environ.copy()
        # YAML gives ints/bools for unquoted scalars; subprocess needs strings.
        env.update({str(k): str(v) for k, v in self.env.items()})
        if extra:
            env.update({str(k): str(v) for k, v in extra.items()})
        return env

    @staticmethod
    def _base_agy_command(
        cli: str, prompt: str, resume: bool = False, model: str = None,
        output_format: str = None, log_file: str = None,
        timeout: str = None, add_dir: str = None,
        conversation_id: str = None,
    ) -> list:
        """Builds the ``agy -p`` argv for eval turns and the startup probe.

        Each optional argument adds a flag only when set:

        * ``model`` -> ``--model``, a UI label or slug (for example
          ``gemini-3.1-pro-low``). agy rejects unknown values. Without it,
          agy uses its default model. See docs/agy_cli_agent_testing.md.
        * ``output_format`` -> ``--output-format``. Eval turns pass
          ``stream-json``. The probe omits it.
        * ``log_file`` -> ``--log-file``, so model detection reads this run's
          log.
        * ``timeout`` -> ``--print-timeout`` (for example ``20m``). Without
          it, agy uses its own default.
        * ``add_dir`` -> ``--add-dir``. The cwd alone is not enough: without
          a registered workspace, agy runs shell and write tools in
          ``<appDataDir>/scratch``.
        * ``conversation_id`` -> ``--conversation``, only with ``resume``.
          Without an ID, agy starts a new conversation. The harness never
          uses ``--continue`` because it picks the most recent conversation
          in the sandbox, which can belong to another scenario.
        """
        command = [cli, "-p", prompt, "--dangerously-skip-permissions"]
        if model:
            command += ["--model", model]
        if output_format:
            command += ["--output-format", output_format]
        if log_file:
            command += ["--log-file", log_file]
        if timeout:
            command += ["--print-timeout", timeout]
        if add_dir:
            command += ["--add-dir", add_dir]
        if resume and conversation_id:
            command += ["--conversation", conversation_id]
        return command

    def generate_internal(self, cli_cmd, timeout_seconds=None):
        if not isinstance(cli_cmd, CLICommand):
            cli_cmd = CLICommand(self.agy_bin, str(cli_cmd))
        return self._run_agy_cli(cli_cmd, timeout_seconds=timeout_seconds)

    def _execute_cli_command(
        self, command, env=None, cwd=None, timeout_seconds=None
    ) -> subprocess.CompletedProcess:
        try:
            return subprocess.run(
                command,
                stdin=subprocess.DEVNULL, capture_output=True,
                text=True,
                check=False,
                env=env,
                cwd=cwd if cwd else self.fake_home,
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as e:
            stdout_str = e.stdout if isinstance(e.stdout, str) else (e.stdout.decode() if e.stdout else "")
            stderr_str = f"TimeoutError: Command timed out after {timeout_seconds} seconds"
            if e.stderr:
                err_text = e.stderr if isinstance(e.stderr, str) else e.stderr.decode()
                stderr_str = f"{stderr_str}\n{err_text}"
            return subprocess.CompletedProcess(
                command, 124, stdout_str, stderr_str
            )
        except FileNotFoundError:
            return subprocess.CompletedProcess(
                command, 127, "", f"Error: Command not found: {command[0]}"
            )
        except OSError as e:
            logging.warning("agy CLI invocation failed: %s", e)
            return subprocess.CompletedProcess(
                command, 1, "", f"An unexpected error occurred: {e}"
            )

    def _run_agy_cli(self, cli_cmd: CLICommand, timeout_seconds=None):
        self._refresh_scoped_mcp_tokens()
        env = self._merged_env(cli_cmd.env)
        # Registered via --add-dir below, fake_home fallback included: without
        # that, a scenario with no work_dir writes to <appDataDir>/scratch
        # instead of the cwd, unlike the other CLI harnesses.
        cwd = cli_cmd.cwd if cli_cmd.cwd else self.fake_home
        # Always run the session binary. cli_cmd.cli holds the agent_version
        # label from the evaluator, not a path.
        command = self._base_agy_command(
            self.agy_bin, cli_cmd.prompt, cli_cmd.resume, self.model,
            output_format="stream-json", log_file=self.cli_log_path,
            timeout=self.timeout, add_dir=cwd,
            conversation_id=cli_cmd.session_id,
        )
        result = self._execute_cli_command(command, env=env, cwd=cwd, timeout_seconds=timeout_seconds)

        # Parse whenever agy emitted a stream, even on a non-zero exit: a
        # timed-out/errored run still ends in a ``result`` event carrying real
        # usage tokens and the tool calls made, which we want to keep. Empty
        # stdout (e.g. binary not found) is left for safe_generate to flag.
        if result.stdout:
            try:
                result.stdout = self._parse_stream_json(result.stdout)
            except Exception:
                logging.exception("Failed to parse agy stream-json output")

        return result

    @staticmethod
    def _unwrap_agy_mcp_args(raw_args: dict, is_mcp: bool) -> dict:
        """Returns the real MCP-tool arguments for a ``call_mcp_tool`` call.

        The wrapper's ``Arguments`` field is a JSON ``RawMessage`` -- it may
        arrive already parsed (dict) or as a JSON-encoded string. For native
        (non-MCP) tools (``is_mcp`` False) the args are returned unchanged.
        """
        if not is_mcp:
            return raw_args
        for key in ("Arguments", "arguments", "args"):
            if key in raw_args:
                inner = raw_args[key]
                if isinstance(inner, str):
                    try:
                        return json.loads(inner)
                    except (json.JSONDecodeError, ValueError):
                        return {"_raw": inner}
                if isinstance(inner, dict):
                    return inner
                return {"_raw": inner}
        return {}

    def _detect_model_from_log(self):
        """Best-effort: read the resolved model label from the cli log.

        Reads ``self.cli_log_path`` (pinned via ``--log-file``) and returns the
        last ``label="..."`` agy logged (see ``_MODEL_LABEL_RE``), or None if
        the log is missing/unreadable or carries no such line. Used only as a
        fallback when no model is configured, so any failure degrades
        gracefully to the default label.
        """
        label = None
        try:
            with open(self.cli_log_path, "r") as f:
                for line in f:
                    match = self._MODEL_LABEL_RE.search(line)
                    if match:
                        label = match.group(1)
        except OSError:
            return None
        return label

    def _parse_stream_json(self, stdout: str, fallback_response: str = "") -> str:
        """Builds the stats envelope from agy's ``--output-format stream-json``
        output: newline-delimited JSON events (``init``, ``step_update`` x N,
        ``result``). The stream is per-invocation, so no cross-turn slicing is
        needed.
        """
        final_obj = {"session_id": "", "response": "", "stats": {}}

        events = []
        for line in stdout.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            # agy emits one JSON object per line, but a stray scalar/array
            # (e.g. a serialized warning) parses cleanly; skip non-objects so
            # downstream ``.get`` calls can't raise on them.
            if isinstance(event, dict):
                events.append(event)
        if not events:
            final_obj["response"] = fallback_response
            return json.dumps(final_obj, indent=2)

        result = next(
            (e["result"] for e in events
             if e.get("event") == self._EVENT_RESULT
             and isinstance(e.get("result"), dict)),
            {},
        )
        final_obj["session_id"] = (
            result.get("conversation_id")
            or next((e.get("conversation_id", "") for e in events), "")
        )
        final_obj["response"] = result.get("response") or fallback_response

        duration_ms = int(result.get("duration_seconds", 0) * 1000)
        final_obj["stats"]["models"] = self._build_models_stats(
            duration_ms, result.get("usage") or {}, result.get("status")
        )
        final_obj["stats"]["tools"] = self._build_tools_stats(
            self._collect_tool_calls(events)
        )
        return json.dumps(final_obj, indent=2)

    def _collect_tool_calls(self, events: list) -> list:
        """Collapses ``tool`` step_update events into one record per call.

        Each tool step is emitted as ACTIVE (dispatch) then DONE/ERROR
        (outcome), sharing a ``step_index``. We key on ``step_index`` so the
        terminal event's state and duration land on the same record, and
        preserve first-seen order.
        """
        by_index = {}
        order = []
        for event in events:
            step = event.get("step_update")
            if not isinstance(step, dict):
                continue
            if step.get("step_type") != self._STEP_TYPE_TOOL:
                continue
            idx = step.get("step_index")
            info = step.get("tool_info") or {}
            record = by_index.get(idx)
            if record is None:
                record = {"name": None, "args": {}, "state": None,
                          "duration_ms": 0}
                by_index[idx] = record
                order.append(idx)
            record["name"] = step.get("tool_name") or record["name"]
            if info.get("parameters") is not None:
                record["args"] = info["parameters"]
            state = step.get("state")
            if state in (self._STATE_DONE, "ERROR"):
                record["state"] = state
                record["duration_ms"] = int(
                    step.get("duration_seconds", 0) * 1000
                )
        return [by_index[i] for i in order]

    def _build_tools_stats(self, tool_calls: list) -> dict:
        """Aggregates per-tool call/success/fail/duration counts into the
        ``tools`` stats envelope. A call counts as a success iff its terminal
        state is ``DONE`` (``ERROR`` or no terminal event is a failure)."""
        tools_by_name = {}
        for call in tool_calls:
            raw_name = call["name"] or "unknown"
            raw_args = call["args"] or {}
            # Unwrap call_mcp_tool so scorers see <server>__<tool> and MCP args.
            is_mcp = parse_agy_mcp_tool_call(raw_name, raw_args) is not None
            tname = canonicalize_agy_tool_name(raw_name, raw_args)
            call_args = self._unwrap_agy_mcp_args(raw_args, is_mcp)
            slot = tools_by_name.setdefault(tname, {
                "count": 0, "success": 0, "fail": 0, "durationMs": 0,
                "parameters": [],
                "decisions": {
                    "accept": 0, "reject": 0, "modify": 0, "auto_accept": 0,
                },
            })
            slot["count"] += 1
            slot["parameters"].append(call_args)
            slot["decisions"]["accept"] += 1
            slot["decisions"]["auto_accept"] += 1
            if call["state"] == self._STATE_DONE:
                slot["success"] += 1
            else:
                slot["fail"] += 1
            slot["durationMs"] += call["duration_ms"]

        return {
            "totalCalls": len(tool_calls),
            "totalSuccess": sum(s["success"] for s in tools_by_name.values()),
            "totalFail": sum(s["fail"] for s in tools_by_name.values()),
            "totalDurationMs": sum(
                s["durationMs"] for s in tools_by_name.values()
            ),
            "decisions": {
                "accept": len(tool_calls),
                "reject": 0,
                "modify": 0,
                "auto_accept": len(tool_calls),
            },
            "byName": tools_by_name,
        }

    def _build_models_stats(
        self, total_duration_ms: int, usage: dict = None, status: str = None
    ) -> dict:
        """Builds the ``models`` stats bucket for the turn.

        stream-json carries token ``usage`` but no model name, so the bucket
        is keyed by the configured model label (matching claude_code/
        codex_cli). When no model is configured, recover the model agy
        actually resolved (its default) from the cli log; fall back to a
        generic label only if even that is unavailable.

        ``status`` is the final ``result`` event's status; a present,
        non-``SUCCESS`` value (e.g. a timed-out/failed run whose stream we
        still parse) counts as one model error. A missing status is treated
        as no error, so a partial stream is not misreported as a failure.
        """
        model_name = (
            self.model
            or self._detect_model_from_log()
            or self._DEFAULT_MODEL_LABEL
        )
        tokens = self._map_usage_tokens(usage)
        errors = 1 if status and status != self._STATUS_SUCCESS else 0
        return {
            model_name: {
                "api": {
                    "totalRequests": 1,
                    "totalErrors": errors,
                    "totalLatencyMs": total_duration_ms,
                },
                "tokens": tokens,
                "roles": {
                    "main": {
                        "totalRequests": 1,
                        "totalErrors": errors,
                        "totalLatencyMs": total_duration_ms,
                        "tokens": dict(tokens),
                    },
                },
            }
        }

    def _map_usage_tokens(self, usage: dict) -> dict:
        """Maps agy's stream-json ``usage`` block onto the stats token bucket.

        agy reports input/output/thinking/total; ``cached`` and ``tool`` are
        not exposed and stay zero. ``prompt`` mirrors ``input`` and
        ``candidates`` mirrors ``output`` to match the other CLI adapters.
        """
        if not usage:
            return dict(self._ZERO_TOKENS)
        input_tokens = usage.get("input_tokens", 0)
        output_tokens = usage.get("output_tokens", 0)
        return {
            "input": input_tokens,
            "prompt": input_tokens,
            "candidates": output_tokens,
            "total": usage.get("total_tokens", 0),
            "cached": 0,
            "thoughts": usage.get("thinking_tokens", 0),
            "tool": 0,
        }

    @property
    def version(self) -> str:
        return self.agy_cli_version

    def parse_response(self, stdout: str) -> dict:
        if not stdout:
            return {}
        try:
            return json.loads(stdout)
        except json.JSONDecodeError:
            logging.error("Failed to parse JSON response: %s...", stdout[:100])
            return {}

    def extract_tools(self, stdout: str) -> list:
        """Extracts the list of tools used from the CLI output."""
        output_json = self.parse_response(stdout)
        try:
            return list(output_json["stats"]["tools"]["byName"].keys())
        except (KeyError, TypeError):
            return []

    def extract_skills(self, stdout: str) -> list:
        """Extracts activated skill names from paths in the turn's tool calls.

        agy has no skill tool. A skill is activated by reading its SKILL.md and
        re-used by running its scripts, so both show up only as a path.
        """
        output_json = self.parse_response(stdout)
        try:
            by_name = output_json["stats"]["tools"]["byName"]
        except (KeyError, TypeError):
            return []

        installed = self._installed_skills()
        skills = []
        for tool_stats in by_name.values():
            for params in tool_stats.get("parameters") or []:
                for value in params.values():
                    if not isinstance(value, str):
                        continue
                    for name in _SKILL_PATH_PATTERN.findall(value):
                        if name in installed and name not in skills:
                            skills.append(name)
        return skills

    def _installed_skills(self) -> set:
        """Skill directory names carried by the sandbox's installed plugins."""
        pattern = os.path.join(
            self.config_dir, "plugins", "*", "skills", "*", "SKILL.md")
        return {os.path.basename(os.path.dirname(p))
                for p in glob.glob(pattern)}

    def safe_generate(
        self, cli_cmd: CLICommand, timeout_seconds: Optional[float] = None
    ) -> subprocess.CompletedProcess:
        result = self.generate_internal(cli_cmd, timeout_seconds=timeout_seconds)
        if isinstance(result, str):
            return subprocess.CompletedProcess(
                args=[], returncode=0, stdout=result
            )

        if not result.stdout and result.returncode != 0:
            result.stderr += "\nError: Generator returned empty response."
        return result

    def create_command(
        self, cli: str, prompt: str, env: dict = None, resume: bool = False,
        session_id: str = None, cwd: str = None,
    ) -> CLICommand:
        # ``cli`` is the agent_version label from the evaluator, not a path,
        # so it is ignored. The command always runs self.agy_bin. Only the
        # per-call env is stored here. _run_agy_cli merges it with self.env
        # and the process env at run time.
        return CLICommand(cli=self.agy_bin, prompt=prompt, env=env or {},
                          resume=resume, cwd=cwd, session_id=session_id)
