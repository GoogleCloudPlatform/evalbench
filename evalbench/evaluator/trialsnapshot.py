"""Resets the directories that the trials of an agent eval share."""

import errno
import logging
import os
import shutil
import stat
import tempfile
from typing import FrozenSet, Iterable, List, NamedTuple, Optional

# Top-level entries of the sandbox home that the reset leaves alone: download
# caches and installed binaries. They are large, every trial needs them, and
# no scenario writes its results there.
HOME_SKIP = frozenset({".npm", ".cache", ".local"})


class _SavedDir(NamedTuple):
    path: str
    # The copy of the directory. None if the directory did not exist.
    copy: Optional[str]
    # Top-level entries that the reset leaves alone.
    skip: FrozenSet[str]


class TrialSnapshot:
    """Puts the sandbox home and the work dirs back to their first-trial state.

    All trials of a job share one sandbox home, and all trials of a scenario
    share its work_dir. `save` copies these directories before the first
    trial. `restore` puts the copies back before each later trial, so a trial
    does not see the files of an earlier one. `remove` deletes the copies.
    `keep` keeps them after a failed `restore`.

    The copies can hold credentials. They are in a directory next to the
    sandbox home that only the current user can open. Its name has the
    process ID of the job, so `save` can delete a copy that a killed job
    left there.
    """

    def __init__(self, fake_home: Optional[str], work_dirs: Iterable[str]):
        self._fake_home = os.path.abspath(fake_home) if fake_home else None
        self._work_dirs = sorted({os.path.abspath(d) for d in work_dirs if d})
        self._root: Optional[str] = None  # The directory of the copies.
        self._saved: List[_SavedDir] = []

    def save(self) -> None:
        """Copies the sandbox home and the work dirs."""
        targets = []
        prefix, parent = "evalbench_trial_base_", None
        if self._fake_home:
            fake_home = _resolve_parent(self._fake_home)
            targets.append((fake_home, HOME_SKIP))
            # The name starts with the name of the home, so a copy that a
            # killed job left behind is easy to find next to it.
            prefix = os.path.basename(fake_home) + "_trial_base_"
            parent = os.path.dirname(fake_home)
        work_dirs = sorted({_resolve_parent(d) for d in self._work_dirs})
        targets += [(work_dir, frozenset()) for work_dir in work_dirs]
        if not targets:
            return
        for path, _ in targets:
            _reject_symlink_ancestors(path)
            _reject_symlink(path, "save")
        if parent is not None:
            _remove_leftover_copies(parent, prefix)
        else:
            parent = os.path.realpath(tempfile.gettempdir())

        # mkdtemp makes a directory that only the current user can open.
        self._root = tempfile.mkdtemp(
            prefix=f"{prefix}{os.getpid()}_", dir=parent)
        try:
            for index, (path, skip) in enumerate(targets):
                _reject_symlink_ancestors(path)
                _reject_symlink(path, "save")
                copy = None
                if os.path.isdir(path):
                    copy = os.path.join(self._root, str(index))
                    _copy_tree(path, copy, skip)
                self._saved.append(_SavedDir(path, copy, skip))
        except BaseException:
            # Do not leave a partial copy of the credentials behind.
            self.remove()
            raise
        logging.info(
            "Saved %d directories for the reset between trials in %s.",
            len(self._saved), self._root)

    def restore(self) -> None:
        """Puts every directory back to its state at `save`.

        Raises FileNotFoundError, and resets nothing, if a copy is gone.
        Raises OSError, and resets nothing, if an ancestor or snapshot copy is
        a symlink.
        """
        for saved in self._saved:
            _reject_symlink_ancestors(saved.path)
            if saved.copy is not None:
                _reject_symlink_ancestors(saved.copy)
                _reject_symlink(saved.copy, "restore from")
                if not os.path.isdir(saved.copy):
                    raise FileNotFoundError(
                        f"The copy of {saved.path} for the reset between "
                        f"trials is gone from {saved.copy}. Nothing was "
                        f"reset.")
        for saved in self._saved:
            _reject_symlink_ancestors(saved.path)
            if (
                saved.copy is None
                or os.path.islink(saved.path)
                or not os.path.isdir(saved.path)
            ):
                # The directory did not exist at `save`, or a trial put
                # something else (including a symlink) in its place.
                if os.path.lexists(saved.path):
                    _remove(saved.path)
            else:
                for entry in os.scandir(saved.path):
                    if entry.name not in saved.skip or entry.is_symlink():
                        _remove(entry.path)
            if saved.copy is not None:
                _copy_tree(saved.copy, saved.path, saved.skip)
        logging.info("Reset %d directories before the trial.", len(self._saved))

    def remove(self) -> None:
        """Deletes the copies."""
        if self._root is None:
            return
        try:
            _reject_symlink_ancestors(self._root)
            _remove(self._root)
        except OSError as e:
            logging.warning(
                "Could not delete the trial snapshot at %s: %s", self._root, e)
        self._root = None
        self._saved = []

    def keep(self) -> Optional[str]:
        """Keeps the copies after a failed `restore`, and returns their path.

        A `restore` that fails half way leaves a directory with a part of its
        files. The copies are then the only full version. They get a new
        name, so the next job does not delete them as a leftover. Returns
        None if the copies are gone.
        """
        if (
            self._root is None
            or os.path.islink(self._root)
            or not os.path.isdir(self._root)
        ):
            return None
        try:
            _reject_symlink_ancestors(self._root)
        except OSError:
            return None
        kept = os.path.join(
            os.path.dirname(self._root),
            os.path.basename(self._root).replace(
                "_trial_base_", "_failed_reset_", 1))
        try:
            os.rename(self._root, kept)
        except OSError:
            # The copies stay under the old name until the next job starts.
            kept = self._root
        self._root = None
        self._saved = []
        return kept


