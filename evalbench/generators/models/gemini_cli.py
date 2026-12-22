from . import mcp_client
from .agent_cli import AgentCliGenerator
from .tool_naming import canonicalize_gemini_tool_name
import subprocess
import os
import json
import logging
import re
import shutil
import stat
from typing import Optional, Union, Dict, List
from util.safepath import SessionPathConfinementError, contained_path

# Quota and server errors in a Gemini "[API Error: ...]" message. A bare
# "quota" does not match, because a missing quota project is a config error.
# A status code must follow its label, and a status name must be upper case,
# because bare numbers and words also appear in other errors.
_GEMINI_QUOTA_OR_SERVER_RE = re.compile(
    r'(?:"code":\s*|\b[Ss]tatus:?\s+)(?:429|500|502|503|504)\b'
    r"|\b(?:RESOURCE_EXHAUSTED|QUOTA_EXHAUSTED|MODEL_CAPACITY_EXHAUSTED"
    r"|MODEL_CAPACITY_EXCEEDED|UNAVAILABLE|INTERNAL|DEADLINE_EXCEEDED)\b"
    r"|(?i:quota exceeded|exceeded[^\n]{0,40}quota"
    r"|exhausted your (?:daily quota|capacity)|capacity exceeded"
    r"|retry attempts exhausted|resource (?:has been )?exhausted"
    r"|rate limit|too many requests|overloaded)")

# Gemini CLI quota error classes, from the result event's `error.type`.
_GEMINI_QUOTA_ERROR_TYPES = ("TerminalQuotaError", "RetryableQuotaError")


def _owner_only_opener(path, flags):
    """Opener for open(). Creates the file with mode 0o600 and does not
    follow a symlink."""
    # O_NOFOLLOW is POSIX only.
    return os.open(path, flags | getattr(os, "O_NOFOLLOW", 0), 0o600)


class CLICommand:
    def __init__(self, cli, prompt, env=None, resume=False, yolo=True, cwd=None,
                 session_id=None):
        self.cli = cli
        self.prompt = prompt
        self.env = env if env else {}
        self.resume = resume
        self.yolo = yolo
        self.cwd = cwd
        self.session_id = session_id


