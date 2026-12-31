from abc import abstractmethod
from contextlib import contextmanager
import re
import signal
import subprocess
import threading
import urllib.parse
from typing import Optional

from mcp import types as mcp_types

from . import mcp_client
from .generator import QueryGenerator
from .tool_naming import canonical_tool_name
import logging
import os
import shutil
import stat
import sys
from util import safepath
from util.config import REDACTED, redact_secrets
from util.context import rpc_id_var
from util.redaction import REDACTED_PRIVATE_KEY, REDACTED_TOKEN, redact_text
from util.safepath import SessionPathConfinementError, contained_path
from util.sessionmgr import validate_session_id


def write_owner_only_file(
    path: str, content: str | bytes, base_dir: str
) -> None:
    """Writes a file with mode 0600 without following symlinks or hardlinks.

    Walks each directory segment below ``base_dir`` with
    ``O_DIRECTORY | O_NOFOLLOW``, opens the target with
    ``O_NOFOLLOW | O_NONBLOCK``, rejects non-regular files and hardlinks
    (``st_nlink > 1``), and calls ``fchmod(fd, 0o600)`` before truncating and
    writing.
    """
    abs_base = os.path.abspath(base_dir)
    abs_path = os.path.abspath(path)
    if (
        os.path.commonpath([abs_base, abs_path]) != abs_base
        or abs_path == abs_base
    ):
        raise ValueError(
            f"Path {path!r} escapes base directory {base_dir!r}"
        )
    rel_path = os.path.relpath(abs_path, abs_base)
    parts = rel_path.split(os.sep)
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(
            f"Path {path!r} is not a valid child of {base_dir!r}"
        )

    data = content.encode("utf-8") if isinstance(content, str) else content
    dir_flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    file_flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        dir_flags |= os.O_CLOEXEC
        file_flags |= os.O_CLOEXEC

    dir_fd = os.open(abs_base, dir_flags)
    try:
        for segment in parts[:-1]:
            try:
                next_fd = os.open(segment, dir_flags, dir_fd=dir_fd)
            except FileNotFoundError:
                try:
                    os.mkdir(segment, 0o700, dir_fd=dir_fd)
                except FileExistsError:
                    # Another caller created the segment first. The open below
                    # verifies it is a real directory without following links.
                    pass
                next_fd = os.open(segment, dir_flags, dir_fd=dir_fd)
            os.close(dir_fd)
            dir_fd = next_fd

        fd = os.open(parts[-1], file_flags, 0o600, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"Refusing to write non-regular file: {abs_path}")
            if st.st_nlink > 1:
                raise OSError(f"Refusing to write hardlinked file: {abs_path}")
            os.fchmod(fd, 0o600)
            os.ftruncate(fd, 0)
            with os.fdopen(fd, "wb") as f:
                fd = -1
                f.write(data)
        finally:
            if fd != -1:
                os.close(fd)
    finally:
        os.close(dir_fd)


_SETUP_STDERR_BYTES = 64 * 1024


@contextmanager
def _capture_setup_stderr(enabled: bool):
    """Drain stderr separately so communicate() never buffers installer output."""
    tail = bytearray()
    if not enabled:
        yield subprocess.DEVNULL, tail
        return

    read_fd, write_fd = os.pipe()
    buffer = bytearray()

    def drain():
        with os.fdopen(read_fd, "rb") as stream:
            while chunk := stream.read1(8192):
                buffer.extend(chunk)
                # Keep one extra byte to identify the first complete line.
                del buffer[:-(_SETUP_STDERR_BYTES + 1)]

    reader = threading.Thread(target=drain, daemon=True)
    try:
        reader.start()
    except BaseException:
        os.close(read_fd)
        os.close(write_fd)
        raise
    try:
        yield write_fd, tail
    finally:
        os.close(write_fd)
        # A surviving descendant could still hold the pipe open. Do not block
        # teardown or log a partial diagnostic in that case.
        reader.join(timeout=1)
        if not reader.is_alive():
            # A split line may have lost the label needed for redaction.
            if len(buffer) > _SETUP_STDERR_BYTES:
                buffer = buffer.partition(b"\n")[2]
            tail.extend(buffer)


