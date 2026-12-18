"""Path checks and confined file readers for dataset and client paths."""

import errno
import os
import pathlib
import stat


# Matches _MAX_GRPC_RECEIVE_MESSAGE_BYTES in eval_server.py (32 MiB).
DEFAULT_MAX_CONFINED_READ_BYTES = 32 * 1024 * 1024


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


def _is_within(base: str, candidate: str) -> bool:
    """Returns True if `candidate` equals `base` or lies inside `base`."""
    try:
        return os.path.commonpath([base, candidate]) == base
    except ValueError:
        return False


def _split_session_path(
    session_dir: str,
    path: object,
    *,
    allow_root: bool = False,
) -> tuple[str, str, tuple[str, ...]]:
    """Validates `path` against `session_dir` and splits its relative parts.

    Rejects non-strings, blank strings, NUL bytes, leading `//`, relative
    paths, `..` segments, a symlinked `session_dir`, and paths outside
    `session_dir`. Accepts internal `//` (for example `google3//tmp/...`)
    because `os.path.normpath` collapses internal repeated slashes safely.
    """
    if (
        not isinstance(session_dir, str)
        or not session_dir.strip()
        or "\x00" in session_dir
        or session_dir.startswith("//")
    ):
        raise ValueError(f"Invalid session directory: {session_dir!r}")
    if (
        not isinstance(path, str)
        or not path.strip()
        or "\x00" in path
    ):
        raise ValueError(f"Invalid session path: {path!r}")
    if path.startswith("//"):
        raise ValueError(f"Session path must not start with '//': {path!r}")
    if not os.path.isabs(path):
        raise ValueError(
            f"Path must be inside session directory: {path!r}"
        )
    if ".." in pathlib.PurePath(path).parts:
        raise ValueError(f"Path must not contain '..': {path!r}")

    norm_base = os.path.normpath(os.path.abspath(session_dir))
    if norm_base == os.path.dirname(norm_base):
        raise ValueError(
            f"Session directory must not be filesystem root: {session_dir!r}"
        )
    if os.path.islink(norm_base):
        raise ValueError(
            f"Session directory must not be a symlink: {session_dir!r}"
        )
    if os.path.lexists(norm_base) and not os.path.isdir(norm_base):
        raise ValueError(
            f"Session directory is not a directory: {session_dir!r}"
        )

    real_base = os.path.realpath(norm_base)
    norm_path = os.path.normpath(path)
    if _is_within(norm_base, norm_path):
        rel = os.path.relpath(norm_path, norm_base)
    elif _is_within(real_base, norm_path):
        rel = os.path.relpath(norm_path, real_base)
    else:
        raise ValueError(f"Path escapes session directory: {path!r}")

    if rel in (".", ""):
        if not allow_root:
            raise ValueError(f"Path escapes session directory: {path!r}")
        return norm_base, real_base, ()

    parts = pathlib.PurePath(rel).parts
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Path escapes session directory: {path!r}")
    return norm_base, real_base, parts


def safe_session_path(
    session_dir: str,
    path: object,
    *,
    allow_missing: bool = True,
    expect_dir: bool = False,
    allow_root: bool = False,
) -> str:
    """Returns the canonical path if `path` stays confined inside `session_dir`.

    Raises:
        ValueError: If `path` is not a non-empty string, starts with `//`,
            contains NUL bytes or `..` segments, lies outside `session_dir`,
            traverses or targets a symlink, or (when present on disk) does not
            match the expected file type (`S_ISREG` with `st_nlink == 1`, or
            `S_ISDIR` when `expect_dir` is True).
        FileNotFoundError: If `allow_missing` is False and the path does not
            exist.
    """
    _, real_base, parts = _split_session_path(
        session_dir, path, allow_root=allow_root
    )
    current = real_base
    for i, part in enumerate(parts):
        current = os.path.join(current, part)
        if os.path.islink(current):
            raise ValueError(f"Path must not traverse a symlink: {path!r}")
        is_last = i == len(parts) - 1
        if not is_last and os.path.lexists(current) and not os.path.isdir(current):
            raise ValueError(f"Path parent is not a directory: {path!r}")

    real_path = os.path.realpath(current)
    if not _is_within(real_base, real_path) or (
        not allow_root and real_path == real_base
    ):
        raise ValueError(f"Path escapes session directory: {path!r}")

    if not os.path.lexists(real_path):
        if not allow_missing:
            raise FileNotFoundError(
                errno.ENOENT, os.strerror(errno.ENOENT), real_path
            )
        return real_path

    st = os.lstat(real_path)
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"Path must not be a symlink: {path!r}")
    if expect_dir:
        if not stat.S_ISDIR(st.st_mode):
            raise ValueError(f"Path must be a directory: {path!r}")
    else:
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Path must be a regular file: {path!r}")
        if st.st_nlink != 1:
            raise ValueError(f"Hard-linked file is not allowed: {path!r}")
    return real_path