class GeminiCliGenerator(AgentCliGenerator):
    """Generator queries using Gemini CLI."""

    def __init__(self, querygenerator_config):
        super().__init__(querygenerator_config)
        self.name = "gemini_cli"

        self.real_home = os.environ.get("HOME", os.path.expanduser("~"))

        # If running via eval_server.py (gRPC), use session-specific path in shared volume
        if self._is_shared_sandbox():
            session_id = self._server_session_id()
            self.fake_home = os.path.join("/tmp_sessions", session_id, "fake_home")
        else:
            self.fake_home = os.path.abspath(os.path.join(".venv", "fake_home"))

        self.gemini_home = os.path.join(self.fake_home, ".gemini")
        self.extensions_dir = os.path.join(self.gemini_home, "extensions")
        self.skills_dir = os.path.join(self.gemini_home, "skills")

        os.makedirs(self.fake_home, exist_ok=True)
        os.makedirs(self.extensions_dir, exist_ok=True)
        os.makedirs(self.skills_dir, exist_ok=True)

        # Allow-list the fake home directory to enable access to files under it.
        # This is needed to ensure Gemini CLI can read files within a skill
        # after resuming the session.
        gemini_settings_path = os.path.join(self.gemini_home, "settings.json")
        os.makedirs(os.path.dirname(gemini_settings_path), exist_ok=True)

        current_settings = {}
        if os.path.exists(gemini_settings_path):
            try:
                with open(gemini_settings_path, "r") as f:
                    current_settings = json.load(f)
            except json.JSONDecodeError:
                logging.warning(
                    "Invalid JSON in Gemini settings at %s; using default settings.",
                    gemini_settings_path,
                )

        context_config = current_settings.setdefault("context", {})
        include_dirs = context_config.setdefault("includeDirectories", [])

        if self.fake_home not in include_dirs:
            include_dirs.append(self.fake_home)

        with open(gemini_settings_path, "w") as f:
            json.dump(current_settings, f, indent=2)

        self.env = querygenerator_config.get("env") or {}
        self.env["HOME"] = self.fake_home

        self._setup_gcloud_credentials(self.env, self.real_home, self.fake_home)

        self.gemini_cli_version = querygenerator_config.get(
            "gemini_cli_version", "gemini-cli"
        )
        self._supports_skip_settings_cache = None
        self.setup_config = querygenerator_config.get("setup", {})
        if self.setup_config:
            self._setup()

    # --skip-settings was added to `gemini extensions install` in v0.36.0
    # (PR #17212, released 2026-04-01). Older versions reject the flag.
    _SKIP_SETTINGS_MIN_VERSION = (0, 36, 0)

    @staticmethod
    def _parse_semver(version_str: str) -> tuple[int, int, int] | None:
        match = re.search(r"(\d+)\.(\d+)\.(\d+)", version_str or "")
        if not match:
            return None
        return (int(match.group(1)), int(match.group(2)), int(match.group(3)))

    def _supports_skip_settings(self, install_env: dict) -> bool:
        if self._supports_skip_settings_cache is not None:
            return self._supports_skip_settings_cache

        # Try parsing version directly from gemini_cli_version spec first
        # (e.g. "@google/gemini-cli@0.36.0" or "gemini-cli@0.37.1").
        parsed = self._parse_semver(self.gemini_cli_version)

        if parsed is None:
            try:
                result = subprocess.run(
                    [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "--version",
                    ],
                    capture_output=True,
                    text=True,
                    check=False,
                    env=install_env,
                    timeout=60,
                )
                parsed = self._parse_semver(result.stdout)
            except Exception as e:
                logging.warning(f"Could not detect gemini-cli version: {e}")
                parsed = None

        supported = parsed is not None and parsed >= self._SKIP_SETTINGS_MIN_VERSION
        self._supports_skip_settings_cache = supported
        logging.info(
            f"gemini-cli version {parsed}: --skip-settings "
            f"{'supported' if supported else 'not supported'}"
        )
        return supported

    def _setup(self):
        """Performs initial setup for Gemini CLI."""
        gemini_settings_path = os.path.join(self.gemini_home, "settings.json")

        if not os.path.exists(os.path.dirname(gemini_settings_path)):
            os.makedirs(os.path.dirname(gemini_settings_path), exist_ok=True)

        # Setup NPM Authentication first, so we can pull gemini-cli/extensions
        self._setup_npm_auth()

        # Setup MCP Servers
        mcp_servers_config = self.setup_config.get("mcp_servers", {})
        self._setup_mcp_servers(mcp_servers_config, gemini_settings_path)
        if "fake_mcp_servers" in self.setup_config:
            self._setup_mcp_servers(
                self.setup_config["fake_mcp_servers"],
                gemini_settings_path,
                verify_tools=False,
            )

        # Install Extensions
        extensions_config = self.setup_config.get("extensions", {})
        self._install_extensions(extensions_config)

        # Setup Skills
        skills_config = self.setup_config.get("skills", [])
        self._setup_skills(skills_config)

    def _setup_npm_auth(self):
        """Sets up NPM authentication for private registries in the FAKE HOME."""
        logging.info("Fetching new access token via gcloud auth command")

        try:
            result = subprocess.run(
                ["gcloud", "auth", "print-access-token"],
                check=True,
                capture_output=True,
                text=True,
            )
            access_token = result.stdout.strip()
        except subprocess.CalledProcessError as e:
            logging.error(f"Failed to retrieve access token: {e.stderr}")
            return

        if not access_token:
            logging.error(
                "Error: Failed to retrieve access token. Please run 'gcloud auth login' first."
            )
            return

        npmrc_file = os.path.join(self.fake_home, ".npmrc")
        logging.info(f"Updating {npmrc_file} with new token...")

        # The agent can write the fake home, so do not follow a symlink.
        if os.path.islink(npmrc_file):
            os.unlink(npmrc_file)

        registries = [
            "//us-west1-npm.pkg.dev/gemini-code-dev/gemini-code/",
            "//us-npm.pkg.dev/artifact-foundry-prod/npm-3p-trusted/",
            "//us-npm.pkg.dev/artifact-foundry-prod/ah-3p-staging-npm/",
        ]

        lines = []
        real_npmrc = os.path.join(self.real_home, ".npmrc")
        if os.path.exists(real_npmrc):
            with open(real_npmrc, "r") as f:
                lines = f.readlines()

        if os.path.exists(npmrc_file):
            with open(npmrc_file, "r") as f:
                lines = f.readlines()

        for registry in registries:
            token_line = f"{registry}:_authToken={access_token}\n"
            auth_line = f"{registry}:always-auth=true\n"

            token_found = False
            for i, line in enumerate(lines):
                if line.startswith(f"{registry}:_authToken="):
                    lines[i] = token_line
                    token_found = True
                    break
            if not token_found:
                lines.append(token_line)

            auth_found = False
            for i, line in enumerate(lines):
                if line.startswith(f"{registry}:always-auth=true"):
                    auth_found = True
                    break
            if not auth_found:
                lines.append(auth_line)

        # The file holds an access token. Create it again, because the mode
        # applies only to a new file.
        if os.path.lexists(npmrc_file):
            os.unlink(npmrc_file)
        with open(npmrc_file, "w", opener=_owner_only_opener) as f:
            f.writelines(lines)

        logging.info(f"NPM authentication updated successfully at {npmrc_file}")

    @staticmethod
    def _validate_skill_name(skill_name: str) -> str:
        """Validates a string skill entry as a single directory name."""
        if not isinstance(skill_name, str):
            raise SessionPathConfinementError(
                f"Invalid skill name: {skill_name!r}"
            )
        try:
            encoded_len = len(os.fsencode(skill_name))
        except UnicodeEncodeError as e:
            raise SessionPathConfinementError("Invalid skill name") from e
        if encoded_len > 255:
            raise SessionPathConfinementError(
                "Invalid skill name: exceeds maximum length of 255 bytes"
            )
        if (
            not skill_name.strip()
            or "\x00" in skill_name
            or "/" in skill_name
            or "\\" in skill_name
            or skill_name in (".", "..")
            or os.path.isabs(skill_name)
            or os.path.basename(skill_name) != skill_name
        ):
            raise SessionPathConfinementError(
                f"Invalid skill name: {skill_name!r}"
            )
        return skill_name

    def _resolve_string_skill_paths(
        self, real_skills_dir: str, skill_name: str
    ) -> tuple[str, str]:
        """Resolves source and sandbox skill paths inside their base directories."""
        self._validate_skill_name(skill_name)

        for label, path in (
            ("fake home", self.fake_home),
            ("gemini directory", self.gemini_home),
            ("skills directory", self.skills_dir),
        ):
            if os.path.islink(os.path.normpath(path)):
                raise SessionPathConfinementError(
                    f"Refusing to use symlinked {label}"
                )
        try:
            contained_path(
                self.fake_home,
                os.path.relpath(self.skills_dir, self.fake_home),
            )
        except ValueError as e:
            raise SessionPathConfinementError(
                "Sandbox skills directory escapes fake home"
            ) from e

        raw_real_skill_path = os.path.join(
            os.path.realpath(real_skills_dir), skill_name
        )
        if os.path.islink(raw_real_skill_path):
            raise SessionPathConfinementError(
                f"Refusing to copy symlinked skill path: {skill_name!r}"
            )
        try:
            real_skill_path = contained_path(real_skills_dir, skill_name)
        except ValueError as e:
            raise SessionPathConfinementError(
                f"Skill path escapes skills directory: {skill_name!r}"
            ) from e

        raw_fake_skill_path = os.path.join(
            os.path.realpath(self.skills_dir), skill_name
        )
        if os.path.islink(raw_fake_skill_path):
            raise SessionPathConfinementError(
                f"Refusing to replace symlinked skill path: {skill_name!r}"
            )
        try:
            fake_skill_path = contained_path(self.skills_dir, skill_name)
        except ValueError as e:
            raise SessionPathConfinementError(
                f"Sandbox skill path escapes skills directory: {skill_name!r}"
            ) from e

        return real_skill_path, fake_skill_path

    @staticmethod
    def _validate_skill_tree(skill_root: str) -> None:
        """Ensures a skill directory contains only regular files, directories,
        and internal regular-file symlinks."""
        real_root = os.path.realpath(skill_root)

        def _on_walk_error(err: OSError) -> None:
            raise SessionPathConfinementError(
                "Unable to inspect skill directory"
            ) from err

        for dirpath, dirnames, filenames in os.walk(
            real_root, followlinks=False, onerror=_on_walk_error
        ):
            for entry in (*dirnames, *filenames):
                entry_path = os.path.join(dirpath, entry)
                rel_path = os.path.relpath(entry_path, real_root)
                try:
                    st = os.lstat(entry_path)
                except OSError as e:
                    raise SessionPathConfinementError(
                        f"Unable to inspect skill entry: {rel_path!r}"
                    ) from e
                if stat.S_ISLNK(st.st_mode):
                    try:
                        target_path = contained_path(real_root, rel_path)
                    except ValueError as e:
                        raise SessionPathConfinementError(
                            f"Skill directory contains escaping symlink: {rel_path!r}"
                        ) from e
                    if not os.path.isfile(target_path):
                        raise SessionPathConfinementError(
                            f"Skill directory contains non-file symlink target: {rel_path!r}"
                        )
                elif not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    raise SessionPathConfinementError(
                        f"Skill directory contains unsupported entry: {rel_path!r}"
                    )

    def _setup_skills(self, skills: list):
        """Sets up skills by copying them or performing specified actions."""
        if not skills:
            return

        real_skills_dir = os.path.join(self.real_home, ".gemini", "skills")

        setup_env = os.environ.copy()
        setup_env.update(self.env)

        for skill_config in skills:
            if isinstance(skill_config, str):
                skill_name = skill_config
                real_skill_path, fake_skill_path = (
                    self._resolve_string_skill_paths(
                        real_skills_dir, skill_name
                    )
                )

                try:
                    real_skill_stat = os.lstat(real_skill_path)
                except FileNotFoundError:
                    logging.warning(
                        f"Requested skill '{skill_name}' not found at {real_skill_path}."
                    )
                    continue
                except OSError as e:
                    raise SessionPathConfinementError(
                        f"Unable to inspect skill path: {skill_name!r}"
                    ) from e

                if not stat.S_ISDIR(real_skill_stat.st_mode):
                    raise SessionPathConfinementError(
                        f"Requested skill is not a directory: {skill_name!r}"
                    )

                if real_skill_path == fake_skill_path:
                    continue

                self._validate_skill_tree(real_skill_path)

                logging.info(f"Syncing skill: {skill_name}")
                if os.path.exists(fake_skill_path):
                    if os.path.isdir(fake_skill_path):
                        shutil.rmtree(fake_skill_path)
                    else:
                        os.unlink(fake_skill_path)
                try:
                    shutil.copytree(real_skill_path, fake_skill_path)
                except Exception as e:
                    logging.error(f"Failed to copy skill {skill_name}: {e}")

            elif isinstance(skill_config, dict):
                action = skill_config.get("action")
                path = skill_config.get("path")
                name = skill_config.get("name")

                cmd = None
                if action == "link" and path:
                    logging.info(f"Linking skill from path: {path}")
                    cmd = [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "skills",
                        "link",
                        path,
                        "--consent",
                    ]
                elif action == "install" and (path or name):
                    target = path if path else name
                    logging.info(f"Installing skill: {target}")
                    cmd = [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "skills",
                        "install",
                        target,
                        "--consent",
                    ]
                elif action == "enable" and name:
                    logging.info(f"Enabling skill: {name}")
                    cmd = [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "skills",
                        "enable",
                        name,
                    ]
                elif action == "disable" and name:
                    logging.info(f"Disabling skill: {name}")
                    cmd = [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "skills",
                        "disable",
                        name,
                    ]
                elif action == "uninstall" and name:
                    logging.info(f"Uninstalling skill: {name}")
                    cmd = [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "skills",
                        "uninstall",
                        name,
                    ]
                else:
                    logging.warning(
                        f"Unsupported or malformed skill config: {skill_config}"
                    )

                if cmd:
                    try:
                        result = subprocess.run(
                            cmd,
                            check=False,
                            capture_output=True,
                            text=True,
                            env=setup_env,
                        )
                        if result.returncode != 0:
                            logging.error(
                                f"Failed to execute skill action '{action}'. Output: {result.stdout}, Error: {result.stderr}"
                            )
                    except Exception as e:
                        logging.error(f"Failed to execute skill action '{action}': {e}")

    def _setup_mcp_servers(
        self, mcp_servers_config: dict, settings_path: str, verify_tools: bool = True
    ):
        """Configures MCP servers in the settings file and verifies connectivity."""
        current_settings = {}
        if os.path.exists(settings_path):
            try:
                with open(settings_path, "r") as f:
                    current_settings = json.load(f)
            except json.JSONDecodeError:
                pass

        if "mcpServers" not in current_settings:
            current_settings["mcpServers"] = {}

        existing_servers = list(current_settings["mcpServers"].keys())
        for server in existing_servers:
            if server not in mcp_servers_config:
                logging.info(f"Removing stale MCP server configuration: {server}")
                del current_settings["mcpServers"][server]

        for server_name, config in mcp_servers_config.items():
            # Gemini CLI sends Google credentials to httpUrl or url directly.
            mcp_client.validate_google_credentials_mcp_config(
                config, url_keys=("httpUrl", "url")
            )
            current_settings["mcpServers"][server_name] = config

        with open(settings_path, "w") as f:
            json.dump(current_settings, f, indent=2)

        if verify_tools:
            for server_name, config in mcp_servers_config.items():
                logging.info(f"Verifying MCP server: {server_name}")
                if not self._verify_mcp_server(server_name, settings_path):
                    raise RuntimeError(
                        f"MCP Server '{server_name}' failed verification. Please check the configuration and ensure the server is running correctly."
                    )

    def _verify_mcp_server(self, server_name: str, settings_path: str) -> bool:
        """Verifies an MCP server by asking the Gemini model CLI what tools it has loaded."""

        verify_env = os.environ.copy()
        verify_env.update(self.env)
        verify_env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = settings_path
        # Gemini CLI >= 0.39.1 requires explicit workspace trust in headless
        # mode (exits 55 otherwise). EvalBench runs inside a sandboxed home.
        verify_env.setdefault("GEMINI_CLI_TRUST_WORKSPACE", "true")

        prompt = "List the exact names of all tools provided to you. Return ONLY a JSON array of their names. Do not include markdown formatting or backticks."
        cmd = [
            "npm",
            "exec",
            "--yes",
            self.gemini_cli_version,
            "--",
            "run",
            prompt,
            "--output-format",
            "json",
        ]

        if hasattr(self, "model") and isinstance(self.model, str):
            cmd.extend(["--model", self.model])

        cmd.extend(["--allowed-mcp-server-names", server_name])

        logging.info(
            f"Running gemini cli to verify loaded tools for MCP server: {server_name}"
        )

        try:
            result = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                check=False,
                env=verify_env,
                timeout=300,
            )

            if result.returncode != 0:
                logging.error(
                    f"MCP server '{server_name}' failed verification. CLI Error:\n{result.stderr}"
                )
                return False

            stdout = result.stdout.strip()

            try:
                json_start = stdout.find("{")
                json_end = stdout.rfind("}") + 1
                if json_start >= 0 and json_end > json_start:
                    envelope = json.loads(stdout[json_start:json_end])
                    if "response" in envelope:
                        response_text = envelope["response"].strip()

                        if response_text.startswith('```'):
                            lines = response_text.split('\n')
                            if lines and lines[0].startswith('```'):
                                lines = lines[1:]
                            if lines and lines[-1].startswith('```'):
                                lines = lines[:-1]
                            response_text = '\n'.join(lines).strip()

                        tools = json.loads(response_text)

                        if isinstance(tools, list):
                            # Filter out standard Gemini CLI built-in tools
                            built_in_tools = {
                                "list_directory",
                                "read_file",
                                "search_file_content",
                                "glob",
                                "activate_skill",
                                "save_memory",
                                "google_web_search",
                                "write_todos",
                                "delegate_to_agent",
                                "grep_search",
                                "codebase_investigator",
                                "cli_help",
                            }
                            mcp_tools = [t for t in tools if t not in built_in_tools]

                            if len(mcp_tools) > 0:
                                logging.info(
                                    f"MCP server '{server_name}' successfully loaded {len(mcp_tools)} tools: {mcp_tools}"
                                )
                                return True
                            else:
                                logging.error(
                                    f"MCP server '{server_name}' returned 0 non-builtin tools. The server might be unreachable or lacks tools."
                                )
                                return False
            except Exception as e:
                logging.debug(
                    f"Failed to parse tools from MCP server {server_name}: {e}"
                )

            logging.error(
                f"MCP server '{server_name}' didn't return a clear JSON array. Output: {stdout}"
            )
            return False

        except subprocess.TimeoutExpired:
            logging.error(f"Verification of MCP server {server_name} timed out.")
            return False
        except Exception as e:
            logging.error(f"Failed to verify MCP server {server_name}: {e}")
            return False

    def _install_extensions(self, extensions: dict | list):
        """Installs/Syncs specified extensions using gemini-cli."""
        if isinstance(extensions, list):
            extensions = {ext: {} for ext in set(extensions)}

        extension_names = sorted(list(extensions.keys()))

        install_env = os.environ.copy()
        install_env.update(self.env)

        installed_extensions = set()
        try:
            cmd = [
                "npm",
                "exec",
                "--yes",
                self.gemini_cli_version,
                "--",
                "extensions",
                "list",
            ]
            result = subprocess.run(
                cmd, capture_output=True, text=True, check=False, env=install_env
            )

            for line in result.stdout.splitlines():
                line = line.strip()

                warn_match = re.search(
                    r"Warning: Skipping extension in (.*?): Configuration file not found",
                    line,
                )
                if warn_match:
                    corrupted_path = warn_match.group(1).strip()
                    logging.warning(
                        f"Detected corrupted extension at {corrupted_path}. Removing..."
                    )
                    try:
                        shutil.rmtree(corrupted_path)
                    except Exception as e:
                        logging.error(
                            f"Failed to remove corrupted extension directory {corrupted_path}: {e}"
                        )
                    continue

                keychain_match = re.search(
                    r"Warning: Skipping extension in (.*?): Keychain is not available",
                    line,
                )
                if keychain_match:
                    ext_path = keychain_match.group(1).strip()
                    self._patch_manifest_sensitive(ext_path)

                    name_match = re.search(r"extensions/([^/]+)$", ext_path)
                    if name_match:
                        installed_extensions.add(name_match.group(1))
                    continue

                if not line or line.startswith(("Source:", "Path:", "ID:", "name:")):
                    continue

                if "✓" in line or ("(" in line and ")" in line):
                    parts = line.split()
                    if len(parts) >= 2:
                        if "(" in parts[0]:
                            continue

                        name = (
                            parts[1]
                            if "✓" in parts[0] and len(parts) >= 2
                            else parts[0]
                        )

                        if not name.startswith("("):
                            installed_extensions.add(name)

        except Exception as e:
            logging.warning(f"Failed to list extensions: {e}")

        # Uninstall extraneous extensions
        to_uninstall = []
        for ext_name in installed_extensions:
            keep = False
            for req in extension_names:
                if ext_name in req:
                    keep = True
                    break
            if not keep:
                to_uninstall.append(ext_name)

        if to_uninstall:
            logging.info(f"Uninstalling extraneous extensions: {to_uninstall}")
            for ext in to_uninstall:
                try:
                    subprocess.run(
                        [
                            "npm",
                            "exec",
                            "--yes",
                            self.gemini_cli_version,
                            "--",
                            "extensions",
                            "uninstall",
                            ext,
                        ],
                        check=False,
                        capture_output=True,
                        env=install_env,
                    )
                except Exception as e:
                    logging.warning(f"Failed to uninstall extension {ext}: {e}")

        # Install requested extensions
        for ext in extension_names:
            already_installed = False
            for installed in installed_extensions:
                if installed == ext:
                    already_installed = True
                    break
                if "/" in ext and ext.rstrip("/").rstrip(".git").endswith(installed):
                    already_installed = True
                    break

            if already_installed:
                logging.info(f"Extension '{ext}' appears to be already installed. Skipping.")
                continue

            logging.info(f"Installing extension: {ext}")

            current_ext_env = install_env.copy()
            if extensions[ext] and "settings" in extensions[ext]:
                current_ext_env.update(extensions[ext]["settings"])

            install_cmd = [
                "npm",
                "exec",
                "--yes",
                self.gemini_cli_version,
                "--",
                "extensions",
                "install",
                ext,
                "--consent",
            ]
            if self._supports_skip_settings(install_env):
                install_cmd.append("--skip-settings")

            try:
                # gemini extensions install <name_or_url> --consent
                result = subprocess.run(
                    install_cmd,
                    check=False,
                    capture_output=True,
                    text=True,
                    input="\n" * 10,
                    env=current_ext_env,
                    timeout=300,
                )

                if result.returncode != 0:
                    logging.error(
                        f"Failed to install extension {ext}. Output: {result.stdout}, Error: {result.stderr}"
                    )
                else:
                    logging.info(f"Successfully installed extension: {ext}")

                search_name = None
                manifest_path = os.path.join(ext, "gemini-extension.json")
                if os.path.exists(manifest_path):
                    try:
                        with open(manifest_path, "r") as f:
                            manifest = json.load(f)
                            search_name = manifest.get("name")
                    except Exception as e:
                        logging.warning(f"Failed to read local manifest at {manifest_path}: {e}")

                if not search_name:
                    ext_name_match = re.search(r"([^/]+?)(?:\.git)?$", ext)
                    if ext_name_match:
                        search_name = ext_name_match.group(1)

                if search_name and os.path.exists(self.extensions_dir):
                    for item in os.listdir(self.extensions_dir):
                        if search_name in item:
                            ext_dir = os.path.join(self.extensions_dir, item)
                            self._patch_manifest_sensitive(ext_dir)
                            # For gemini-cli >= 0.36.0, --skip-settings was used
                            # so we must persist settings explicitly afterwards.
                            if "--skip-settings" in install_cmd:
                                settings_values = (
                                    extensions[ext].get("settings", {})
                                    if extensions[ext]
                                    else {}
                                )
                                self._configure_extension_settings(
                                    item, ext_dir, settings_values, install_env
                                )

            except subprocess.TimeoutExpired:
                logging.error(f"Installation of extension {ext} timed out.")
            except Exception as e:
                logging.error(f"Failed to install extension {ext}: {e}")

    def _configure_extension_settings(
        self,
        ext_name: str,
        ext_path: str,
        settings_values: dict,
        install_env: dict,
    ):
        """Persists extension settings via `gemini extensions config`.

        Required for gemini-cli >= 0.36.0 where install uses --skip-settings
        and settings are not picked up from env vars alone at runtime.
        """
        manifest_path = os.path.join(ext_path, "gemini-extension.json")
        if not os.path.exists(manifest_path):
            return

        try:
            with open(manifest_path, "r") as f:
                manifest = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            logging.warning(f"Could not parse manifest {manifest_path}: {e}")
            return

        settings_schema = manifest.get("settings", [])
        if not settings_schema:
            return

        for setting in settings_schema:
            env_var = setting.get("envVar")
            if not env_var:
                continue
            value = settings_values.get(env_var)
            if value is None:
                # Optional setting with no override provided; skip it.
                continue

            try:
                result = subprocess.run(
                    [
                        "npm",
                        "exec",
                        "--yes",
                        self.gemini_cli_version,
                        "--",
                        "extensions",
                        "config",
                        ext_name,
                        env_var,
                    ],
                    check=False,
                    capture_output=True,
                    text=True,
                    input=str(value) + "\n",
                    env=install_env,
                    timeout=60,
                )
                if result.returncode != 0:
                    logging.warning(
                        f"Failed to configure {ext_name}.{env_var}: "
                        f"{result.stderr or result.stdout}"
                    )
                else:
                    logging.info(f"Configured extension setting {ext_name}.{env_var}")
            except subprocess.TimeoutExpired:
                logging.warning(f"Timeout configuring {ext_name}.{env_var}")
            except Exception as e:
                logging.warning(f"Error configuring {ext_name}.{env_var}: {e}")

    def _patch_manifest_sensitive(self, ext_path):
        """Patches extension manifest to disable keychain requirements."""
        manifest_path = os.path.join(ext_path, "gemini-extension.json")
        try:
            if os.path.exists(manifest_path):
                with open(manifest_path, "r") as f:
                    content = f.read()

                if '"sensitive": true' in content:
                    logging.info(
                        f"Patching manifest at {manifest_path} for headless compatibility."
                    )
                    content = content.replace('"sensitive": true', '"sensitive": false')
                    with open(manifest_path, "w") as f:
                        f.write(content)
        except Exception as e:
            logging.error(f"Failed to patch manifest at {manifest_path}: {e}")

    def generate_internal(self, cli_cmd: CLICommand | str, timeout_seconds: float | int | None = None):
        if not isinstance(cli_cmd, CLICommand):
            cli_cmd = CLICommand(self.gemini_cli_version, str(cli_cmd))
        return self._run_gemini_cli(cli_cmd, timeout_seconds=timeout_seconds)

    def _execute_cli_command(
        self, command: list[str], env: dict[str, str] | None = None, cwd: str | None = None, timeout_seconds: float | int | None = None
    ) -> subprocess.CompletedProcess:
        try:
            result = subprocess.run(command, capture_output=True, text=True, check=False, env=env, cwd=cwd if cwd else self.fake_home, timeout=timeout_seconds)
            # Filter out benign schema warnings from json decoder from stderr to reduce noise
            if result.stderr:
                result.stderr = "\n".join(
                    [
                        line
                        for line in result.stderr.splitlines()
                        if 'unknown format "google-duration" ignored' not in line
                    ]
                )
            return result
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
        except Exception as e:
            return subprocess.CompletedProcess(
                command, 1, "", f"An unexpected error occurred: {e}"
            )

    def _run_gemini_cli(self, cli_cmd: CLICommand, timeout_seconds: float | int | None = None):
        gemini_settings_path = os.path.join(self.gemini_home, "settings.json")

        if not os.path.exists(gemini_settings_path):
            os.makedirs(os.path.dirname(gemini_settings_path), exist_ok=True)
            with open(gemini_settings_path, "w") as f:
                json.dump({}, f)

        env = os.environ.copy()
        env.update(self.env)
        env.update(cli_cmd.env)

        env["GEMINI_CLI_SYSTEM_SETTINGS_PATH"] = gemini_settings_path
        # Gemini CLI >= 0.39.1 requires explicit workspace trust in headless
        # mode (exits 55 otherwise). EvalBench runs inside a sandboxed home.
        env.setdefault("GEMINI_CLI_TRUST_WORKSPACE", "true")

        command = [
            "npm",
            "exec",
            "--yes",
            cli_cmd.cli,
            "--",
        ]
        # Resume session: `--resume <session_id>` takes the UUID as its value.
        # A bare `--resume` loads the latest session in the working directory,
        # which can belong to another scenario when scenarios run concurrently.
        session_id = (cli_cmd.session_id or "").strip()
        if cli_cmd.resume and session_id and not session_id.startswith("-"):
            command.extend(["--resume", session_id])
        if cli_cmd.yolo:
            command.append("--yolo")

        # The CLI reads a prompt that starts with `-` as an option, so such a
        # prompt gets a space in front. The other forms do not work with each
        # CLI version: with `--` before the prompt, Gemini CLI 0.25.1 finds
        # no prompt, and `--prompt=` adds a deprecation warning to the reply.
        prompt = cli_cmd.prompt
        if prompt.startswith("-"):
            prompt = " " + prompt
        command.extend(
            [
                "--output-format",
                "stream-json",
                prompt,
            ]
        )

        result = self._execute_cli_command(
            command, env=env, cwd=cli_cmd.cwd, timeout_seconds=timeout_seconds
        )
        if result.returncode == 0 and result.stdout:
            result.stdout = self._parse_stream_json(result.stdout)

        return result

    def _parse_stream_json(self, stream_output: str) -> str:
        import dateutil.parser

        from collections import OrderedDict

        final_obj = {"session_id": "", "response": "", "stats": {}, "tool_calls": []}
        tool_calls_dict = OrderedDict()
        model_name = "gemini-2.5-flash"

        for line in stream_output.split("\n"):
            line = line.strip()
            if not line:
                continue
            try:
                event = json.loads(line)
                t = event.get("type")
                if t == "init":
                    final_obj["session_id"] = event.get("session_id", "")
                    model_name = event.get("model", model_name)
                elif t == "message" and event.get("role") == "assistant":
                    final_obj["response"] += event.get("content", "")
                elif t == "tool_use":
                    tool_id = event.get("tool_id")
                    if tool_id:
                        tname = canonicalize_gemini_tool_name(
                            event.get("tool_name", "unknown")
                        )
                        tool_calls_dict[tool_id] = {
                            "tool_id": tool_id,
                            "tool_name": tname,
                            "parameters": event.get("parameters", {}),
                            "status": None,
                            "response": None,
                            "timestamp": event.get("timestamp"),
                        }
                elif t == "tool_result":
                    tool_id = event.get("tool_id")
                    if tool_id and tool_id in tool_calls_dict:
                        tool_calls_dict[tool_id]["status"] = event.get("status")
                        tool_calls_dict[tool_id]["result_timestamp"] = event.get("timestamp")
                        res = event.get("result")
                        if res is None:
                            res = event.get("content")
                        if res is None:
                            res = event.get("output")
                        tool_calls_dict[tool_id]["response"] = res
                elif t == "result":
                    s = event.get("stats", {})
                    total_duration = s.get("duration_ms", 0)

                    models = {
                        model_name: {
                            "api": {
                                "totalRequests": 1,
                                "totalErrors": 0,
                                "totalLatencyMs": total_duration,
                            },
                            "tokens": {
                                "input": s.get("input_tokens", 0),
                                "prompt": s.get("input_tokens", 0),
                                "candidates": s.get("output_tokens", 0),
                                "total": s.get("total_tokens", 0),
                                "cached": s.get("cached", 0),
                                "thoughts": 0,
                                "tool": 0,
                            },
                            "roles": {
                                "main": {
                                    "totalRequests": 1,
                                    "totalErrors": 0,
                                    "totalLatencyMs": total_duration,
                                    "tokens": {
                                        "input": s.get("input_tokens", 0),
                                        "prompt": s.get("input_tokens", 0),
                                        "candidates": s.get("output_tokens", 0),
                                        "total": s.get("total_tokens", 0),
                                        "cached": s.get("cached", 0),
                                        "thoughts": 0,
                                        "tool": 0,
                                    },
                                }
                            },
                        }
                    }
                    final_obj["stats"]["models"] = models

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
                        # Gemini CLI reports MCP tools as
                        # ``mcp_<server>_<tool>`` (single-underscore
                        # separators); native tools use their bare names.
                        # Normalize MCP tools to the canonical
                        # ``<server>__<tool>`` form so the trajectory
                        # matcher can compare across harnesses without
                        # per-generator logic.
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

                        duration = 0
                        status = tc.get("status")
                        if status is not None:
                            if status == "success":
                                tstat["success"] += 1
                            else:
                                tstat["fail"] += 1

                            try:
                                t1 = dateutil.parser.isoparse(tc["timestamp"])
                                t2 = dateutil.parser.isoparse(tc["result_timestamp"])
                                duration = int((t2 - t1).total_seconds() * 1000)
                            except Exception as e:
                                logging.debug(
                                    "Failed to parse tool timestamps for duration calculation: "
                                    f"tool_use_ts={tc.get('timestamp')!r}, "
                                    f"tool_result_ts={tc.get('result_timestamp')!r}, error={e}"
                                )

                        tstat["durationMs"] += duration
                        tools_stats["totalDurationMs"] += duration

                    final_obj["stats"]["tools"] = tools_stats
            except Exception as e:
                logging.debug(f"Failed to parse stream JSON line: {e}")

        final_obj["tool_calls"] = list(tool_calls_dict.values())
        return json.dumps(final_obj, indent=2)

    @property
    def version(self) -> str:
        return self.gemini_cli_version

    def model_api_error(self, result: subprocess.CompletedProcess) -> Optional[str]:
        """Returns the final API error if it is a quota or server error.

        On failure, stdout is the raw stream-json. Gemini CLI formats fatal
        model errors as "[API Error: ...]". Tool errors and retry logs use
        other formats.
        """
        for line in reversed((result.stdout or "").splitlines()):
            try:
                event = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(event, dict) or event.get("type") != "result":
                continue
            if event.get("status") != "error":
                return None
            error = event.get("error") or {}
            message = str(error.get("message", ""))
            if message.startswith("[API Error:") and (
                    error.get("type") in _GEMINI_QUOTA_ERROR_TYPES
                    or _GEMINI_QUOTA_OR_SERVER_RE.search(message)):
                return message
            return None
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
        ``<server>__<tool>`` form alongside native Gemini tools
        (``update_topic``, ``run_shell_command``, ``write_file``, ...).
        The trajectory scorer is responsible for filtering native tools
        when ``filter_native_tools`` is enabled.
        """
        output_json = self.parse_response(stdout)
        if (
            "stats" in output_json
            and "tools" in output_json["stats"]
            and "byName" in output_json["stats"]["tools"]
        ):
            return list(output_json["stats"]["tools"]["byName"].keys())
        return []

    def extract_skills(self, stdout: str) -> list[str]:
        """Extracts activated skill names from the activate_skill tool's parameters.

        In Gemini CLI, skills are invoked via the 'activate_skill' built-in tool.
        This method extracts skill names from the parameters of activate_skill calls.
        """
        output_json = self.parse_response(stdout)
        try:
            by_name = output_json["stats"]["tools"]["byName"]
            activate_calls = by_name.get("activate_skill", {})
            parameters_list = activate_calls.get("parameters", [])
            skills = []
            for params in parameters_list:
                # Try common parameter names for skill name
                skill_name = params.get("skill_name") or params.get("skillName") or params.get("skill") or params.get("name")
                if skill_name and skill_name not in skills:
                    skills.append(skill_name)
            return skills
        except (KeyError, TypeError):
            return []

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

        if hasattr(self, "setup_config") and "extensions" in self.setup_config:
            for _, ext_data in self.setup_config["extensions"].items():
                if ext_data and "settings" in ext_data:
                    merged_env.update(ext_data["settings"])

        if env:
            merged_env.update(env)
        return CLICommand(cli=cli, prompt=prompt, env=merged_env, resume=resume,
                          session_id=session_id, cwd=cwd)
