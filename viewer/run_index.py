"""Cached listing of run directories under the results mount.

The mount is GCS FUSE holding tens of thousands of run directories, so
os.listdir + os.path.isdir costs a stat round trip per entry. os.scandir
carries the entry type through from the listing and avoids them; the TTL
collapses the repeated walks the render path makes.
"""

import logging
import os
import stat
import threading
import time

CACHE_TTL_SECONDS = float(os.environ.get("RUN_DIRS_CACHE_TTL", "60"))

_lock = threading.Lock()
_cache = {"path": None, "dirs": [], "at": 0.0}


def _fresh_listing(results_dir):
    # Callers must not mutate the cached list. Refresh replaces it as a whole.
    with _lock:
        if (
            _cache["path"] == results_dir
            and time.monotonic() - _cache["at"] < CACHE_TTL_SECONDS
        ):
            return _cache["dirs"]
    return None


def _scan(results_dir):
    now = time.monotonic()
    dirs = []
    complete = True
    with os.scandir(results_dir) as entries:
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    dirs.append(entry.name)
            except OSError:
                # A partial listing is useful for browsing but not for a total.
                complete = False

    if complete:
        with _lock:
            _cache.update({"path": results_dir, "dirs": dirs, "at": now})
    return dirs, complete


def cached_run_count(results_dir) -> int | None:
    """Return a recent run count without scanning or copying the listing."""
    dirs = _fresh_listing(results_dir)
    return len(dirs) if dirs is not None else None


def refresh_run_count(results_dir) -> int | None:
    """Count runs now, even if caching is disabled. Return None on failure."""
    try:
        dirs, complete = _scan(results_dir)
    except OSError:
        logging.exception("Failed to count run directories in %s", results_dir)
        return None
    return len(dirs) if complete else None


def list_run_directories(results_dir, force=False):
    """Return the names of run directories directly under results_dir.

    Cached for CACHE_TTL_SECONDS. On a failed refresh a previous listing for the
    same path is returned rather than an empty one, so a transient FUSE error
    does not blank the dashboard.
    """
    if not force:
        dirs = _fresh_listing(results_dir)
        if dirs is not None:
            return list(dirs)

    try:
        dirs, _ = _scan(results_dir)
        return list(dirs)
    except FileNotFoundError:
        return []
    except OSError:
        logging.exception("Failed to list run directories in %s", results_dir)
        with _lock:
            if _cache["path"] == results_dir:
                return list(_cache["dirs"])
        return []


def _is_run_name(name):
    return (
        isinstance(name, str)
        and name not in ("", ".", "..")
        and "\x00" not in name
        and os.path.basename(name) == name
    )


def is_run_directory(results_dir, name):
    """Check a direct job link without listing the mount or following a symlink."""
    if not _is_run_name(name):
        return False
    try:
        return stat.S_ISDIR(os.lstat(os.path.join(results_dir, name)).st_mode)
    except (OSError, ValueError):
        return False


def resolve_run_dir(results_dir, name):
    """Return the path of run directory `name` in results_dir, or None.

    `name` comes from the browser (a query parameter or the Mesop state), so
    it is untrusted. It must be one path component, and the directory must be
    inside results_dir after symlinks are resolved.
    """
    if not _is_run_name(name):
        return None
    root = os.path.realpath(results_dir)
    real_path = os.path.realpath(os.path.join(root, name))
    try:
        if real_path == root or os.path.commonpath([root, real_path]) != root:
            return None
    except ValueError:
        return None
    return os.path.join(results_dir, name)


def invalidate():
    """Drop the cached listing so the next call re-walks the mount."""
    with _lock:
        _cache.update({"path": None, "dirs": [], "at": 0.0})
