from .agent_cli import AgentCliGenerator, AgentSetupError, write_owner_only_file
from . import mcp_client
from .tool_naming import canonicalize_claude_tool_name
import subprocess
import os
import json
import logging
try:
    import pwd
except ImportError:
    pwd = None
import shlex
import re
import shutil
import stat
import threading
import time
from typing import Optional, Union, Dict, List
import uuid
from util import context, safepath
from util.config import MAX_SETUP_FILE_BYTES

# Session sandboxes under eval_server.py. The volume is shared across sessions.
SESSIONS_ROOT = "/tmp_sessions"

# The non-root account that runs Claude Code when EvalBench runs as root.
# evalbench_service/Dockerfile creates it.
CLAUDE_USER = "claudeuser"


def _chown_tree(root: str, uid: int, gid: int) -> None:
    """Gives a directory tree to an account. Does not follow symbolic links.

    The agent can write to the tree, so a link in it must not move the change
    to a file outside the tree. A file with more than one hard link can also
    be a file outside the tree, so it keeps its owner.
    """
    root = os.path.normpath(root)
    for _, dirnames, filenames, dirfd in os.fwalk(root):
        os.chown(dirfd, uid, gid)
        for name in dirnames + filenames:
            try:
                info = os.stat(name, dir_fd=dirfd, follow_symlinks=False)
                if info.st_uid == uid and info.st_gid == gid:
                    continue
                if stat.S_ISREG(info.st_mode) and info.st_nlink > 1:
                    continue
                os.chown(name, uid, gid, dir_fd=dirfd, follow_symlinks=False)
            except FileNotFoundError:
                continue  # The entry went away during the walk.


def _check_work_dir(work_dir: str, non_root: dict) -> None:
    """Checks access as Claude's user, including ACLs and parent directories."""
    # Resolving the final "/." requires search permission on work_dir itself.
    try:
        result = subprocess.run(
            ["/usr/bin/test", "-w", os.path.join(work_dir, ".")],
            env={}, stdin=subprocess.DEVNULL, **non_root,
        )
    except OSError as e:
        raise AgentSetupError(
            f"Cannot check work_dir as '{CLAUDE_USER}' ({type(e).__name__})"
        ) from None
    if result.returncode != 0:
        raise AgentSetupError(
            f"Claude Code runs as '{CLAUDE_USER}' and cannot write to work_dir "
            "outside the sandbox home. Choose a directory that "
            f"'{CLAUDE_USER}' can enter and write to."
        )


class CLICommand:
    def __init__(self, cli, prompt, env=None, resume=False, session_id=None, allowedTools=None, cwd=None):
        self.cli = cli
        self.prompt = prompt
        self.env = env if env else {}
        self.resume = resume
        self.session_id = session_id
        self.allowedTools = allowedTools
        self.cwd = cwd


