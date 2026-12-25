"""Path checks for file names that come from a dataset or a client."""

import errno
import os
import pathlib
import stat
from typing import Optional


class SessionPathConfinementError(ValueError):
    """Raised when a path fails session-directory confinement checks."""


class SessionConfinementContextError(RuntimeError):
    """Raised when server mode lacks a bound session directory."""


class ConfinedFileTooLargeError(ValueError):
    """Raised when a confined file exceeds the allowed byte limit."""


CONFINEMENT_ERRORS = (
    SessionPathConfinementError,
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
)


_CONFINEMENT_ERRNOS = frozenset(
    code
    for code in (
        errno.ELOOP,
        errno.ENOTDIR,
        errno.ENXIO,
        getattr(errno, "EMLINK", None),
    )
    if code is not None
)


def _is_within(parent: str, child: str) -> bool:
    try:
        return os.path.commonpath([parent, child]) == parent
    except ValueError:
        return False


def validate_session_dir(session_dir: object) -> str:
    """Returns the normalized absolute `session_dir` path.

    Raises SessionPathConfinementError if `session_dir` is not a non-empty
    filesystem-encodable string, contains NUL bytes, starts with `//`, or
    resolves to the filesystem root.
    """
    if (
        not isinstance(session_dir, str)
        or not session_dir.strip()
        or "\x00" in session_dir
        or session_dir.startswith("//")
    ):
        raise SessionPathConfinementError(
            f"Invalid session directory: {session_dir!r}"
        )
    try:
        os.fsencode(session_dir)
    except UnicodeEncodeError as e:
        raise SessionPathConfinementError(
            f"Invalid session directory: {session_dir!r}"
        ) from e
    norm_base = os.path.normpath(os.path.abspath(session_dir))
    if norm_base == os.path.dirname(norm_base):
        raise SessionPathConfinementError(
            f"Invalid session directory: {session_dir!r}"
        )
    return norm_base


def _dir_open_flags() -> int:
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        flags |= os.O_CLOEXEC
    return flags


def _open_confined(
    target: str,
    flags: int,
    orig_path: object,
    *,
    dir_fd: Optional[int] = None,
) -> int:
    try:
        if dir_fd is None:
            return os.open(target, flags)
        return os.open(target, flags, dir_fd=dir_fd)
    except OSError as e:
        if e.errno in _CONFINEMENT_ERRNOS:
            raise SessionPathConfinementError(
                f"Path failed confinement check: {orig_path!r}"
            ) from e
        raise


