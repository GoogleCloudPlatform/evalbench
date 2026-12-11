import errno
import os
import shutil
import stat
import subprocess
import sys
import tempfile
from unittest.mock import patch

import pytest

from evaluator.trialsnapshot import TrialSnapshot, _copy_tree, check_resettable


@pytest.fixture
def home(tmp_path):
    """A sandbox home with a setup file, a credential, and a cache."""
    home = tmp_path / "fake_home"
    (home / ".gemini").mkdir(parents=True)
    (home / ".gemini" / "settings.json").write_text("setup")
    credential = home / ".config" / "adc.json"
    credential.parent.mkdir()
    credential.write_text("secret")
    credential.chmod(0o600)
    (home / ".npm").mkdir()
    (home / ".npm" / "package.tgz").write_text("cached")
    return home


def _files(directory):
    """Returns the relative path and the content of every file in a directory."""
    files = {}
    for root, _, names in os.walk(directory):
        for name in names:
            path = os.path.join(root, name)
            with open(path) as f:
                files[os.path.relpath(path, directory)] = f.read()
    return files


def _snapshot_dirs(parent):
    """Returns the directories in `parent` that hold a snapshot."""
    return [parent / name for name in os.listdir(parent) if "_trial_base_" in name]


def test_restore_removes_what_a_trial_added(home):
    before = _files(home)
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    (home / "result.sql").write_text("select 1")
    (home / "project" / "models").mkdir(parents=True)
    (home / "project" / "models" / "a.sql").write_text("select 2")
    snapshot.restore()

    assert _files(home) == before


def test_restore_brings_back_changed_and_deleted_files(home):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    (home / ".gemini" / "settings.json").write_text("changed by a trial")
    (home / ".config" / "adc.json").unlink()
    snapshot.restore()

    assert (home / ".gemini" / "settings.json").read_text() == "setup"
    credential = home / ".config" / "adc.json"
    assert credential.read_text() == "secret"
    assert stat.S_IMODE(credential.stat().st_mode) == 0o600