def _is_running(pid: int) -> bool:
    """Returns True if a process with this ID exists."""
    try:
        os.kill(pid, 0)  # Signal 0 checks the process and sends nothing.
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists and belongs to another user.
        pass
    return True


def _remove_leftover_copies(parent: str, prefix: str) -> None:
    """Deletes the copies that a killed job left next to the sandbox home.

    The name of a copy has the process ID of its job after the prefix. The
    copy stays if that process still runs, or if another process got its ID.
    """
    for entry in os.scandir(parent):
        if not entry.name.startswith(prefix) or entry.is_symlink():
            continue
        owner = entry.name[len(prefix):].split("_")[0]
        if not owner.isdigit():
            # The name has no process ID, so the owner is not known.
            continue
        if _is_running(int(owner)):
            logging.warning(
                "Another job (process %s) has a trial snapshot of this "
                "sandbox home at %s. The reset of one job deletes the files "
                "of the other.", owner, entry.path)
            continue
        try:
            _remove(entry.path)
            logging.warning(
                "Deleted the trial snapshot that an earlier job left at %s.",
                entry.path)
        except OSError as e:
            logging.warning(
                "Could not delete the trial snapshot at %s: %s", entry.path, e)


def check_resettable(
    scenario_id: str, work_dir: str, protected: Iterable[str]
) -> None:
    """Raises ValueError if a reset of work_dir would delete a protected directory.

    A reset deletes everything in the scenario's work_dir, so work_dir must
    not be a protected directory or contain one.
    """
    real_work_dir = os.path.realpath(work_dir)
    for directory in protected:
        real_directory = os.path.realpath(directory)
        if os.path.commonpath([real_work_dir, real_directory]) == real_work_dir:
            raise ValueError(
                f"work_dir {work_dir} of scenario {scenario_id} cannot be "
                f"reset between trials, because it is or contains "
                f"{directory}. Use a sub-directory as the work_dir, or set "
                f"num_trials: 1 on the scenario.")


def _resolve_parent(path: str) -> str:
    """Resolves symlinks in the parent directory, keeping the leaf intact.

    Allows pre-existing OS symlinks (such as /var and /tmp on macOS) and
    symlinked workspaces configured before `save()`, while leaving the leaf
    unchanged so `_reject_symlink` still rejects a symlinked target itself.
    """
    clean = os.path.abspath(path)
    parent, name = os.path.split(clean)
    if not name:
        return clean
    return os.path.join(os.path.realpath(parent), name)


def _reject_symlink(path: str, action: str) -> None:
    """Raises OSError if `path` itself is a symlink."""
    clean = path.rstrip(os.sep) or os.sep
    if os.path.islink(clean):
        raise OSError(
            errno.ELOOP,
            f"Refusing to {action} symlink {path}.",
            path,
        )


def _reject_symlink_ancestors(path: str) -> None:
    """Raises OSError if any ancestor component of `path` is a symlink."""
    parent = os.path.dirname(os.path.abspath(path))
    while True:
        if os.path.islink(parent):
            raise OSError(
                errno.ELOOP,
                f"Refusing to access {path}: ancestor {parent} is a symlink.",
                parent,
            )
        next_parent = os.path.dirname(parent)
        if next_parent == parent:
            return
        parent = next_parent


def _copy_tree(
    source: str, target: str, skip: FrozenSet[str] = frozenset()
) -> None:
    """Copies a directory tree. Leaves out the top-level entries in `skip`.

    Unlike shutil.copytree, this leaves out sockets, pipes, and devices
    instead of raising an error. Links stay links.
    """
    _reject_symlink(source, "copy from")
    _reject_symlink(target, "copy into")
    os.makedirs(target, exist_ok=True)
    for entry in os.scandir(source):
        if entry.name in skip:
            continue
        copy = os.path.join(target, entry.name)
        if entry.is_symlink():
            _reject_symlink(copy, "copy into")
            os.symlink(os.readlink(entry.path), copy)
        elif entry.is_dir(follow_symlinks=False):
            _copy_tree(entry.path, copy)
        elif entry.is_file(follow_symlinks=False):
            _reject_symlink(copy, "copy into")
            shutil.copy2(entry.path, copy)
    # Last, because a read-only mode would block the copy of the entries.
    shutil.copystat(source, target)


def _remove(path: str) -> None:
    """Deletes a file, a link, or a directory tree. Does not follow links.

    Unlike shutil.rmtree, this also deletes read-only directories.
    """
    path = path.rstrip(os.sep) or os.sep
    st = os.lstat(path)
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(path)
        return
    # A read-only directory blocks the delete of its entries.
    os.chmod(path, stat.S_IRWXU)
    for entry in os.scandir(path):
        _remove(entry.path)
    os.rmdir(path)