def safe_session_path(
    session_dir: str,
    path: object,
    *,
    allow_directory: bool = False,
) -> str:
    """Returns the canonical path if it stays strictly inside `session_dir`.

    Allows symlinks above `session_dir`, and allows nonexistent paths strictly
    inside `session_dir` (including when `session_dir` does not exist yet).
    Normalizes `.` segments away.

    Raises SessionPathConfinementError (a ValueError subclass) if `session_dir`
    or `path` is invalid, `path` is not absolute, starts with `//`, contains
    `..` segments, ends with a trailing separator when `allow_directory` is
    False, `session_dir` is a symlink or non-directory, any segment inside
    `session_dir` is a symlink, `path` resolves outside or equal to
    `session_dir`, or an existing target is not a regular file (or a directory
    when `allow_directory` is True).
    """
    norm_base = validate_session_dir(session_dir)
    if (
        not isinstance(path, str)
        or not path.strip()
        or "\x00" in path
    ):
        raise SessionPathConfinementError(f"Invalid path: {path!r}")
    try:
        os.fsencode(path)
    except UnicodeEncodeError as e:
        raise SessionPathConfinementError(f"Invalid path: {path!r}") from e
    if not os.path.isabs(path) or path.startswith("//"):
        raise SessionPathConfinementError(
            f"Path must be inside session directory: {path!r}"
        )
    has_trailing_sep = path.endswith(("/", os.sep))
    if has_trailing_sep and not allow_directory:
        raise SessionPathConfinementError(
            f"Path must not end with a directory separator: {path!r}"
        )
    if ".." in pathlib.PurePath(path).parts:
        raise SessionPathConfinementError(
            f"Path must not contain '..': {path!r}"
        )

    try:
        base_st = os.lstat(norm_base)
    except FileNotFoundError:
        base_st = None
    except OSError as e:
        raise SessionPathConfinementError(
            f"Invalid session directory: {session_dir!r}"
        ) from e
    if base_st is not None:
        if stat.S_ISLNK(base_st.st_mode):
            raise SessionPathConfinementError(
                f"Session directory must not be a symlink: {session_dir!r}"
            )
        if not stat.S_ISDIR(base_st.st_mode):
            raise SessionPathConfinementError(
                f"Session directory must be a directory: {session_dir!r}"
            )

    real_base = os.path.realpath(norm_base)
    norm_path = os.path.normpath(path)
    if _is_within(norm_base, norm_path):
        rel = os.path.relpath(norm_path, norm_base)
    elif _is_within(real_base, norm_path):
        rel = os.path.relpath(norm_path, real_base)
    else:
        raise SessionPathConfinementError(
            f"Path escapes session directory: {path!r}"
        )
    if rel in (".", "") or ".." in pathlib.PurePath(rel).parts:
        raise SessionPathConfinementError(
            f"Path escapes session directory: {path!r}"
        )

    current = real_base
    for part in pathlib.PurePath(rel).parts:
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise SessionPathConfinementError(
                f"Path must not traverse a symlink: {path!r}"
            )

    real_path = os.path.realpath(current)
    if real_path == real_base or not _is_within(real_base, real_path):
        raise SessionPathConfinementError(
            f"Path escapes session directory: {path!r}"
        )

    try:
        st = os.lstat(real_path)
    except FileNotFoundError:
        return real_path
    except OSError as e:
        raise SessionPathConfinementError(
            f"Path failed confinement check: {path!r}"
        ) from e

    if stat.S_ISLNK(st.st_mode):
        raise SessionPathConfinementError(
            f"Path must not traverse a symlink: {path!r}"
        )
    if stat.S_ISDIR(st.st_mode):
        if not allow_directory:
            raise SessionPathConfinementError(
                f"Path must be a regular file: {path!r}"
            )
        return real_path
    if not stat.S_ISREG(st.st_mode):
        raise SessionPathConfinementError(
            f"Path must be a regular file: {path!r}"
        )
    if has_trailing_sep:
        raise SessionPathConfinementError(
            f"Path must be a directory: {path!r}"
        )
    return real_path


def _resolve_confined_parts(
    base_dir: str, path: object
) -> tuple[str, list[str]]:
    canonical = safe_session_path(base_dir, path, allow_directory=True)
    norm_base = validate_session_dir(base_dir)
    real_base = os.path.realpath(norm_base)
    if canonical == real_base or not _is_within(real_base, canonical):
        raise SessionPathConfinementError(
            f"Path escapes session directory: {path!r}"
        )
    rel = os.path.relpath(canonical, real_base)
    parts = rel.split(os.sep)
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise SessionPathConfinementError(
            f"Path is not a valid child of session directory: {path!r}"
        )
    return norm_base, parts


def _walk_confined_dirs(
    norm_base: str, segments: list[str], orig_path: object
) -> int:
    dir_flags = _dir_open_flags()
    dir_fd = _open_confined(norm_base, dir_flags, orig_path)
    try:
        for segment in segments:
            next_fd = _open_confined(
                segment, dir_flags, orig_path, dir_fd=dir_fd
            )
            old_fd = dir_fd
            dir_fd = next_fd
            os.close(old_fd)
        return dir_fd
    except BaseException:
        os.close(dir_fd)
        raise


def open_confined_dir(base_dir: str, path: object) -> int:
    """Opens a directory strictly inside `base_dir` without following symlinks.

    Validates `path` via `safe_session_path(base_dir, path,
    allow_directory=True)`, opens `base_dir` (using its normalized path with
    `O_NOFOLLOW` so a symlinked `base_dir` is rejected while symlinks above it
    remain allowed), and walks every child segment including the leaf with
    `dir_fd`, `O_DIRECTORY`, and `O_NOFOLLOW`.

    Returns the open directory file descriptor; the caller is responsible for
    closing it.

    Raises:
        SessionPathConfinementError: If `path` fails confinement, traverses a
            symlink (`ELOOP`), hits a non-directory (`ENOTDIR`), or hits a
            socket (`ENXIO`).
        FileNotFoundError: If `base_dir` or any segment does not exist.
    """
    norm_base, parts = _resolve_confined_parts(base_dir, path)
    return _walk_confined_dirs(norm_base, parts, path)