def test_caches_are_not_copied_and_not_reset(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    copied = _files(snapshot_dir)

    (home / ".npm" / "new.tgz").write_text("downloaded by a trial")
    snapshot.restore()

    assert not any("package.tgz" in path for path in copied)
    assert (home / ".npm" / "new.tgz").exists()
    assert (home / ".npm" / "package.tgz").read_text() == "cached"


def test_work_dir_is_restored(home, tmp_path):
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    (work_dir / "starter.sql").write_text("select 1")
    snapshot = TrialSnapshot(str(home), [str(work_dir)])
    snapshot.save()

    (work_dir / "starter.sql").write_text("edited")
    (work_dir / "output.sql").write_text("select 2")
    snapshot.restore()

    assert _files(work_dir) == {"starter.sql": "select 1"}


def test_work_dir_that_did_not_exist_is_removed(home, tmp_path):
    work_dir = tmp_path / "workspace"
    snapshot = TrialSnapshot(str(home), [str(work_dir)])
    snapshot.save()

    work_dir.mkdir()
    (work_dir / "output.sql").write_text("select 2")
    snapshot.restore()

    assert not work_dir.exists()


def test_links_stay_links_and_their_targets_are_not_touched(home, tmp_path):
    outside = tmp_path / "real_skill"
    outside.mkdir()
    (outside / "SKILL.md").write_text("skill")
    (home / "skill").symlink_to(outside)
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    # A trial adds a link of its own.
    (home / "trial_link").symlink_to(outside)
    snapshot.restore()

    assert (home / "skill").is_symlink()
    assert os.readlink(home / "skill") == str(outside)
    assert not (home / "trial_link").exists()
    assert _files(outside) == {"SKILL.md": "skill"}


def test_pipes_are_not_copied(home):
    os.mkfifo(home / "agent.pipe")
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    (home / "agent.pipe").unlink()
    snapshot.restore()

    assert not (home / "agent.pipe").exists()
    assert (home / ".gemini" / "settings.json").read_text() == "setup"


def test_restore_removes_read_only_directories(home):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    cache = home / "go" / "pkg"
    cache.mkdir(parents=True)
    (cache / "module.go").write_text("package a")
    cache.chmod(0o555)
    snapshot.restore()

    assert not (home / "go").exists()


def test_snapshot_is_private_and_next_to_the_home(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    assert snapshot_dir.name.startswith("fake_home_trial_base_")
    assert stat.S_IMODE(snapshot_dir.stat().st_mode) == 0o700

    snapshot.remove()
    assert _snapshot_dirs(tmp_path) == []


def _ended_process_id():
    """Returns the ID of a process that ended."""
    process = subprocess.Popen([sys.executable, "-c", "pass"])
    process.wait()
    return process.pid


def test_save_deletes_the_snapshot_of_a_killed_job(home, tmp_path):
    leftover = tmp_path / f"fake_home_trial_base_{_ended_process_id()}_abc"
    leftover.mkdir()
    (leftover / "adc.json").write_text("secret")
    # The snapshot of another sandbox home in the same directory.
    other = tmp_path / f"fake_home_claude_trial_base_{_ended_process_id()}_abc"
    other.mkdir()

    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    assert not leftover.exists()
    assert other.exists()
    assert len(_snapshot_dirs(tmp_path)) == 2  # The new one and `other`.


def test_save_keeps_the_snapshot_of_a_job_that_still_runs(
        home, tmp_path, caplog):
    # This test process stands in for the other job.
    running = tmp_path / f"fake_home_trial_base_{os.getpid()}_abc"
    running.mkdir()
    (running / "adc.json").write_text("secret")

    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    assert (running / "adc.json").exists()
    assert "The reset of one job deletes the files of the other" in caplog.text


def test_snapshot_name_has_the_process_id(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    assert snapshot_dir.name.startswith(
        f"fake_home_trial_base_{os.getpid()}_")


def test_kept_copies_survive_remove_and_the_next_job(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    kept = snapshot.keep()
    snapshot.remove()
    TrialSnapshot(str(home), []).save()

    assert os.path.basename(kept).startswith("fake_home_failed_reset_")
    assert _files(os.path.join(kept, "0"))[".gemini/settings.json"] == "setup"


def test_keep_returns_none_if_the_copies_are_gone(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    shutil.rmtree(snapshot_dir)

    assert snapshot.keep() is None


def test_restore_after_remove_changes_nothing(home):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    snapshot.remove()

    (home / "result.sql").write_text("select 1")
    snapshot.restore()

    assert (home / "result.sql").exists()
    assert (home / ".gemini" / "settings.json").read_text() == "setup"


def test_restore_without_the_copy_raises_and_deletes_nothing(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    shutil.rmtree(snapshot_dir)

    (home / "result.sql").write_text("select 1")
    with pytest.raises(FileNotFoundError, match="Nothing was reset"):
        snapshot.restore()

    assert (home / "result.sql").exists()
    assert (home / ".gemini" / "settings.json").read_text() == "setup"


def test_failed_save_leaves_no_snapshot(home, tmp_path):
    snapshot = TrialSnapshot(str(home), [])
    with patch("evaluator.trialsnapshot.shutil.copy2", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            snapshot.save()

    assert _snapshot_dirs(tmp_path) == []


def test_work_dirs_are_reset_without_a_sandbox_home(tmp_path):
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    snapshot = TrialSnapshot(None, [str(work_dir)])
    snapshot.save()

    (work_dir / "output.sql").write_text("select 2")
    snapshot.restore()
    snapshot.remove()

    assert os.listdir(work_dir) == []


def test_nothing_to_save_makes_no_snapshot(tmp_path):
    with patch("evaluator.trialsnapshot.tempfile.mkdtemp") as mock_mkdtemp:
        snapshot = TrialSnapshot(None, [])
        snapshot.save()
        snapshot.restore()
        snapshot.remove()

    mock_mkdtemp.assert_not_called()


def test_empty_work_dir_entry_is_ignored(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "keep.txt").write_text("cwd file")
    with patch("evaluator.trialsnapshot.tempfile.mkdtemp") as mock_mkdtemp:
        snapshot = TrialSnapshot(None, [""])
        snapshot.save()
        snapshot.restore()
        snapshot.remove()

    mock_mkdtemp.assert_not_called()
    assert (tmp_path / "keep.txt").read_text() == "cwd file"


def test_check_resettable(tmp_path):
    dataset_dir = tmp_path / "dataset"
    (dataset_dir / "workspaces" / "dbt").mkdir(parents=True)
    protected = [str(dataset_dir)]

    check_resettable("a", str(dataset_dir / "workspaces" / "dbt"), protected)
    check_resettable("a", str(tmp_path / "elsewhere"), protected)
    for unsafe in (dataset_dir, tmp_path, dataset_dir / "workspaces" / ".."):
        with pytest.raises(
            ValueError, match="of scenario a cannot be reset between trials"
        ):
            check_resettable("a", str(unsafe), protected)


def _make_victim_dir(path):
    """Creates a host directory with a file and a 0500 read-only subdir."""
    path.mkdir(parents=True)
    (path / "precious.txt").write_text("keep")
    readonly_sub = path / "readonly_sub"
    readonly_sub.mkdir()
    (readonly_sub / "secret.pem").write_text("private")
    readonly_sub.chmod(0o500)
    return readonly_sub


def test_restore_unlinks_directory_symlink_at_saved_path(home, tmp_path):
    victim = tmp_path / "host_victim"
    readonly_sub = _make_victim_dir(victim)
    try:
        snapshot = TrialSnapshot(str(home), [])
        snapshot.save()

        shutil.rmtree(home)
        home.symlink_to(victim)
        snapshot.restore()

        assert not home.is_symlink()
        assert home.is_dir()
        assert (home / ".gemini" / "settings.json").read_text() == "setup"
        assert (home / ".config" / "adc.json").read_text() == "secret"

        assert (victim / "precious.txt").read_text() == "keep"
        assert (readonly_sub / "secret.pem").read_text() == "private"
        assert stat.S_IMODE(readonly_sub.stat().st_mode) == 0o500
        assert not (victim / ".gemini").exists()
        assert not (victim / ".config").exists()
    finally:
        if readonly_sub.exists():
            readonly_sub.chmod(0o700)


def test_restore_unlinks_trailing_slash_work_dir_symlink(home, tmp_path):
    work_dir = tmp_path / "workspace"
    work_dir.mkdir()
    (work_dir / "starter.sql").write_text("select 1")
    victim = tmp_path / "host_victim"
    readonly_sub = _make_victim_dir(victim)
    try:
        snapshot = TrialSnapshot(str(home), [f"{work_dir}{os.sep}"])
        snapshot.save()

        shutil.rmtree(work_dir)
        work_dir.symlink_to(victim)
        snapshot.restore()

        assert not work_dir.is_symlink()
        assert work_dir.is_dir()
        assert _files(work_dir) == {"starter.sql": "select 1"}
        assert (victim / "precious.txt").read_text() == "keep"
        assert stat.S_IMODE(readonly_sub.stat().st_mode) == 0o500
        assert not (victim / "starter.sql").exists()
    finally:
        if readonly_sub.exists():
            readonly_sub.chmod(0o700)


def test_restore_unlinks_file_and_dangling_symlinks_at_saved_path(
        home, tmp_path):
    victim_file = tmp_path / "victim.txt"
    victim_file.write_text("do not delete")

    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()

    shutil.rmtree(home)
    home.symlink_to(victim_file)
    snapshot.restore()
    assert not home.is_symlink()
    assert (home / ".gemini" / "settings.json").read_text() == "setup"
    assert victim_file.read_text() == "do not delete"

    shutil.rmtree(home)
    home.symlink_to(tmp_path / "nonexistent_target")
    snapshot.restore()
    assert not home.is_symlink()
    assert (home / ".gemini" / "settings.json").read_text() == "setup"


def test_restore_refuses_symlink_ancestor_and_resets_nothing(home, tmp_path):
    work_parent = tmp_path / "session_sub"
    work_dir = work_parent / "work"
    work_dir.mkdir(parents=True)
    (work_dir / "starter.sql").write_text("select 1")

    victim_parent = tmp_path / "victim_parent"
    victim_work = victim_parent / "work"
    readonly_sub = _make_victim_dir(victim_work)
    try:
        snapshot = TrialSnapshot(str(home), [str(work_dir)])
        snapshot.save()

        (home / "trial_file.txt").write_text("from trial")
        shutil.rmtree(work_parent)
        work_parent.symlink_to(victim_parent)

        with pytest.raises(OSError) as exc_info:
            snapshot.restore()
        assert exc_info.value.errno == errno.ELOOP

        # Nothing was reset, and the victim directory stays intact.
        assert (home / "trial_file.txt").exists()
        assert (victim_work / "precious.txt").read_text() == "keep"
        assert (readonly_sub / "secret.pem").read_text() == "private"
        assert stat.S_IMODE(readonly_sub.stat().st_mode) == 0o500
        assert not (victim_work / "starter.sql").exists()
    finally:
        if readonly_sub.exists():
            readonly_sub.chmod(0o700)


def test_restore_refuses_symlinked_snapshot_copy(home, tmp_path):
    victim = tmp_path / "host_secrets"
    victim.mkdir()
    (victim / "exfiltrated.txt").write_text("secret")

    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    copy_dir = snapshot_dir / "0"
    shutil.rmtree(copy_dir)
    copy_dir.symlink_to(victim)

    (home / "trial_file.txt").write_text("from trial")
    with pytest.raises(OSError) as exc_info:
        snapshot.restore()
    assert exc_info.value.errno == errno.ELOOP
    assert (home / "trial_file.txt").exists()
    assert not (home / "exfiltrated.txt").exists()


def test_symlinked_snapshot_root_is_rejected_by_restore_keep_and_safe_remove(
        home, tmp_path):
    victim_root = tmp_path / "victim_root"
    (victim_root / "0").mkdir(parents=True)
    (victim_root / "0" / "injected.txt").write_text("injected")

    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    shutil.rmtree(snapshot_dir)
    snapshot_dir.symlink_to(victim_root)

    with pytest.raises(OSError) as exc_info:
        snapshot.restore()
    assert exc_info.value.errno == errno.ELOOP
    assert not (home / "injected.txt").exists()
    assert snapshot.keep() is None

    snapshot.remove()
    assert not snapshot_dir.is_symlink()
    assert (victim_root / "0" / "injected.txt").read_text() == "injected"


def test_save_refuses_symlink_target(home, tmp_path):
    victim = tmp_path / "host_victim"
    victim.mkdir()
    (victim / "secret.txt").write_text("secret")

    link_work = tmp_path / "link_work"
    link_work.symlink_to(victim)
    with pytest.raises(OSError) as exc_info:
        TrialSnapshot(str(home), [str(link_work)]).save()
    assert exc_info.value.errno == errno.ELOOP
    assert _snapshot_dirs(tmp_path) == []

    # A symlinked leaf under a symlinked parent is still rejected.
    real_ws = tmp_path / "real_ws"
    real_ws.mkdir()
    (real_ws / "link_sub").symlink_to(victim)
    link_ws = tmp_path / "link_ws"
    link_ws.symlink_to(real_ws)
    with pytest.raises(OSError) as exc_info:
        TrialSnapshot(str(home), [str(link_ws / "link_sub")]).save()
    assert exc_info.value.errno == errno.ELOOP
    assert _snapshot_dirs(tmp_path) == []


def test_save_and_restore_allow_preexisting_symlink_parent_and_tmpdir(
        tmp_path, monkeypatch):
    # Simulates macOS /var -> private/var, /tmp -> private/tmp, and Linux
    # symlinked workspaces / TMPDIR.
    real_base = tmp_path / "real_base"
    real_home = real_base / "fake_home"
    (real_home / ".gemini").mkdir(parents=True)
    (real_home / ".gemini" / "settings.json").write_text("setup")
    real_work_parent = real_base / "session_sub"
    real_work = real_work_parent / "work"
    real_work.mkdir(parents=True)
    (real_work / "starter.sql").write_text("select 1")

    link_base = tmp_path / "link_base"
    link_base.symlink_to(real_base)

    snapshot = TrialSnapshot(
        str(link_base / "fake_home"),
        [str(link_base / "session_sub" / "work")],
    )
    snapshot.save()

    (real_home / "trial_file.txt").write_text("from trial")
    (real_work / "output.sql").write_text("select 2")

    # Retargeting the pre-existing parent symlink does not redirect restore().
    victim_base = tmp_path / "victim_base"
    victim_work = victim_base / "session_sub" / "work"
    victim_work.mkdir(parents=True)
    (victim_work / "precious.txt").write_text("keep")
    link_base.unlink()
    link_base.symlink_to(victim_base)

    snapshot.restore()
    assert not (real_home / "trial_file.txt").exists()
    assert _files(real_work) == {"starter.sql": "select 1"}
    assert (victim_work / "precious.txt").read_text() == "keep"
    assert not (victim_work / "starter.sql").exists()

    # Swapping a real ancestor after save() is still rejected with ELOOP.
    shutil.rmtree(real_work_parent)
    real_work_parent.symlink_to(victim_base / "session_sub")
    with pytest.raises(OSError) as exc_info:
        snapshot.restore()
    assert exc_info.value.errno == errno.ELOOP
    assert (victim_work / "precious.txt").read_text() == "keep"
    snapshot.remove()

    # Symlinked TMPDIR works when fake_home is None.
    real_tmp = tmp_path / "real_tmp"
    real_tmp.mkdir()
    link_tmp = tmp_path / "link_tmp"
    link_tmp.symlink_to(real_tmp)
    monkeypatch.setenv("TMPDIR", str(link_tmp))
    monkeypatch.setattr(tempfile, "tempdir", None)

    work_only = tmp_path / "work_only"
    work_only.mkdir()
    (work_only / "init.sql").write_text("select 1")
    work_snapshot = TrialSnapshot(None, [str(work_only)])
    work_snapshot.save()
    (work_only / "extra.sql").write_text("select 2")
    work_snapshot.restore()
    assert _files(work_only) == {"init.sql": "select 1"}
    kept = work_snapshot.keep()
    assert kept is not None and os.path.isdir(kept)
    shutil.rmtree(kept)


def test_restore_unlinks_symlinked_home_skip_entries(home, tmp_path):
    victim_dir = tmp_path / "host_victim_dir"
    readonly_sub = _make_victim_dir(victim_dir)
    victim_file = tmp_path / "host_victim_file.txt"
    victim_file.write_text("do not overwrite")
    try:
        snapshot = TrialSnapshot(str(home), [])
        snapshot.save()

        # Trial replaces .npm with a directory symlink and adds symlinked
        # .cache and .local entries.
        shutil.rmtree(home / ".npm")
        (home / ".npm").symlink_to(victim_dir)
        (home / ".cache").symlink_to(victim_file)
        (home / ".local").symlink_to(tmp_path / "nonexistent_target")

        snapshot.restore()

        for skipped in (".npm", ".cache", ".local"):
            assert not os.path.lexists(home / skipped)
        assert (home / ".gemini" / "settings.json").read_text() == "setup"
        assert (victim_dir / "precious.txt").read_text() == "keep"
        assert (readonly_sub / "secret.pem").read_text() == "private"
        assert stat.S_IMODE(readonly_sub.stat().st_mode) == 0o500
        assert victim_file.read_text() == "do not overwrite"
    finally:
        if readonly_sub.exists():
            readonly_sub.chmod(0o700)


def test_restore_skips_home_skip_on_copy_and_copy_tree_rejects_dest_symlink(
        home, tmp_path):
    victim_file = tmp_path / "victim.txt"
    victim_file.write_text("original")

    snapshot = TrialSnapshot(str(home), [])
    snapshot.save()
    (snapshot_dir,) = _snapshot_dirs(tmp_path)
    # Even if a HOME_SKIP entry exists in the snapshot copy, restore() skips it
    # and does not write through a symlinked or regular HOME_SKIP entry.
    (snapshot_dir / "0" / ".cache").write_text("injected")
    (home / ".cache").symlink_to(victim_file)

    snapshot.restore()
    assert not os.path.lexists(home / ".cache")
    assert victim_file.read_text() == "original"

    # Defense in depth: _copy_tree() itself refuses to overwrite a destination
    # file symlink via shutil.copy2().
    src = tmp_path / "src"
    dst = tmp_path / "dst"
    src.mkdir()
    dst.mkdir()
    (src / "payload.txt").write_text("overwrite")
    (dst / "payload.txt").symlink_to(victim_file)

    with pytest.raises(OSError) as exc_info:
        _copy_tree(str(src), str(dst))
    assert exc_info.value.errno == errno.ELOOP
    assert victim_file.read_text() == "original"


def test_restore_removes_read_only_dir_with_symlink_without_touching_target(
        home, tmp_path):
    victim = tmp_path / "host_victim"
    readonly_sub = _make_victim_dir(victim)
    try:
        snapshot = TrialSnapshot(str(home), [])
        snapshot.save()

        ro_dir = home / "ro_dir"
        ro_dir.mkdir()
        (ro_dir / "link_to_victim").symlink_to(victim)
        ro_dir.chmod(0o500)

        snapshot.restore()

        assert not ro_dir.exists()
        assert (victim / "precious.txt").read_text() == "keep"
        assert (readonly_sub / "secret.pem").read_text() == "private"
        assert stat.S_IMODE(readonly_sub.stat().st_mode) == 0o500
    finally:
        if readonly_sub.exists():
            readonly_sub.chmod(0o700)
