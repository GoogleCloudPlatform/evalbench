import os
import pathlib
import re
from threading import Thread, Lock
import logging
import time
from absl import app
import uuid

SESSION_RESOURCES_PATH = "/tmp_sessions/"
DEFAULT_IDLE_TTL = 10800  # 3 hours
DEFAULT_MAX_ACTIVE_TTL = 28800  # 8 hours

# Session IDs come from client metadata and are used as directory names.
# Production callers send 25-32 character IDs (32-char hex or UUID).
_SESSION_ID_RE = re.compile(r"[A-Za-z0-9_.-]{16,128}")


class SessionActiveError(RuntimeError):
    """Raised when a session is already executing or applying configuration."""


def validate_session_id(session_id) -> str:
    """Returns session_id. Raises ValueError if it is unsafe or too short."""
    if (
        not isinstance(session_id, str)
        or session_id in (".", "..", "default")
        or not _SESSION_ID_RE.fullmatch(session_id)
    ):
        raise ValueError(f"Invalid session_id: {session_id!r}")
    return session_id


def safe_resource_path(session_id, address) -> str:
    """Returns the resource path. Raises ValueError if it is outside the session dir."""
    base = os.path.realpath(
        os.path.join(SESSION_RESOURCES_PATH, validate_session_id(session_id))
    )
    if not address or "\x00" in address or os.path.isabs(address):
        raise ValueError(f"Invalid resource address: {address!r}")
    # realpath resolves "../" and symlinks before the containment check.
    full_path = os.path.realpath(os.path.join(base, address))
    if full_path == base or os.path.commonpath([base, full_path]) != base:
        raise ValueError(
            f"Resource address escapes session directory: {address!r}")
    return full_path


def safe_script_path(session_dir: str, script_path: object) -> str:
    """Returns the canonical script path if it stays inside `session_dir`.

    Raises ValueError if `script_path` is not a non-empty string, contains NUL
    bytes or traversal segments, is not an absolute path inside `session_dir`,
    traverses or points to a symlink inside `session_dir`, or resolves to a
    non-regular file (such as a directory or FIFO).
    """
    if (
        not isinstance(script_path, str)
        or not script_path.strip()
        or "\x00" in script_path
    ):
        raise ValueError(f"Invalid script path: {script_path!r}")
    if not os.path.isabs(script_path):
        raise ValueError(
            f"Script path must be inside session directory: {script_path!r}"
        )
    if ".." in pathlib.PurePath(script_path).parts:
        raise ValueError(
            f"Script path must not contain '..': {script_path!r}"
        )
    norm_base = os.path.normpath(os.path.abspath(session_dir))
    if os.path.islink(norm_base):
        raise ValueError(
            f"Session directory must not be a symlink: {session_dir!r}"
        )
    real_base = os.path.realpath(norm_base)
    norm_path = os.path.normpath(script_path)
    if os.path.commonpath([norm_base, norm_path]) == norm_base:
        rel = os.path.relpath(norm_path, norm_base)
    elif os.path.commonpath([real_base, norm_path]) == real_base:
        rel = os.path.relpath(norm_path, real_base)
    else:
        raise ValueError(
            f"Script path escapes session directory: {script_path!r}"
        )
    if rel in (".", "") or ".." in pathlib.PurePath(rel).parts:
        raise ValueError(
            f"Script path escapes session directory: {script_path!r}"
        )
    current = real_base
    for part in pathlib.PurePath(rel).parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError(
                f"Script path must not traverse a symlink: {script_path!r}"
            )
    real_path = os.path.realpath(current)
    if (
        real_path == real_base
        or os.path.commonpath([real_base, real_path]) != real_base
    ):
        raise ValueError(
            f"Script path escapes session directory: {script_path!r}"
        )
    if os.path.lexists(real_path) and not os.path.isfile(real_path):
        raise ValueError(
            f"Script path must be a regular file: {script_path!r}"
        )
    return real_path


def _check_path_conflicts(session_id, paths):
    """Raises ValueError if a path needs a file and a dir at the same place."""
    base = os.path.realpath(os.path.join(SESSION_RESOURCES_PATH, session_id))
    addresses = {full_path: resource.address for full_path, resource in paths}
    for full_path, resource in paths:
        if os.path.isdir(full_path):
            raise ValueError(
                f"Resource address is an existing directory: {resource.address!r}")
        parent = os.path.dirname(full_path)
        while parent != base:
            if parent == os.path.dirname(parent):
                # Reached "/" without finding base. Fail closed, never spin.
                raise ValueError(
                    "Resource address escapes session directory: "
                    f"{resource.address!r}")
            if parent in addresses:
                raise ValueError(
                    f"Resource addresses conflict: {addresses[parent]!r} "
                    f"and {resource.address!r}")
            if os.path.lexists(parent) and not os.path.isdir(parent):
                raise ValueError(
                    f"Resource address has a file as a parent: {resource.address!r}")
            parent = os.path.dirname(parent)