class ClaudeCodeGenerator(AgentCliGenerator):
    """Generator queries using Claude Code CLI."""

    def __init__(self, querygenerator_config):
        super().__init__(querygenerator_config)
        self.name = "claude_code"

        self.real_home = os.environ.get("HOME", os.path.expanduser("~"))

        # If running via eval_server.py (gRPC), use session-specific path in shared volume
        self._shared_sandbox = self._is_shared_sandbox()
        if self._shared_sandbox:
            session_id = self._server_session_id()
            self.fake_home = os.path.join(
                SESSIONS_ROOT, session_id, "fake_home")
        else:
            self.fake_home = os.path.abspath(
                os.path.join(".venv", "fake_home_claude"))

        self.claude_config_dir = os.path.join(self.fake_home, ".claude")

        os.makedirs(self.fake_home, exist_ok=True)
        os.makedirs(self.claude_config_dir, exist_ok=True)

        # Stop now if EvalBench is root and has no account for Claude Code.
        non_root = self._non_root_account()

        self.env = querygenerator_config.get("env") or {}
        self.env["HOME"] = self.fake_home

        api_key = self.env.get("ANTHROPIC_API_KEY") or os.environ.get("ANTHROPIC_API_KEY")

        # Ignore unfilled template placeholders (e.g. "<API_KEY>"). Left as-is
        # they are truthy, so they silently disable Vertex (use_vertex: true)
        # and make Claude Code fail with "Invalid API key".
        if api_key and api_key.strip().startswith("<"):
            logging.warning(
                f"Ignoring placeholder ANTHROPIC_API_KEY value {api_key!r}.")
            self.env.pop("ANTHROPIC_API_KEY", None)
            api_key = None

        if api_key:
            self.env["ANTHROPIC_API_KEY"] = api_key
            self.use_vertex = False
            self.env.pop("CLAUDE_CODE_USE_VERTEX", None)
        else:
            self.use_vertex = querygenerator_config.get("use_vertex", False)
            if self.use_vertex:
                self.env["CLAUDE_CODE_USE_VERTEX"] = "1"
                vertex_project = querygenerator_config.get(
                    "vertex_project_id"
                ) or self.env.get("ANTHROPIC_VERTEX_PROJECT_ID") or os.environ.get("ANTHROPIC_VERTEX_PROJECT_ID")
                if vertex_project:
                    self.env["ANTHROPIC_VERTEX_PROJECT_ID"] = vertex_project

                vertex_region = querygenerator_config.get(
                    "vertex_region"
                ) or self.env.get("CLOUD_ML_REGION") or os.environ.get("CLOUD_ML_REGION")
                if vertex_region:
                    self.env["CLOUD_ML_REGION"] = vertex_region

                # Without an ADC file, Claude uses the metadata server.
                fake_gcloud_dir = os.path.join(
                    self.fake_home, ".config", "gcloud")

                # If GOOGLE_APPLICATION_CREDENTIALS is already set (e.g.,
                # Cloud Run mounts ADC at a specific path), copy that single
                # file into the fake home in local runs. On the eval server,
                # keep the explicit path in place so credentials are not copied
                # onto /tmp_sessions.
                explicit_adc = self.env.get("GOOGLE_APPLICATION_CREDENTIALS")
                if (
                    explicit_adc
                    and os.path.exists(explicit_adc)
                    and not explicit_adc.startswith("/etc/")
                ):
                    if not self._shared_sandbox:
                        fake_adc_path = os.path.join(
                            fake_gcloud_dir,
                            "application_default_credentials.json",
                        )
                        if os.path.abspath(explicit_adc) != os.path.abspath(
                            fake_adc_path
                        ):
                            with open(explicit_adc, "rb") as src_f:
                                write_owner_only_file(
                                    fake_adc_path,
                                    src_f.read(),
                                    base_dir=self.fake_home,
                                )
                        self.env["GOOGLE_APPLICATION_CREDENTIALS"] = (
                            fake_adc_path
                        )
                else:
                    # Local dev: copy the whole gcloud config dir so fresh
                    # `gcloud auth login` credentials (credentials.db,
                    # access_tokens.db, ADC) are available to skill scripts.
                    # Skipped on the eval server: there gcloud uses the
                    # metadata server, so the host config is not needed.
                    real_gcloud_dir = os.path.join(
                        self.real_home, ".config", "gcloud")
                    if not self._shared_sandbox and os.path.exists(real_gcloud_dir):
                        os.makedirs(os.path.dirname(fake_gcloud_dir), exist_ok=True)
                        if os.path.exists(fake_gcloud_dir):
                            shutil.rmtree(fake_gcloud_dir)
                        try:
                            shutil.copytree(
                                real_gcloud_dir, fake_gcloud_dir,
                                ignore=shutil.ignore_patterns('logs', '*.db-wal'),
                            )
                            logging.info(
                                f"Copied gcloud config from {real_gcloud_dir} to {fake_gcloud_dir}")
                        except (OSError, PermissionError) as e:
                            logging.warning(f"Could not copy gcloud directory: {e}")
                    fake_adc_path = os.path.join(
                        fake_gcloud_dir, "application_default_credentials.json")
                    if (
                        not self._shared_sandbox
                        and os.path.exists(fake_adc_path)
                        and "GOOGLE_APPLICATION_CREDENTIALS" not in self.env
                    ):
                        self.env["GOOGLE_APPLICATION_CREDENTIALS"] = fake_adc_path

                if "CLOUDSDK_CONFIG" not in self.env:
                    self.env["CLOUDSDK_CONFIG"] = fake_gcloud_dir

        # Keep gcloud config inside fake_home on the eval server (even when
        # use_vertex is false, such as API-key mode) and when Claude Code runs
        # as a non-root user (it cannot read a root-owned CLOUDSDK_CONFIG such
        # as /root/.config/gcloud).
        if (
            (non_root is not None or self._shared_sandbox)
            and "CLOUDSDK_CONFIG" not in self.env
        ):
            self.env["CLOUDSDK_CONFIG"] = os.path.join(
                self.fake_home, ".config", "gcloud")

        # Copy Claude Code auth credentials from real home to fake home so the
        # CLI can authenticate in local sandboxed runs. Skipped on the eval
        # server so host OAuth tokens are not copied onto /tmp_sessions.
        # Restricted to a tight allowlist of auth-only files: copying everything
        # (e.g. settings.json, CLAUDE.md) silently overrides the eval's model
        # config -- settings.json `env`, `model`, and `enabledPlugins` would
        # leak the local developer's setup into the run.
        _AUTH_FILE_ALLOWLIST = {".credentials.json"}
        real_claude_dir = os.path.join(self.real_home, ".claude")
        if not self._shared_sandbox and os.path.exists(real_claude_dir):
            for fname in _AUTH_FILE_ALLOWLIST:
                src = os.path.join(real_claude_dir, fname)
                dst = os.path.join(self.claude_config_dir, fname)
                if (
                    os.path.isfile(src)
                    and os.path.abspath(src) != os.path.abspath(dst)
                ):
                    with open(src, "rb") as src_f:
                        write_owner_only_file(
                            dst, src_f.read(), base_dir=self.fake_home
                        )

        self.claude_code_version = querygenerator_config.get(
            "claude_code_version", "claude"
        )
        self.model = querygenerator_config.get("model")
        self.allowed_tools = querygenerator_config.get("allowed_tools")

        self.setup_config = querygenerator_config.get("setup") or {}
        self._settings_path = os.path.join(self.claude_config_dir, "settings.json")
        self._plugin_state_path = os.path.join(self.claude_config_dir, "evalbench-plugins.json")
        self._managed_plugins: dict[str, bool | None] = {}
        # Reset the previous run even when this run requests no plugins.
        with self._plugin_setup("setup.settings"):
            self._setup_settings(self.setup_config.get("settings", {}))
        if self.setup_config:
            self._setup()

    def _setup(self):
        """Performs initial setup for Claude Code CLI.

        Skills can be set up in two ways:
        1. install_from_repo: Clone a plugin marketplace from a git repo
           Example: {action: "install_from_repo", url: "https://github.com/repo.git#v1.0.0"}
        2. skills_dir: Use a local directory as a plugin marketplace
           Example: skills_dir: "/path/to/plugin-marketplace"

        Both register the marketplace in settings.json as a `directory` source
        and enable the selected plugin via `enabledPlugins`, so Claude Code loads
        the skills automatically without interactive `/plugin install`.
        """
        mcp_servers_config = self.setup_config.get("mcp_servers", {})
        if mcp_servers_config:
            self._setup_mcp_servers(mcp_servers_config)

        skills_config = self.setup_config.get("skills", [])
        self._setup_skills(skills_config)

        skills_dir_path = self.setup_config.get("skills_dir")
        if skills_dir_path is not None:
            with self._plugin_setup("setup.skills_dir"):
                if (not isinstance(skills_dir_path, str) or not skills_dir_path.strip()
                        or "\x00" in skills_dir_path):
                    raise AgentSetupError("Expected a nonempty marketplace path")
                session_dir = context.confined_session_dir_var.get()
                if session_dir is not None or context.is_server_session_confinement_enabled():
                    if session_dir is None:
                        raise safepath.SessionConfinementContextError(
                            "A session directory is required for setup.skills_dir")
                    try:
                        skills_dir_path = safepath.safe_session_path(
                            session_dir, skills_dir_path, allow_directory=True)
                    except safepath.SessionPathConfinementError:
                        raise AgentSetupError("Invalid session marketplace directory") from None
                self._register_marketplace_plugin(os.path.abspath(skills_dir_path))

    def _setup_mcp_servers(self, mcp_servers_config):
        """Configures MCP servers for Claude Code.

        Two forms are supported:

        1. Inline servers (dict): ``{server_name: config, ...}``. Written to
           ``mcp_servers.json`` and passed via ``--mcp-config``. Supports the
           same config shape as Gemini CLI for HTTP MCP servers:
             httpUrl:           URL (translated to Claude Code's `url` + `type: "http"`)
             authProviderType:  "google_credentials" -> injects `gcloud auth print-access-token` as Bearer
             headers:           passed through as-is
           Stdio servers (command/args) are passed through unchanged.

        2. Install from repo (list): ``[{action: "install_from_repo", url: ...}, ...]``.
           Clones a Claude Code plugin marketplace repo whose plugin bundles MCP
           servers (`.mcp.json` / `mcpServers` in plugin.json) and enables it in
           settings.json. Claude Code starts the bundled MCP servers
           automatically when the plugin is enabled -- mirroring the `skills`
           install_from_repo flow. Each entry may also carry `plugin` (enable a
           specific plugin instead of the marketplace's first) and `config`
           (values for the plugin's `userConfig`, so `${user_config.*}`
           placeholders in the bundled MCP config resolve non-interactively).
        """
        if isinstance(mcp_servers_config, list):
            self._install_mcp_servers_from_repo(mcp_servers_config)
            return

        mcp_config = {"mcpServers": {}}

        for server_name, config in mcp_servers_config.items():
            mcp_config["mcpServers"][server_name] = self._translate_mcp_config(
                server_name, dict(config)
            )

        self.mcp_config_path = os.path.join(
            self.claude_config_dir, "mcp_servers.json")
        write_owner_only_file(
            self.mcp_config_path,
            json.dumps(mcp_config, indent=2),
            base_dir=self.fake_home,
        )

        logging.info(f"MCP server config written to {self.mcp_config_path}")

    def _install_mcp_servers_from_repo(self, mcp_servers: list):
        """Clones plugin marketplace repos that bundle MCP servers and enables them.

        Each entry: ``{action: "install_from_repo", url: "<git-url>[#tag]",
        plugin: "<optional-plugin-name>", config: {<userConfig values>}}``.
        Reuses the same marketplace clone/register machinery as `skills`
        install_from_repo: the repo's `.claude-plugin/marketplace.json` is
        registered as a `directory` source and the target plugin enabled via
        `enabledPlugins`, so Claude Code auto-starts the plugin's bundled MCP
        servers at startup.
        """
        setup_env = os.environ.copy()
        setup_env.update(self.env)

        marketplaces_dir = os.path.join(
            self.claude_config_dir, "plugins", "marketplaces")

        for index, mcp_config in enumerate(mcp_servers):
            if not isinstance(mcp_config, dict):
                logging.warning(f"Unsupported MCP server config: {mcp_config}")
                continue
            action = mcp_config.get("action")
            url = mcp_config.get("url")
            if action != "install_from_repo":
                logging.warning("Unsupported MCP server action: %r", action)
                continue
            with self._plugin_setup(f"setup.mcp_servers[{index}]"):
                plugin_name = self._requested_plugin(mcp_config)
                plugin_config = mcp_config.get("config")
                if plugin_config is not None and not isinstance(plugin_config, dict):
                    raise AgentSetupError("Expected a plugin configuration mapping")
                marketplace_dir = self._clone_plugin_repo(url, marketplaces_dir, setup_env)
                self._register_marketplace_plugin(
                    marketplace_dir,
                    plugin_name=plugin_name,
                    plugin_config=plugin_config,
                    env=setup_env,
                )

    def _translate_mcp_config(self, server_name: str, config: dict) -> dict:
        """Translates a Gemini-style MCP server config into Claude Code format."""
        # Stdio server (command + args): pass through as-is
        if "command" in config:
            return config

        # HTTP/SSE server: translate Gemini-style `httpUrl` -> `url` + `type`
        if "httpUrl" in config and "url" not in config:
            config["url"] = config.pop("httpUrl")
        if "url" in config and "type" not in config:
            config["type"] = "http"

        # Translate `authProviderType: google_credentials` into Bearer header
        auth_provider = config.pop("authProviderType", None)

        # Gemini-style `oauth.scopes` is forwarded to gcloud, but the `oauth`
        # block itself must be removed so Claude Code doesn't treat it as an
        # interactive MCP OAuth 2.0 dynamic registration config.
        scopes = mcp_client.extract_mcp_oauth_scopes(config)
        config.pop("oauth", None)

        if auth_provider == "google_credentials":
            # Claude Code sends the token to this URL on every connection.
            mcp_client.validate_google_credentials_url(config.get("url"))
            headers = config.get("headers", {}) or {}

            # Refresh the token on every MCP connection via `headersHelper`.
            # Claude Code runs this command each time it connects and lets its
            # JSON stdout override the static headers, so the bearer token
            # never expires mid-suite (baked static tokens live ~1h). If the
            # helper can't produce a token (gcloud/ADC unavailable in Claude
            # Code's env), it prints nothing and Claude Code falls back to the
            # static header below.
            config.setdefault(
                "headersHelper", self._google_credentials_headers_helper(scopes=scopes))

            # Baked static token: local-only initial value and fallback for
            # when headersHelper can't run. Skipped in shared-sandbox server
            # mode so host bearer tokens are not written onto /tmp_sessions;
            # headersHelper mints a fresh token on every connection.
            if (
                "Authorization" not in headers
                and not self._is_shared_sandbox()
            ):
                token = self._fetch_gcloud_access_token(scopes=scopes)
                if token:
                    headers["Authorization"] = f"Bearer {token}"
                else:
                    logging.warning(
                        f"MCP server '{server_name}' requires google_credentials "
                        "but failed to fetch an access token via gcloud."
                    )
            config["headers"] = headers

        return config

    @staticmethod
    def _google_credentials_headers_helper(
        scopes: Optional[list[str]] = None,
    ) -> str:
        """Shell command Claude Code executes on each MCP connection to mint a
        fresh Google bearer token.

        Its stdout must be a JSON object of string headers, which Claude Code
        merges over the static ``headers`` -- giving a token that refreshes per
        connection instead of expiring ~1h after setup. Prefers ADC (required
        by Google API MCP endpoints), falls back to the gcloud user token, and
        prints nothing (non-zero exit) when neither is available so Claude Code
        keeps using the baked static header.
        """
        scoped_cmd = ""
        if scopes:
            mcp_client.validate_oauth_scopes(scopes)
            scopes_str = ",".join(scopes)
            scoped_cmd = (
                f'gcloud auth application-default print-access-token --scopes="{scopes_str}" 2>/dev/null || '
            )
        return (
            f'tok="$({scoped_cmd}gcloud auth application-default print-access-token '
            '2>/dev/null || gcloud auth print-access-token 2>/dev/null)"; '
            '[ -n "$tok" ] && printf \'{"Authorization":"Bearer %s"}\' "$tok"'
        )

    def _fetch_gcloud_access_token(
        self, scopes: Optional[list[str]] = None
    ) -> str:
        """Fetches a Google Cloud access token for MCP `google_credentials` auth.

        Prefers Application Default Credentials (``gcloud auth
        application-default print-access-token``) over the gcloud *user* token
        (``gcloud auth print-access-token``). Google API MCP endpoints such as
        Cloud SQL Managed (``sqladmin.googleapis.com/mcp``) reject the plain
        user token on tool calls ("Request had invalid authentication
        credentials") and only accept an ADC token.

        This matters because a rejected token makes the MCP *tool call* return
        ``401`` with a ``WWW-Authenticate: Bearer resource_metadata=...``
        challenge (``initialize``/``tools/list`` are unauthenticated, so the
        server connects fine and only the tool call fails). Claude Code always
        attaches an OAuth authProvider to HTTP MCP servers, so that 401 drives
        it into the OAuth flow -- and since these endpoints don't support OAuth
        dynamic client registration, the run fails with the confusing error
        "Incompatible auth server: does not support dynamic client
        registration". See docs/claude_code_agent_testing.md#troubleshooting.

        The token is fetched with the host environment (real HOME / gcloud
        config), NOT the sandboxed fake HOME -- gcloud must find the
        developer's / host's credentials. An explicit service-account or ADC
        file (for example on Cloud Run) is honored if one was configured, but
        HOME is never overridden (doing so points gcloud at the empty
        fake-home config and both commands fail).
        """
        if scopes:
            mcp_client.validate_oauth_scopes(scopes)
        if self._is_shared_sandbox():
            return ""
        token_env = os.environ.copy()
        adc = self.env.get("GOOGLE_APPLICATION_CREDENTIALS")
        if adc and os.path.exists(adc):
            token_env["GOOGLE_APPLICATION_CREDENTIALS"] = adc
        # ADC first (works for these endpoints); user token as a fallback for
        # any MCP server that happens to accept it.
        commands = []
        if scopes:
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

    def _read_settings(self, path: str, label: str = "Claude settings") -> tuple[str | None, dict]:
        """Return the original text for rollback and the parsed settings."""
        try:
            text = safepath.read_confined_text(self.fake_home, path, max_bytes=MAX_SETUP_FILE_BYTES)
        except FileNotFoundError:
            return None, {}
        except (OSError, ValueError):
            raise AgentSetupError(f"Cannot read {label}") from None
        try:
            settings = json.loads(text)
        except (ValueError, RecursionError):
            raise AgentSetupError(f"Invalid {label}") from None
        if not isinstance(settings, dict):
            raise AgentSetupError(f"Expected a JSON object in {label}")
        if path == self._settings_path and not isinstance(settings.get("enabledPlugins", {}), dict):
            raise AgentSetupError("Expected a JSON object in Claude settings.enabledPlugins")
        return text, settings

    def _setup_settings(self, settings_config: dict):
        """Restore the plugin flags that EvalBench changed in the previous run."""
        if not isinstance(settings_config, dict) or not isinstance(settings_config.get("enabledPlugins", {}), dict):
            raise AgentSetupError("Expected mappings for settings and enabledPlugins")
        _, managed = self._read_settings(self._plugin_state_path, "EvalBench plugin state")
        if not managed and not settings_config:
            return
        previous, settings = self._read_settings(self._settings_path)
        enabled = settings.get("enabledPlugins", {})
        for plugin_id, original in managed.items():
            if original is not None and original is not False:
                raise AgentSetupError("Invalid EvalBench plugin state")
            if enabled.get(plugin_id) is True:
                if original is None:
                    del enabled[plugin_id]
                else:
                    enabled[plugin_id] = False

        settings.update(settings_config)
        if previous is not None or settings_config:
            write_owner_only_file(self._settings_path, json.dumps(settings, indent=2), self.fake_home)
        if managed:
            write_owner_only_file(self._plugin_state_path, "{}", self.fake_home)

    def _setup_skills(self, skills: list):
        """Clones plugin marketplace repos and registers them in settings.json.

        Each skill config: {action: "install_from_repo", url: "<git-url>[#tag]"}.
        Each repo is expected to have `.claude-plugin/marketplace.json`. The
        marketplace is registered as a `directory` source. The optional `plugin`
        field selects a plugin. The default is the first marketplace plugin.
        """
        setup_env = os.environ.copy()
        setup_env.update(self.env)

        marketplaces_dir = os.path.join(
            self.claude_config_dir, "plugins", "marketplaces")

        for index, skill_config in self._skill_entries(skills):
            if not isinstance(skill_config, dict):
                logging.warning(f"Unsupported skill config: {skill_config}")
                continue
            action = skill_config.get("action")
            url = skill_config.get("url")
            if action != "install_from_repo":
                logging.warning("Unsupported skill action: %r", action)
                continue
            with self._plugin_setup(f"setup.skills[{index}]"):
                plugin_name = self._requested_plugin(skill_config)
                marketplace_dir = self._clone_plugin_repo(url, marketplaces_dir, setup_env)
                self._register_marketplace_plugin(
                    marketplace_dir, plugin_name=plugin_name, env=setup_env
                )

    @staticmethod
    def _requested_plugin(entry: dict) -> str | None:
        if "plugin" not in entry:
            return None
        name = entry["plugin"]
        if not isinstance(name, str) or not name.strip():
            raise AgentSetupError("install_from_repo: 'plugin' must be a nonempty string")
        if name.startswith("-"):
            raise AgentSetupError("install_from_repo: 'plugin' cannot start with '-'")
        return name

    def _register_marketplace_plugin(
        self, marketplace_dir: str, plugin_name: str | None = None,
        plugin_config: dict | None = None, env: dict | None = None,
    ):
        """Reads marketplace.json and updates settings.json so Claude Code
        auto-loads a marketplace plugin at startup.

        By default the marketplace's first plugin is enabled; pass
        ``plugin_name`` to enable a specific plugin instead.
        ``plugin_config`` supplies values for the plugin's ``userConfig``,
        written to ``pluginConfigs[<plugin-id>].options`` so ``${user_config.*}``
        placeholders in bundled MCP/hook configs resolve non-interactively.
        """
        marketplace_json_path = os.path.join(
            marketplace_dir, ".claude-plugin", "marketplace.json")
        try:
            manifest = safepath.read_confined_text(
                marketplace_dir, marketplace_json_path, max_bytes=MAX_SETUP_FILE_BYTES)
            marketplace_data = json.loads(manifest)
        except (OSError, ValueError, RecursionError):
            raise AgentSetupError("Cannot read a valid .claude-plugin/marketplace.json") from None

        if not isinstance(marketplace_data, dict):
            raise AgentSetupError("Expected a JSON object in marketplace.json")
        marketplace_name = marketplace_data.get("name")
        plugins = marketplace_data.get("plugins")
        if not isinstance(marketplace_name, str) or not marketplace_name.strip():
            raise AgentSetupError("Missing marketplace name in marketplace.json")
        if not isinstance(plugins, list) or not plugins:
            raise AgentSetupError("Expected a nonempty plugins list in marketplace.json")

        plugin_names = [p.get("name") if isinstance(p, dict) else p for p in plugins]
        if plugin_name is None:
            plugin_name = plugin_names[0]
        if not isinstance(plugin_name, str) or not plugin_name.strip():
            raise AgentSetupError("Missing plugin name in marketplace.json")
        if plugin_name.startswith("-"):
            raise AgentSetupError("Invalid plugin name in marketplace.json")
        if plugin_name not in plugin_names:
            raise AgentSetupError("Requested plugin not found in marketplace.json")

        settings_path = self._settings_path
        previous, settings = self._read_settings(settings_path)

        plugin_id = f"{plugin_name}@{marketplace_name}"

        settings.setdefault("extraKnownMarketplaces", {})[marketplace_name] = {
            "source": {
                "source": "directory",
                "path": os.path.abspath(marketplace_dir),
            }
        }
        enabled = settings.setdefault("enabledPlugins", {})
        original = enabled.get(plugin_id)
        enabled[plugin_id] = True

        if plugin_config:
            settings.setdefault("pluginConfigs", {}).setdefault(
                plugin_id, {}).setdefault("options", {}).update(plugin_config)

        # Claude reads these settings during installation. Do not leave a
        # failed plugin enabled in a sandbox that another evaluation reuses.
        write_owner_only_file(settings_path, json.dumps(settings, indent=2), self.fake_home)
        try:
            self._install_plugin(plugin_id, env)
            # Record each success in case a later install fails. Never claim
            # an already enabled plugin or store plugin configuration values.
            if original is None or original is False:
                managed = {**self._managed_plugins, plugin_id: original}
                write_owner_only_file(self._plugin_state_path, json.dumps(managed), self.fake_home)
                self._managed_plugins = managed
        except BaseException:
            try:
                if previous is None:
                    os.unlink(safepath.safe_session_path(self.fake_home, settings_path))
                else:
                    write_owner_only_file(settings_path, previous, self.fake_home)
            except FileNotFoundError:
                if previous is not None:
                    logging.warning("Could not restore missing Claude settings")
            except (OSError, ValueError):
                logging.warning("Could not restore Claude settings after plugin installation failed")
            raise

    def _install_plugin(self, plugin_id: str, env: dict | None = None):
        """Forces synchronous installation of a registered plugin."""
        if not env:
            env = os.environ.copy()
            env.update(self.env)

        cli = self.claude_code_version
        if cli.startswith("@") or "/" in cli:
            cli_base_cmd = ["npm", "exec", "--yes", cli, "--"]
        else:
            cli_base_cmd = [cli]

        # Run a dummy command to force initialization of projects/sessions
        # and plugin manager state. Ignore the failure (it will fail with
        # auth error if credentials are not ready, which is expected).
        init_command = cli_base_cmd + ["-p", "initialize_session"]
        try:
            self._run_setup_command(
                init_command, "Claude initialization", env, cwd=self.fake_home, log_failure=False
            )
        except AgentSetupError:
            logging.debug("Claude initialization failed. Trying the plugin install.")

        # Now run the actual install command
        install_command = cli_base_cmd + ["plugins", "install", plugin_id]
        self._run_setup_command(install_command, "Plugin installation", env, cwd=self.fake_home)
        logging.info("Successfully installed plugin '%s'", plugin_id)

    @staticmethod
    def _non_root_account():
        """Returns the passwd entry of the account that runs Claude Code.

        Returns None when EvalBench is not root. Claude Code then runs as the
        same account as EvalBench.

        Claude Code runs with --dangerously-skip-permissions, so it must not
        have root. The container image runs EvalBench as root.

        Raises:
            RuntimeError: If EvalBench is root and CLAUDE_USER is not a
                non-root account on this machine.
        """
        if not hasattr(os, "geteuid") or os.geteuid() != 0 or pwd is None:
            return None
        try:
            account = pwd.getpwnam(CLAUDE_USER)
        except KeyError:
            account = None
        if account is None or account.pw_uid == 0:
            raise RuntimeError(
                "EvalBench runs as root, and Claude Code must not. Create "
                f"the non-root user '{CLAUDE_USER}' (`useradd -m "
                f"{CLAUDE_USER}`), or run EvalBench as a non-root user."
            )
        return account

    def _non_root_kwargs(self, work_dir: str) -> dict:
        """Returns the subprocess arguments that make Claude Code non-root.

        Returns {} when EvalBench is not root. As root, EvalBench writes the
        config, the credentials, and the plugins into the sandbox home, so
        this also gives that directory to the non-root account. A work
        directory outside the sandbox home keeps its owner: a dataset sets
        `work_dir`, and it can be any path.
        """
        account = self._non_root_account()
        if account is None:
            return {}
        _chown_tree(self.fake_home, account.pw_uid, account.pw_gid)
        home = os.path.realpath(self.fake_home)
        non_root = {
            "user": account.pw_uid,
            "group": account.pw_gid,
            "extra_groups": os.getgrouplist(account.pw_name, account.pw_gid),
        }
        if os.path.commonpath([os.path.realpath(work_dir), home]) != home:
            _check_work_dir(work_dir, non_root)
        return non_root

    def generate_internal(self, cli_cmd, timeout_seconds=None):
        if not isinstance(cli_cmd, CLICommand):
            cli_cmd = CLICommand(self.claude_code_version, str(cli_cmd))
        return self._run_claude_code(cli_cmd, timeout_seconds=timeout_seconds)

    def _run_setup_command(self, cmd: list[str], operation: str, env: dict, **kwargs) -> None:
        """Run the clone, initialization and plugin install as Claude's user."""
        non_root = self._non_root_kwargs(kwargs.get("cwd") or self.fake_home)
        super()._run_setup_command(cmd, operation, env, **kwargs, **non_root)

    def _execute_cli_streaming(
        self, command: list[str], env: dict[str, str] | None = None,
        cwd: str | None = None, timeout_seconds: float | int | None = None,
    ) -> tuple[subprocess.CompletedProcess, dict[str, int]]:
        """Runs the CLI with line-streamed stdout, returning the usual
        CompletedProcess plus a `{tool_use_id: duration_ms}` map.

        Claude's stream-json carries no timestamps, so stamping arrival times
        here is the only path to per-tool latency.
        """
        cwd = cwd or self.fake_home
        non_root = self._non_root_kwargs(cwd)
        try:
            proc = subprocess.Popen(
                command, env=env, cwd=cwd, text=True,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                bufsize=1,  # line-buffered so events arrive as Claude flushes them
                **non_root,
            )
        except FileNotFoundError:
            return subprocess.CompletedProcess(
                command, 127, "", f"Error: Command not found: {command[0]}"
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
                    # Timing is a side channel; a bad line must not cost us
                    # the rest of stdout.
                    try:
                        self._stamp_tool_event(
                            line, arrival_ms, started_at_ms, tool_durations,
                        )
                    except Exception as e:
                        logging.debug(f"tool timing skipped for a line: {e}")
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

    @staticmethod
    def _stamp_tool_event(
        line: str, arrival_ms: float,
        started_at_ms: dict[str, float], tool_durations: dict[str, int],
    ) -> None:
        """Stamps a `tool_use` block's arrival and closes it on the matching
        `tool_result`, which arrives either as its own event or nested in a
        `user` message.
        """
        line = line.strip()
        if not line:
            return
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return

        event_type = event.get("type")
        message = event.get("message")
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            content = []

        if event_type == "assistant":
            for block in content:
                if not isinstance(block, dict):
                    continue
                if block.get("type") == "tool_use" and block.get("id"):
                    started_at_ms.setdefault(block["id"], arrival_ms)
            return

        if event_type == "tool_result":
            result_ids = [event.get("tool_use_id") or event.get("id", "")]
        elif event_type == "user":
            result_ids = [
                block.get("tool_use_id") or block.get("id", "")
                for block in content
                if isinstance(block, dict)
                and block.get("type") == "tool_result"
            ]
        else:
            return

        for tool_id in result_ids:
            t0 = started_at_ms.pop(tool_id, None) if tool_id else None
            if t0 is not None:
                tool_durations[tool_id] = max(0, int(arrival_ms - t0))

    @staticmethod
    def _session_id_headers() -> str:
        """Builds a dynamic per-run ``ANTHROPIC_CUSTOM_HEADERS`` value carrying a unique session id.

        A short uuid suffix is appended to the epoch seconds so concurrent runs
        landing in the same second still get distinct session ids.
        """
        session_id = f"sess-{int(time.time())}-{uuid.uuid4().hex[:8]}"
        return f"X-Vertex-Ai-Session-Id: {session_id}"

    def _run_claude_code(self, cli_cmd: CLICommand, timeout_seconds=None):
        env = os.environ.copy()
        env.update(self.env)
        env.update(cli_cmd.env)

        # Attach a fresh session-id header per run. If one is already set (from
        # the inherited process env or model config), warn and override so every
        # run gets a distinct, non-stale session id.
        session_headers = self._session_id_headers()
        existing = env.get("ANTHROPIC_CUSTOM_HEADERS")
        if existing:
            logging.warning(
                "Overriding existing ANTHROPIC_CUSTOM_HEADERS "
                f"({existing!r}) with per-run session header {session_headers!r}."
            )
        env["ANTHROPIC_CUSTOM_HEADERS"] = session_headers

        # If the version looks like an npm package spec (contains "/" or starts
        # with "@"), use `npm exec` to pin that version (like Gemini CLI does).
        # Otherwise, invoke the binary directly (e.g. "claude").
        cli = cli_cmd.cli
        if cli.startswith("@") or "/" in cli:
            command = ["npm", "exec", "--yes", cli, "--"]
        else:
            command = [cli]

        # -p for non-interactive single-prompt mode. The prompt is the last
        # argument (see below).
        command.append("-p")

        # Auto-accept all tool uses (like --yolo in Gemini CLI)
        command.append("--dangerously-skip-permissions")

        # Output format (stream-json requires --verbose with --print)
        command.extend(["--output-format", "stream-json", "--verbose"])

        # Model override
        model = self.model
        if model:
            command.extend(["--model", model])

        # MCP server config
        if hasattr(self, "mcp_config_path") and os.path.exists(self.mcp_config_path):
            command.extend(["--mcp-config", self.mcp_config_path])

        # Resume session: `--resume <session_id>` takes the UUID as its value.
        # `--fork-session` creates a new session ID from the resumed history,
        # which is required when scenarios run concurrently (they share the
        # same sandboxed ~/.claude session store and otherwise conflict).
        if cli_cmd.resume and cli_cmd.session_id:
            command.extend(["--resume", cli_cmd.session_id, "--fork-session"])

        # Allowed tools
        allowed_tools = cli_cmd.allowedTools or self.allowed_tools
        if allowed_tools:
            for tool in allowed_tools:
                command.extend(["--allowedTools", tool])

        # `--` ends the options. Without it, the CLI reads a prompt that
        # starts with `-` as an option.
        command.extend(["--", cli_cmd.prompt])
        logging.info(f"Running Claude Code CLI: {' '.join(command)}")

        result, tool_durations = self._execute_cli_streaming(
            command, env=env, cwd=cli_cmd.cwd, timeout_seconds=timeout_seconds)
        if result.stdout:
            result.stdout = self._parse_stream_json(
                result.stdout, tool_durations=tool_durations)

        return result

    @staticmethod
    def _stringify_tool_result(content) -> str:
        """Normalizes a tool_result `content` (string or list of content
        blocks) into a plain-text response string."""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            parts = []
            for block in content:
                if isinstance(block, dict):
                    parts.append(block.get("text", "") or "")
                else:
                    parts.append(str(block))
            return "".join(parts)
        return "" if content is None else str(content)

    def _record_tool_result(self, tool_calls_dict, tool_id, is_error, content):
        """Records a tool result's status/response against its originating
        tool_use id (no-op if the id isn't a known tool call)."""
        if not tool_id or tool_id not in tool_calls_dict:
            return
        tool_calls_dict[tool_id]["status"] = "error" if is_error else "success"
        tool_calls_dict[tool_id]["response"] = self._stringify_tool_result(
            content)

    def _parse_stream_json(
        self, stream_output: str,
        tool_durations: dict[str, int] | None = None,
    ) -> str:
        """Parses Claude Code stream-json output into a normalized format
        compatible with the eval pipeline.

        ``tool_durations`` maps tool_use ids to milliseconds.
        """
        tool_durations = tool_durations or {}

        from collections import OrderedDict

        final_obj = {"session_id": "", "response": "", "stats": {}, "tool_calls": []}
        tool_calls_dict = OrderedDict()
        # Fall back to the configured model if the stream's `system` init
        # event doesn't include one (e.g., truncated output).
        model_name = self.model or "unknown"

        for line in stream_output.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
                event_type = event.get("type")

                if event_type == "system":
                    final_obj["session_id"] = event.get("session_id", "")
                    if "model" in event:
                        model_name = event["model"]

                elif event_type == "assistant":
                    # Assistant message with content blocks
                    message = event.get("message", {})
                    content_blocks = message.get("content", [])
                    if not event.get("parent_tool_use_id"):
                        # Only the last main-agent message counts. A
                        # subagent error is skipped, because the main agent
                        # receives it as a tool result and continues.
                        final_obj.pop("api_error", None)
                        if event.get("error"):
                            # Set when the API call fails, e.g. "rate_limit".
                            final_obj["api_error"] = {
                                "type": event["error"],
                                "message": "".join(
                                    b.get("text", "") for b in content_blocks
                                    if isinstance(b, dict)),
                            }
                    for block in content_blocks:
                        if not isinstance(block, dict):
                            continue
                        block_type = block.get("type")
                        if block_type == "text":
                            final_obj["response"] += block.get("text", "")
                        elif block_type == "tool_use":
                            tool_id = block.get("id", "")
                            # Claude Code emits MCP tools as
                            # ``mcp__<server>__<tool>``. Normalize to the
                            # canonical ``<server>__<tool>`` form so the
                            # trajectory matcher can compare across
                            # harnesses without per-generator logic.
                            raw_name = block.get("name", "unknown")
                            tname = canonicalize_claude_tool_name(raw_name)
                            if tool_id:
                                tool_calls_dict[tool_id] = {
                                    "tool_id": tool_id,
                                    "tool_name": tname,
                                    "parameters": block.get("input", {}),
                                    "status": None,
                                    "response": None,
                                }

                elif event_type == "tool_result":
                    # Some streams emit a top-level tool_result event.
                    self._record_tool_result(
                        tool_calls_dict,
                        event.get("tool_use_id") or event.get("id", ""),
                        event.get("is_error", False),
                        event.get("content", ""),
                    )

                elif event_type == "user":
                    # Claude Code delivers tool results inside user-role
                    # messages as `tool_result` content blocks, not as
                    # top-level `tool_result` events. Without this, every MCP
                    # tool call stays status=None (scored as a failure) even
                    # when it succeeded.
                    message = event.get("message", {})
                    for block in message.get("content", []):
                        if not isinstance(block, dict):
                            continue
                        if block.get("type") != "tool_result":
                            continue
                        self._record_tool_result(
                            tool_calls_dict,
                            block.get("tool_use_id") or block.get("id", ""),
                            block.get("is_error", False),
                            block.get("content", ""),
                        )

                elif event_type == "result":
                    if "session_id" in event:
                        final_obj["session_id"] = event["session_id"]

                    # Use result.usage for authoritative token counts
                    usage = event.get("usage", {})
                    total_input_tokens = usage.get("input_tokens", 0)
                    total_output_tokens = usage.get("output_tokens", 0)
                    total_cache_read = usage.get("cache_read_input_tokens", 0)
                    total_cache_creation = usage.get(
                        "cache_creation_input_tokens", 0)
                    total_tokens = total_input_tokens + total_output_tokens

                    duration_ms = event.get("duration_ms", 0)
                    cost_usd = event.get("total_cost_usd", 0)

                    # Use modelUsage if available for per-model breakdown
                    model_usage = event.get("modelUsage", {})

                    models = {}
                    if model_usage:
                        for m_name, m_stats in model_usage.items():
                            m_input = m_stats.get("inputTokens", 0)
                            m_output = m_stats.get("outputTokens", 0)
                            m_cached = m_stats.get("cacheReadInputTokens", 0)
                            m_cache_creation = m_stats.get(
                                "cacheCreationInputTokens", 0)
                            models[m_name] = {
                                "api": {
                                    "totalRequests": 1,
                                    "totalErrors": 0,
                                    "totalLatencyMs": duration_ms,
                                },
                                "tokens": {
                                    "input": m_input,
                                    "prompt": m_input,
                                    "candidates": m_output,
                                    "total": m_input + m_output,
                                    "cached": m_cached,
                                    "cache_creation": m_cache_creation,
                                    "thoughts": 0,
                                    "tool": 0,
                                },
                                "cost_usd": m_stats.get("costUSD", 0),
                                "roles": {
                                    "main": {
                                        "totalRequests": 1,
                                        "totalErrors": 0,
                                        "totalLatencyMs": duration_ms,
                                        "tokens": {
                                            "input": m_input,
                                            "prompt": m_input,
                                            "candidates": m_output,
                                            "total": m_input + m_output,
                                            "cached": m_cached,
                                            "thoughts": 0,
                                            "tool": 0,
                                        },
                                    }
                                },
                            }
                    else:
                        models[model_name] = {
                            "api": {
                                "totalRequests": 1,
                                "totalErrors": 0,
                                "totalLatencyMs": duration_ms,
                            },
                            "tokens": {
                                "input": total_input_tokens,
                                "prompt": total_input_tokens,
                                "candidates": total_output_tokens,
                                "total": total_tokens,
                                "cached": total_cache_read,
                                "cache_creation": total_cache_creation,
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
                                        "input": total_input_tokens,
                                        "prompt": total_input_tokens,
                                        "candidates": total_output_tokens,
                                        "total": total_tokens,
                                        "cached": total_cache_read,
                                        "thoughts": 0,
                                        "tool": 0,
                                    },
                                }
                            },
                        }
                    final_obj["stats"]["models"] = models

                    # Build tool stats
                    tools_stats = {
                        "totalCalls": len(tool_calls_dict),
                        "totalSuccess": sum(
                            1
                            for tc in tool_calls_dict.values()
                            if tc.get("status") == "success"
                        ),
                        "totalFail": sum(
                            1
                            for tc in tool_calls_dict.values()
                            if tc.get("status") != "success"
                        ),
                        "totalDurationMs": 0,
                        "decisions": {
                            "accept": len(tool_calls_dict),
                            "reject": 0,
                            "modify": 0,
                            "auto_accept": len(tool_calls_dict),
                        },
                        "byName": {},
                    }

                    for tc in tool_calls_dict.values():
                        tname = tc.get("tool_name", "unknown")
                        if tname not in tools_stats["byName"]:
                            tools_stats["byName"][tname] = {
                                "count": 0,
                                "success": 0,
                                "fail": 0,
                                "durationMs": 0,
                                "parameters": [],
                                "decisions": {
                                    "accept": 0,
                                    "reject": 0,
                                    "modify": 0,
                                    "auto_accept": 0,
                                },
                            }

                        tstat = tools_stats["byName"][tname]
                        tstat["count"] += 1
                        tstat["parameters"].append(tc.get("parameters", {}))
                        tstat["decisions"]["accept"] += 1
                        tstat["decisions"]["auto_accept"] += 1

                        duration = tool_durations.get(tc.get("tool_id"), 0)
                        tstat["durationMs"] += duration
                        tools_stats["totalDurationMs"] += duration

                        if tc.get("status") == "success":
                            tstat["success"] += 1
                        elif tc.get("status") == "error":
                            tstat["fail"] += 1

                    final_obj["stats"]["tools"] = tools_stats

                    # Store the final text response from result if not yet captured
                    if not final_obj["response"] and event.get("result"):
                        final_obj["response"] = event["result"]

            except Exception as e:
                logging.debug(f"Failed to parse stream JSON line: {e}")

        final_obj["tool_calls"] = list(tool_calls_dict.values())
        return json.dumps(final_obj, indent=2)

    @property
    def version(self) -> str:
        return self.claude_code_version

    def model_api_error(self, result: subprocess.CompletedProcess) -> Optional[str]:
        """Returns the API error for a quota error, a 5xx error, or a timeout."""
        try:
            api_error = json.loads(result.stdout or "{}").get("api_error") or {}
        except (json.JSONDecodeError, AttributeError):
            return None
        message = api_error.get("message") or ""
        if api_error.get("type") in ("rate_limit", "server_error"):
            return message or api_error["type"]
        # Claude Code reports an API timeout as "unknown" with this text.
        if api_error.get("type") == "unknown" and "Request timed out" in message:
            return message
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
        ``<server>__<tool>`` form alongside native tools (``Read``,
        ``Bash``, ``Edit``, ``ToolSearch``, ...). The trajectory scorer
        is responsible for filtering native/harness-internal tools when
        ``filter_native_tools`` is enabled.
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
        """Returns the set of skill directory names installed via plugin marketplaces."""
        installed = set()
        marketplaces_root = os.path.join(
            self.claude_config_dir, "plugins", "marketplaces")
        if os.path.isdir(marketplaces_root):
            for marketplace in os.listdir(marketplaces_root):
                self._collect_skills(
                    os.path.join(marketplaces_root, marketplace, "skills"),
                    installed,
                )
        skills_dir_path = (self.setup_config or {}).get("skills_dir")
        if skills_dir_path:
            self._collect_skills(
                os.path.join(skills_dir_path, "skills"), installed)
        return installed

    @staticmethod
    def _collect_skills(skills_root: str, into: set):
        if not os.path.isdir(skills_root):
            return
        for entry in os.listdir(skills_root):
            if os.path.exists(os.path.join(skills_root, entry, "SKILL.md")):
                into.add(entry)

    def _extract_script_names(self, by_name: dict) -> list[str]:
        """Extracts script names (e.g. list_instances.js) from Bash tool invocations."""
        scripts = []
        for tool_name, tstat in by_name.items():
            if tool_name.lower() != "bash":
                continue
            for params in tstat.get("parameters", []) or []:
                command = params.get("command", "") if isinstance(params, dict) else ""
                match = re.search(r'/scripts/([a-z_-]+\.js)', command)
                if match and match.group(1) not in scripts:
                    scripts.append(match.group(1))
        return scripts

    def extract_skills(self, stdout: str) -> list[str]:
        """Extracts the names of skills activated during the run.

        Returns only true skill names (those with a SKILL.md), not the
        bash scripts a skill may invoke internally. Use `extract_skill_scripts`
        for trajectory-style script-name extraction.
        """
        output_json = self.parse_response(stdout)
        try:
            by_name = output_json["stats"]["tools"]["byName"]
        except (KeyError, TypeError):
            return []

        installed_skills = self._get_installed_skills()
        items = []

        # Pattern 1: a skill's tool surfaces directly under its own name
        for tool_name in by_name:
            if tool_name in installed_skills and tool_name not in items:
                items.append(tool_name)

        # Pattern 2: the built-in `Skill` tool with the skill name as a parameter
        skill_tool = by_name.get("Skill", {})
        for params in skill_tool.get("parameters", []):
            name = params.get("skill") or params.get("name") or params.get("skill_name")
            if not name:
                continue
            # Reported as `<plugin>:<skill>`, but scorers match on the skill
            # directory name, which pattern 1 above also yields.
            name = name.rsplit(":", 1)[-1]
            if name not in items:
                items.append(name)

        return items

    def extract_skill_scripts(self, stdout: str) -> list[str]:
        """Extracts skill-script names (e.g. list_instances.js) from Bash invocations."""
        output_json = self.parse_response(stdout)
        try:
            by_name = output_json["stats"]["tools"]["byName"]
        except (KeyError, TypeError):
            return []
        return self._extract_script_names(by_name)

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
        merged_env = self.env.copy()
        if env:
            merged_env.update(env)
        return CLICommand(
            cli=cli, prompt=prompt, env=merged_env,
            resume=resume, session_id=session_id, cwd=cwd,
        )