def _setup_stderr_tail(stderr: bytes, env: dict) -> str:
    """Redact before truncation so the cut cannot split a secret from its label."""
    # Match URLs and labels before literal values can break their syntax.
    text = redact_text(stderr.decode("utf-8", errors="replace"))
    # Git URLs can contain credentials in userinfo, query strings or fragments.
    text = re.sub(r"\b\w+://\S+", REDACTED, text)
    text = re.sub(
        r"(?im)^.*(?:(?:password|passwd|passphrase|credentials?|token|api[_-]?key|"
        r"secret|authorization|cookie)\\*['\"]?[ \t]*[:=]|\bBearer[ \t]+\S).*$",
        REDACTED, text,
    )
    # PWD is the working directory, not a password. Avoid partial replacements
    # of longer secrets and of the markers inserted by the redactors above.
    markers = (REDACTED, REDACTED_TOKEN, REDACTED_PRIVATE_KEY)
    secrets = set()
    for key, masked in redact_secrets(env).items():
        value = env[key]
        if key == "PWD" or masked != REDACTED or not isinstance(value, str):
            continue
        if len(value) >= 4 and not any(value in marker for marker in markers):
            secrets.add(value)
    for value in sorted(secrets, key=len, reverse=True):
        text = text.replace(value, REDACTED)
    return " ".join(text.split())[-1024:]


class AgentSetupError(RuntimeError):
    """A required dependency failed before the first agent turn.

    The Eval RPC returns the message to the caller. Do not include repository
    URLs, local paths, or subprocess output.
    """