def read_confined_text(
    base_dir: str,
    path: object,
    *,
    max_bytes: int,
    reject_hardlinks: bool = True,
) -> str:
    """Reads a UTF-8 file strictly inside `base_dir` without following symlinks.

    Validates `path` via `safe_session_path`, then opens `base_dir` (using its
    normalized path with `O_NOFOLLOW` so a symlinked `base_dir` is rejected
    while symlinks above it remain allowed) and traverses every child segment
    with `dir_fd`, `O_DIRECTORY`, and `O_NOFOLLOW`. Reads at most
    `max_bytes + 1` bytes so files reporting `st_size == 0` cannot bypass the
    size cap.

    Raises:
        ValueError: If `max_bytes` is negative or not an int.
        SessionPathConfinementError: If `path` fails confinement, ends with a
            trailing separator, traverses a symlink or non-directory, resolves
            to a non-regular non-directory file (such as a FIFO), or is a hard
            link (`st_nlink > 1`) when `reject_hardlinks` is True.
        FileNotFoundError: If `base_dir` or `path` does not exist.
        IsADirectoryError: If `path` is a real directory strictly inside
            `base_dir`.
        ConfinedFileTooLargeError: If the file contains more than `max_bytes`
            bytes.
        UnicodeDecodeError: If the file is not valid UTF-8.
    """
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 0:
        raise ValueError(f"max_bytes must be a non-negative int: {max_bytes!r}")
    if isinstance(path, str) and path.endswith(("/", os.sep)):
        raise SessionPathConfinementError(
            f"Path must not end with a directory separator: {path!r}"
        )

    norm_base, parts = _resolve_confined_parts(base_dir, path)
    file_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    if hasattr(os, "O_CLOEXEC"):
        file_flags |= os.O_CLOEXEC
    if hasattr(os, "O_NOCTTY"):
        file_flags |= os.O_NOCTTY

    dir_fd = _walk_confined_dirs(norm_base, parts[:-1], path)
    try:

        fd = _open_confined(parts[-1], file_flags, path, dir_fd=dir_fd)
        try:
            st = os.fstat(fd)
            if stat.S_ISDIR(st.st_mode):
                raise IsADirectoryError(
                    errno.EISDIR, os.strerror(errno.EISDIR), str(path)
                )
            if not stat.S_ISREG(st.st_mode):
                raise SessionPathConfinementError(
                    f"Path must be a regular file: {path!r}"
                )
            if reject_hardlinks and st.st_nlink > 1:
                raise SessionPathConfinementError(
                    f"Path must not be a hard link: {path!r}"
                )
            if hasattr(os, "set_blocking"):
                os.set_blocking(fd, True)
            with os.fdopen(fd, "rb") as f:
                fd = -1
                raw = f.read(max_bytes + 1)
        finally:
            if fd != -1:
                os.close(fd)
    finally:
        os.close(dir_fd)

    if len(raw) > max_bytes:
        raise ConfinedFileTooLargeError(f"File exceeds {max_bytes} bytes")
    return raw.decode("utf-8")


def contained_path(base: str, name: str) -> str:
    """Returns the resolved path of base/name.

    Raises ValueError if the path is outside base. realpath resolves "../"
    and symlinks before the containment check. The result is the resolved
    path, so a caller cannot make a directory outside base with a name such
    as "sub/../../other/../base/a.txt".
    """
    if (
        not isinstance(name, str)
        or not name
        or "\x00" in name
        or os.path.isabs(name)
    ):
        raise ValueError(f"Invalid file name: {name!r}")
    real_base = os.path.realpath(base)
    real_path = os.path.realpath(os.path.join(real_base, name))
    if (
        real_path == real_base
        or os.path.commonpath([real_base, real_path]) != real_base
    ):
        raise ValueError(f"File name is outside {base!r}: {name!r}")
    return real_path