def _is_symlink_at(name: str, dir_fd: int) -> bool:
    """Returns True if `name` inside `dir_fd` is a symlink."""
    try:
        return stat.S_ISLNK(
            os.stat(name, dir_fd=dir_fd, follow_symlinks=False).st_mode
        )
    except OSError:
        return False


def read_confined_text(
    session_dir: str,
    path: object,
    *,
    max_bytes: int = DEFAULT_MAX_CONFINED_READ_BYTES,
    encoding: str = "utf-8",
) -> str:
    """Reads a text file confined inside `session_dir` without following symlinks.

    Walks each path segment beneath `session_dir` with `dir_fd` and
    `O_RDONLY | O_DIRECTORY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`, then opens
    the leaf file with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC`.
    Rejects symlinks, non-regular files (directories, FIFOs, sockets, devices),
    hard links (`st_nlink != 1`), files exceeding `max_bytes`, and decode errors.

    Raises:
        ValueError: If `path` escapes `session_dir`, traverses a symlink, is
            not a single-link regular file, exceeds `max_bytes`, or cannot be
            decoded with `encoding`.
        FileNotFoundError: If `session_dir` or the target file does not exist.
        OSError: For other OS-level open or read errors.
    """
    if (
        not isinstance(max_bytes, int)
        or isinstance(max_bytes, bool)
        or max_bytes <= 0
    ):
        raise ValueError(
            f"max_bytes must be a positive int, got {max_bytes!r}"
        )

    norm_base, _, parts = _split_session_path(
        session_dir, path, allow_root=False
    )

    no_follow = getattr(os, "O_NOFOLLOW", 0)
    non_block = getattr(os, "O_NONBLOCK", 0)
    cloexec = getattr(os, "O_CLOEXEC", 0)
    dir_flag = getattr(os, "O_DIRECTORY", 0)
    binary_flag = getattr(os, "O_BINARY", 0)
    dir_flags = os.O_RDONLY | dir_flag | no_follow | non_block | cloexec
    file_flags = os.O_RDONLY | no_follow | non_block | cloexec | binary_flag

    if os.open in os.supports_dir_fd:
        try:
            cur_fd = os.open(norm_base, dir_flags)
        except OSError as e:
            if e.errno == errno.ELOOP or (
                e.errno == errno.ENOTDIR and os.path.islink(norm_base)
            ):
                raise ValueError(
                    f"Session directory must not be a symlink: {session_dir!r}"
                ) from e
            raise
        try:
            for part in parts[:-1]:
                try:
                    next_fd = os.open(part, dir_flags, dir_fd=cur_fd)
                except OSError as e:
                    if e.errno == errno.ELOOP or (
                        e.errno == errno.ENOTDIR
                        and os.stat in os.supports_dir_fd
                        and _is_symlink_at(part, cur_fd)
                    ):
                        raise ValueError(
                            f"Path must not traverse a symlink: {path!r}"
                        ) from e
                    raise
                old_fd, cur_fd = cur_fd, next_fd
                os.close(old_fd)

            try:
                file_fd = os.open(parts[-1], file_flags, dir_fd=cur_fd)
            except OSError as e:
                if e.errno == errno.ELOOP:
                    raise ValueError(
                        f"Path must not be a symlink: {path!r}"
                    ) from e
                raise
        finally:
            os.close(cur_fd)
    else:
        resolved = safe_session_path(session_dir, path, allow_missing=False)
        try:
            file_fd = os.open(resolved, file_flags)
        except OSError as e:
            if e.errno == errno.ELOOP:
                raise ValueError(
                    f"Path must not be a symlink: {path!r}"
                ) from e
            raise

    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise ValueError(f"Path must be a regular file: {path!r}")
        if st.st_nlink != 1:
            raise ValueError(f"Hard-linked file is not allowed: {path!r}")
        if st.st_size > max_bytes:
            raise ValueError(
                f"File exceeds maximum size of {max_bytes} bytes: {path!r}"
            )
        chunks = []
        total = 0
        limit = max_bytes + 1
        while total < limit:
            chunk = os.read(file_fd, min(65536, limit - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
    finally:
        os.close(file_fd)

    if total > max_bytes:
        raise ValueError(
            f"File exceeds maximum size of {max_bytes} bytes: {path!r}"
        )
    try:
        return b"".join(chunks).decode(encoding)
    except UnicodeDecodeError as e:
        raise ValueError(f"File is not valid {encoding}: {path!r}") from e