class AgentCliGenerator(QueryGenerator):
    """Shared base for CLI-driven agent generators (gemini_cli, claude_code,
    codex_cli, agy_cli, agent_grpc_proxy).

    The evaluator treats every subclass uniformly: build a command with
    ``create_command``, run it with ``safe_generate``, then read structured
    data with ``parse_response`` / ``extract_tools`` / ``extract_skills``. The
    reported agent version label is exposed via the ``version`` property.
    Membership in this class is what ``AgentEvaluator`` keys off of, so a new
    CLI generator only needs to subclass this -- no evaluator changes.
    """

    PLUGIN_SETUP_TIMEOUT_SECONDS = 120

    @contextmanager
    def _plugin_setup(self, source: str):
        """Identify the failed plugin by its config entry, not its contents."""
        try:
            yield
        except AgentSetupError as e:
            raise AgentSetupError(f"{self.name} {source}: {e}") from e
        except OSError as e:
            raise AgentSetupError(
                f"{self.name} {source}: plugin setup failed ({type(e).__name__})"
            ) from None

    @staticmethod
    def _validate_skill_tree(skill_root: str, *, ignore_dirs: frozenset[str] = frozenset()) -> None:
        """Allow directories, single-link regular files and internal symlinks to such files."""
        skill_root = os.path.normpath(skill_root)
        if os.path.islink(skill_root):
            raise SessionPathConfinementError("Refusing to copy a symlinked skill directory")
        real_root = os.path.realpath(skill_root)

        def _on_walk_error(err: OSError) -> None:
            raise SessionPathConfinementError(
                "Unable to inspect skill directory"
            ) from err

        for dirpath, dirnames, filenames in os.walk(
            real_root, followlinks=False, onerror=_on_walk_error
        ):
            # Match the copy exclusions before descending into a local clone's .git directory.
            if ignore_dirs:
                dirnames[:] = [name for name in dirnames if name not in ignore_dirs]
                filenames = [name for name in filenames if name not in ignore_dirs]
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
                        st = os.stat(target_path)
                    except OSError as e:
                        raise SessionPathConfinementError(
                            f"Unable to inspect skill symlink target: {rel_path!r}"
                        ) from e
                    except ValueError as e:
                        raise SessionPathConfinementError(
                            f"Skill directory contains escaping symlink: {rel_path!r}"
                        ) from e
                    if not stat.S_ISREG(st.st_mode):
                        raise SessionPathConfinementError(
                            f"Skill directory contains non-file symlink target: {rel_path!r}"
                        )
                elif not (stat.S_ISREG(st.st_mode) or stat.S_ISDIR(st.st_mode)):
                    raise SessionPathConfinementError(
                        f"Skill directory contains unsupported entry: {rel_path!r}"
                    )
                if stat.S_ISREG(st.st_mode) and st.st_nlink > 1:
                    raise SessionPathConfinementError(
                        f"Skill directory contains a hardlinked file: {rel_path!r}"
                    )

    def _skill_entries(self, skills: object):
        if not isinstance(skills, list):
            raise AgentSetupError(f"{self.name} setup.skills: Expected a list")
        return enumerate(skills)

    @staticmethod
    def _remove_setup_target(target: str) -> None:
        """Remove stale setup files without following links to directories."""
        if os.path.islink(target) or (os.path.lexists(target) and not os.path.isdir(target)):
            os.unlink(target)
        elif os.path.isdir(target):
            shutil.rmtree(target)

    def _clone_plugin_repo(self, url: str, workdir: str, env: dict) -> str:
        """Clone a plugin repository, optionally pinned to a branch or tag."""
        if not isinstance(url, str) or not url.strip() or "\x00" in url:
            raise AgentSetupError("install_from_repo requires a URL")
        clone_url, _, ref = url.partition("#")
        # Derive the directory name only from the path, never from credentials
        # or query parameters. Keep the original URL for git.
        if "://" in clone_url.partition("?")[0]:
            try:
                parsed = urllib.parse.urlsplit(clone_url)
            except ValueError:
                raise AgentSetupError("Invalid plugin repository URL") from None
            if not parsed.scheme or (not parsed.hostname and parsed.scheme != "file"):
                raise AgentSetupError("Invalid plugin repository URL")
            path = parsed.path
        else:
            # SCP-style remotes use [user@]host:path rather than a URL scheme.
            path = clone_url.partition("?")[0]
            if ":" in path.split("/", 1)[0]:
                path = path.split(":", 1)[1]
        repo_name = path.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git")
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*", repo_name):
            raise AgentSetupError("Invalid plugin repository name")
        try:
            workdir = safepath.safe_session_path(self.fake_home, workdir, allow_directory=True)
        except safepath.SessionPathConfinementError:
            raise AgentSetupError("Invalid plugin clone directory") from None
        os.makedirs(workdir, exist_ok=True)
        target = os.path.join(workdir, repo_name)
        self._remove_setup_target(target)

        cmd = ["git", "clone", "--depth", "1"]
        if ref:
            cmd.extend(["--branch", ref])
        cmd.extend(["--", clone_url, target])
        self._run_setup_command(cmd, "Plugin clone", env)
        return target

    @staticmethod
    def _run_setup_command(
        cmd: list[str], operation: str, env: dict, *,
        timeout: int = PLUGIN_SETUP_TIMEOUT_SECONDS,
        input_text: str | None = None, cwd: str | None = None,
        log_failure: bool = True,
        user: int | None = None, group: int | None = None,
        extra_groups: list[int] | None = None,
    ) -> None:
        """Run a setup command without returning its arguments or output."""
        try:
            data = input_text.encode() if input_text is not None else None
            with _capture_setup_stderr(log_failure) as (stderr_fd, tail), subprocess.Popen(
                cmd, env=env, cwd=cwd, start_new_session=True,
                user=user, group=group, extra_groups=extra_groups,
                stdin=subprocess.PIPE if data is not None else subprocess.DEVNULL,
                stdout=subprocess.DEVNULL, stderr=stderr_fd,
            ) as process:
                try:
                    process.communicate(input=data, timeout=timeout)
                except BaseException:
                    # A detached installer does not receive the caller's Ctrl+C.
                    # Terminate the group before Popen.__exit__ waits for it.
                    if process.poll() is None:
                        try:
                            if hasattr(os, "killpg"):
                                os.killpg(process.pid, signal.SIGKILL)
                            else:
                                process.kill()
                        except OSError:
                            process.kill()
                        process.wait()
                    raise
        except subprocess.TimeoutExpired:
            raise AgentSetupError(f"{operation} timed out after {timeout}s") from None
        except (OSError, TypeError, ValueError, subprocess.SubprocessError) as e:
            raise AgentSetupError(f"{operation} failed ({type(e).__name__})") from None
        if process.returncode != 0:
            if tail:
                logging.error("%s failed (exit %d): %s", operation, process.returncode,
                              _setup_stderr_tail(bytes(tail), env))
            raise AgentSetupError(f"{operation} failed (exit {process.returncode})")

    @staticmethod
    def _is_shared_sandbox() -> bool:
        """Returns True on the eval server, where the session sandboxes share
        one volume."""
        return (
            bool(sys.argv)
            and os.path.basename(sys.argv[0]) == "eval_server.py"
        )

    @staticmethod
    def _server_session_id() -> str:
        """Returns the validated RPC session ID in server mode.

        Server mode ignores any session_id inside client-uploaded model configs
        and rejects unset or "default" RPC context values.
        """
        session_id = rpc_id_var.get(None)
        if session_id == "default":
            raise ValueError("Invalid session_id: 'default'")
        return validate_session_id(session_id)

    def _setup_gcloud_credentials(self, env: dict, real_home: str, fake_home: str):
        """Makes gcloud credentials available to the sandboxed CLI.

        A local run copies the ADC file into the fake home and uses the real
        gcloud config. A shared sandbox gets no credential file and its own
        gcloud config directory.
        """
        adc_path = env.get("GOOGLE_APPLICATION_CREDENTIALS")
        if not adc_path:
            adc_path = os.path.join(
                real_home,
                ".config",
                "gcloud",
                "application_default_credentials.json",
            )
            if os.path.exists(adc_path):
                env["GOOGLE_APPLICATION_CREDENTIALS"] = adc_path

        fake_gcloud_dir = os.path.join(fake_home, ".config", "gcloud")
        if AgentCliGenerator._is_shared_sandbox():
            if "CLOUDSDK_CONFIG" not in env:
                env["CLOUDSDK_CONFIG"] = fake_gcloud_dir
            return

        if adc_path and os.path.exists(adc_path):
            os.makedirs(fake_gcloud_dir, exist_ok=True)
            fake_adc_path = os.path.join(
                fake_gcloud_dir, "application_default_credentials.json"
            )
            if os.path.abspath(adc_path) != os.path.abspath(fake_adc_path):
                shutil.copy2(adc_path, fake_adc_path)

        if "CLOUDSDK_CONFIG" not in env:
            env["CLOUDSDK_CONFIG"] = os.path.join(
                real_home, ".config", "gcloud"
            )

    @staticmethod
    def fetch_mcp_tools(
        mcp_servers: dict, timeout: int = 30
    ) -> list[mcp_types.Tool]:
        """Aggregate ``tools/list`` across a ``setup.mcp_servers`` block.

        Each tool is namespaced ``<server>__<tool>`` to match the
        ``expected_trajectory`` format in CUJ datasets. Only Streamable HTTP
        servers are queried; others are skipped.
        """
        aggregated: list[mcp_types.Tool] = []
        effective_timeout = None
        for server_name, server_config in (mcp_servers or {}).items():
            server_config = server_config or {}
            url = server_config.get("httpUrl") or server_config.get("url")
            if not url:
                logging.warning(
                    "mcp: server %r has no httpUrl or url configured; skipping",
                    server_name,
                )
                continue
            if effective_timeout is None:
                effective_timeout = mcp_client._validate_timeout(timeout)
            mcp_client._validate_http_url(url)
            tools = mcp_client.fetch_tools_http(
                url, mcp_client.auth_headers(server_config), effective_timeout
            )
            logging.info("mcp: %s -> %d tools", server_name, len(tools))
            aggregated.extend(
                mcp_types.Tool(
                    name=canonical_tool_name(server_name, t.name),
                    description=t.description or "",
                    inputSchema=t.inputSchema,
                )
                for t in tools
            )
        return aggregated

    @property
    @abstractmethod
    def version(self) -> str:
        raise NotImplementedError("Subclasses must implement this property")

    @abstractmethod
    def create_command(
        self, cli: str, prompt: str, env: dict = None, resume: bool = False,
        session_id: str = None, cwd: str = None,
    ):
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def safe_generate(
        self, cli_cmd, timeout_seconds: Optional[float] = None
    ) -> subprocess.CompletedProcess:
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def parse_response(self, stdout: str) -> dict:
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def extract_tools(self, stdout: str) -> list:
        raise NotImplementedError("Subclasses must implement this method")

    @abstractmethod
    def extract_skills(self, stdout: str) -> list:
        raise NotImplementedError("Subclasses must implement this method")

    def model_api_error(
        self, result: subprocess.CompletedProcess
    ) -> Optional[str]:
        """Returns the model API error if it is a quota or server error.

        The tool under test cannot cause these errors, so the trial is
        unscored. Each CLI overrides this. By default, every error is a failure.
        """
        return None