class RWLock:
    def __init__(self):
        self.lock = Lock()
        self.write_lock = Lock()
        self.readers = 0

    def acquire_read(self):
        with self.lock:
            self.readers += 1
            if self.readers == 1:
                self.write_lock.acquire()

    def release_read(self):
        with self.lock:
            self.readers -= 1
            if self.readers == 0:
                self.write_lock.release()

    def acquire_write(self):
        self.write_lock.acquire()

    def release_write(self):
        self.write_lock.release()


class SessionManager:
    # Class default for tests that build instances via object.__new__.
    max_active_ttl = DEFAULT_MAX_ACTIVE_TTL

    def __init__(
        self,
    ):
        self.running = True
        self.sessions = {}
        self.ttl = DEFAULT_IDLE_TTL
        self.max_active_ttl = DEFAULT_MAX_ACTIVE_TTL
        self.lock = RWLock()
        self.load_sessions_from_disk()
        logging.debug("Starting reaper...")
        reaper = Thread(target=self.reaper, args=[])
        reaper.daemon = True
        reaper.start()

    def load_sessions_from_disk(self):
        try:
            if not os.path.exists(SESSION_RESOURCES_PATH):
                return
            for sid in os.listdir(SESSION_RESOURCES_PATH):
                dir_path = os.path.join(SESSION_RESOURCES_PATH, sid)
                if os.path.islink(dir_path):
                    # The server never creates a link here. A link routes
                    # writes for this session ID into its target directory.
                    try:
                        os.unlink(dir_path)
                        logging.warning(
                            f"Removed symlinked session entry {sid!r}.")
                    except OSError as e:
                        logging.warning(
                            f"Could not remove symlinked session entry "
                            f"{sid!r}: {e}")
                    continue
                if not os.path.isdir(dir_path):
                    # Leave top-level regular files (for example
                    # /tmp_sessions/impersonated_adc.json) untouched.
                    continue
                try:
                    validate_session_id(sid)
                except ValueError:
                    logging.warning(
                        f"Skipping invalid session directory {sid!r} on disk.")
                    continue
                mtime = os.path.getmtime(dir_path)
                logging.info(
                    f"Loading session {sid} from disk as tombstone with "
                    f"mtime {mtime}."
                )
                self.sessions[sid] = {
                    "create_ts": mtime,
                    "session_id": sid,
                    "tombstone": True,
                }
        except Exception as e:
            logging.error(f"Error loading sessions from disk: {e}")

    def set_ttl(self, ttl):
        self.ttl = ttl

    def get_ttl(self):
        return self.ttl

    def get_session(self, session_id):
        self.lock.acquire_read()
        try:
            return self.sessions.get(session_id)
        finally:
            self.lock.release_read()

    def write_resource_files(self, session_id, resources):
        # Validate all paths first so a bad resource causes no partial write.
        paths = [
            (safe_resource_path(session_id, resource.address), resource)
            for resource in resources
        ]
        _check_path_conflicts(session_id, paths)
        for full_path, resource in paths:
            os.makedirs(os.path.dirname(full_path), exist_ok=True)
            with open(full_path, "wb") as f:
                f.write(resource.content)

    def prune_resource_files(self, session_id):
        path = os.path.join(
            SESSION_RESOURCES_PATH, validate_session_id(session_id))
        if os.path.islink(path):
            # Remove the link only. Walking it would empty another
            # session, and rmdir on a link raises NotADirectoryError.
            os.unlink(path)
            logging.warning(
                f"Removed symlinked session entry {session_id!r}.")
            return
        if not os.path.exists(path):
            return
        for root, dirs, files in os.walk(path, topdown=False):
            for file in files:
                file_path = os.path.join(root, file)
                os.remove(file_path)
            for dir in dirs:
                dir_path = os.path.join(root, dir)
                if os.path.islink(dir_path):
                    os.unlink(dir_path)
                else:
                    os.rmdir(dir_path)
        os.rmdir(path)

    def create_session(self, session_id, owner=None):
        """Returns the session. Creates it for `owner` if it does not exist.

        `owner` is the identity of the caller, or None if the server does not
        identify callers. An existing session keeps its owner, and a session
        that load_sessions_from_disk restored has none. The caller of this
        method compares the owner with its own identity.
        """
        validate_session_id(session_id)
        self.lock.acquire_write()
        try:
            if session_id in self.sessions:
                logging.info(f"Session {session_id} already exists.")
                return self.sessions[session_id]
            logging.info(f"Create session {session_id}.")
            self.sessions[session_id] = {
                "create_ts": time.time(),
                "session_id": session_id,
                "owner": owner,
            }
            return self.sessions[session_id]
        finally:
            self.lock.release_write()

    def acquire_execution_lock(self, session_id):
        """Marks a live session as active for execution.

        Returns the session dict if acquired, or None if the session is absent
        or a pre-restart tombstone. Raises SessionActiveError if execution or
        configuration is already active on this session.
        """
        self.lock.acquire_write()
        try:
            session = self.sessions.get(session_id)
            if session is None or session.get("tombstone"):
                return None
            if session.get("active") or session.get("configuring"):
                raise SessionActiveError(
                    f"Session {session_id} is already active."
                )
            session["active"] = True
            session["lock_ts"] = time.time()
            return session
        finally:
            self.lock.release_write()

    def release_execution_lock(self, session_id):
        """Clears the active flag and resets idle TTL if the session is live."""
        self.lock.acquire_write()
        try:
            session = self.sessions.get(session_id)
            if session is not None:
                session["active"] = False
                session.pop("lock_ts", None)
                if not session.get("tombstone"):
                    session["last_active_ts"] = time.time()
        finally:
            self.lock.release_write()

    def acquire_config_lock(self, session_id):
        """Marks a live session as applying configuration.

        Returns the session dict if acquired, or None if the session is absent
        or a pre-restart tombstone. Raises SessionActiveError if execution or
        another configuration update is currently active on this session.
        """
        self.lock.acquire_write()
        try:
            session = self.sessions.get(session_id)
            if session is None or session.get("tombstone"):
                return None
            if session.get("active") or session.get("configuring"):
                raise SessionActiveError(
                    f"Session {session_id} is currently active."
                )
            session["configuring"] = True
            session["lock_ts"] = time.time()
            return session
        finally:
            self.lock.release_write()

    def release_config_lock(self, session_id):
        """Clears the config lock and resets idle TTL if the session is live."""
        self.lock.acquire_write()
        try:
            session = self.sessions.get(session_id)
            if session is not None:
                session["configuring"] = False
                session.pop("lock_ts", None)
                if not session.get("tombstone"):
                    session["last_active_ts"] = time.time()
        finally:
            self.lock.release_write()

    def get_sessions(self):
        self.lock.acquire_read()
        try:
            return dict(self.sessions)
        finally:
            self.lock.release_read()

    def delete_session(self, session_id):
        self.lock.acquire_write()
        try:
            if session_id in self.sessions:
                del self.sessions[session_id]
        finally:
            self.lock.release_write()

    def shutdown(self):
        self.running = False

    def reap_expired(self):
        """Prunes expired idle and stuck locked sessions. Returns pruned IDs.

        Idle sessions expire `self.ttl` seconds after their last lock release
        (or creation if never locked). Locked sessions (`active` or
        `configuring`) stay alive up to `self.max_active_ttl` seconds from
        `lock_ts`, then expire with a warning so a stuck RPC cannot hold disk.

        Candidates become `tombstone`, `expired`, and `reaping` under the write
        lock before disk cleanup, which blocks concurrent RPCs and overlapping
        reaper passes. If cleanup fails, `reaping` clears so the next pass
        retries immediately while `tombstone` and `expired` stay set. Failures
        log a warning, not an error, because the release gate rolls back on
        ERROR or a traceback.
        """
        now = time.time()
        to_delete = []
        forced_active = []
        self.lock.acquire_write()
        try:
            for sid, s in self.sessions.items():
                if s.get("reaping"):
                    continue
                if not s.get("expired"):
                    if s.get("active") or s.get("configuring"):
                        lock_ts = s.get("lock_ts", s["create_ts"])
                        held_for = now - lock_ts
                        if held_for <= self.max_active_ttl:
                            continue
                        forced_active.append((sid, held_for))
                    else:
                        last_active = s.get("last_active_ts", s["create_ts"])
                        if now - last_active <= self.ttl:
                            continue
                # Claim under the write lock before running disk I/O.
                s["tombstone"] = True
                s["expired"] = True
                s["reaping"] = True
                to_delete.append(sid)
        finally:
            self.lock.release_write()

        for sid, held_for in forced_active:
            logging.warning(
                f"Force-reaping locked session {sid} after {held_for:.0f}s "
                f"(max_active_ttl={self.max_active_ttl}s)."
            )

        pruned = []
        for sid in to_delete:
            logging.info(f"Delete session {sid}.")
            pruned_ok = False
            try:
                self.prune_resource_files(sid)
                pruned_ok = True
            except OSError as e:
                logging.warning(f"Could not prune session {sid}: {e}")
            finally:
                if pruned_ok:
                    self.delete_session(sid)
                    pruned.append(sid)
                else:
                    self.lock.acquire_write()
                    try:
                        session = self.sessions.get(sid)
                        if session is not None:
                            # Keep tombstone=True so callers skip partial dirs.
                            session.pop("reaping", None)
                    finally:
                        self.lock.release_write()
        return pruned

    def reaper(self):
        while self.running:
            self.reap_expired()
            time.sleep(10)
