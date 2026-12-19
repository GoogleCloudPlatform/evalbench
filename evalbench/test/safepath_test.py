"""Tests for file names that come from a dataset or a client."""

import errno
import os
import socket
import sqlite3
import stat
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest import mock

from container import case_runner
from container.spec import _collect_env_files
from databases.sqlite import SQLiteDB
from scorers.judges import hybrid_xa_judge
from scorers.sqlite_bridge import get_sqlite_ground_truth
from util import context
from util import safepath
from util.safepath import (
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
    contained_path,
    open_confined_dir,
    read_confined_text,
    safe_session_path,
    validate_session_dir,
)


class _TempDirTestCase(unittest.TestCase):

    def setUp(self):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        self.tmp = temp_dir.name
        self.base = os.path.join(self.tmp, "base")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.base)
        os.makedirs(self.outside)

    def _files_outside(self):
        return sorted(os.listdir(self.outside))


class ContainedPathTest(_TempDirTestCase):

    def test_returns_the_resolved_path(self):
        base = os.path.realpath(self.base)
        expected = {
            "a.txt": "a.txt",
            "sub/a.txt": "sub/a.txt",
            "sub/../a.txt": "a.txt",
            "sub/../../outside_new/../base/a.txt": "a.txt",
        }
        for name, resolved in expected.items():
            self.assertEqual(
                contained_path(self.base, name), os.path.join(base, resolved))

    def test_rejects_names_that_leave_the_base(self):
        names = [
            "", ".", "..", "../outside/a.txt", "sub/../../outside/a.txt",
            os.path.join(self.outside, "a.txt"), "a\x00.txt", None, 5,
        ]
        for name in names:
            with self.assertRaises(ValueError, msg=repr(name)):
                contained_path(self.base, name)

    def test_rejects_a_symlink_that_leaves_the_base(self):
        os.symlink(self.outside, os.path.join(self.base, "link"))

        with self.assertRaises(ValueError):
            contained_path(self.base, "link/a.txt")


class ContainerEnvFilesTest(_TempDirTestCase):

    def setUp(self):
        super().setUp()
        self.env_dir = os.path.join(self.base, "env_files")
        os.makedirs(os.path.join(self.env_dir, "env"))
        with open(os.path.join(self.env_dir, "env", "ok.py"), "w") as f:
            f.write("ok")
        self.host_file = os.path.join(self.outside, "host.txt")
        with open(self.host_file, "w") as f:
            f.write("HOST_FILE")

    def test_collect_skips_files_outside_the_env_files_directory(self):
        scenario = {
            "id": "s",
            "env_files": ["../../outside/host.txt", self.host_file, "env/ok.py"],
        }

        self.assertEqual(
            _collect_env_files(scenario, self.base), {"env/ok.py": "ok"})

    def test_materialize_skips_files_outside_the_env_files_directory(self):
        spec = SimpleNamespace(env_files={
            "../../outside/written.txt": "x",
            os.path.join(self.outside, "abs.txt"): "x",
            "env/new.py": "new",
        })

        case_runner._materialize_env_files(spec, self.base)

        self.assertEqual(self._files_outside(), ["host.txt"])
        with open(os.path.join(self.env_dir, "env", "new.py")) as f:
            self.assertEqual(f.read(), "new")

    def test_materialize_makes_no_directory_outside_the_env_files_directory(self):
        # The name resolves to env_files/a.txt, but it goes through a
        # directory outside env_files.
        name = "sub/../../outside_new/../env_files/a.txt"

        case_runner._materialize_env_files(
            SimpleNamespace(env_files={name: "x"}), self.base)

        self.assertEqual(sorted(os.listdir(self.base)), ["env_files"])
        self.assertTrue(os.path.isfile(os.path.join(self.env_dir, "a.txt")))


class SqliteDatabaseNameTest(_TempDirTestCase):

    def _db(self, database_name):
        return SQLiteDB({
            "db_type": "sqlite",
            "database_path": self.base,
            "database_name": database_name,
            "extension": ".sqlite",
            "max_executions_per_minute": 10,
        })

    def test_connects_to_a_database_in_the_database_path(self):
        db = self._db("good")

        with db.engine.connect():
            pass

        self.assertEqual(os.listdir(self.base), ["good.sqlite"])

    def test_rejects_a_database_name_outside_the_database_path(self):
        for name in ("../outside/evil", os.path.join(self.outside, "evil")):
            db = self._db(name)

            with self.assertRaises(ValueError):
                with db.engine.connect():
                    pass
            with self.assertRaises(ValueError):
                db.ensure_database_exists(name)
            with self.assertRaises(RuntimeError):
                db.create_tmp_database(name)

        self.assertEqual(self._files_outside(), [])

    def test_connection_makes_no_directory_outside_the_database_path(self):
        # The name resolves to base/good.sqlite, but it goes through a
        # directory outside the database path.
        with self._db("sub/../../outside_new/../base/good").engine.connect():
            pass

        self.assertEqual(sorted(os.listdir(self.tmp)), ["base", "outside"])
        self.assertEqual(os.listdir(self.base), ["good.sqlite"])

    def test_ground_truth_skips_a_database_outside_the_directory(self):
        path = os.path.join(self.outside, "other.sqlite")
        conn = sqlite3.connect(path)
        conn.execute("CREATE TABLE t (id INT)")
        conn.execute("INSERT INTO t VALUES (1)")
        conn.commit()
        conn.close()

        # hybrid_xa_judge.py is a standalone script with its own function.
        for ground_truth in (
                get_sqlite_ground_truth,
                hybrid_xa_judge.get_sqlite_ground_truth):
            for name in (
                    "../outside/other", os.path.join(self.outside, "other")):
                self.assertEqual(
                    ground_truth("SELECT * FROM t", name, self.base), [])


class SafeSessionPathTest(_TempDirTestCase):

    def setUp(self):
        super().setUp()
        self.session = os.path.join(self.tmp, "session-test-0001")
        self.sibling = os.path.join(self.tmp, "session-test-0002")
        os.makedirs(self.session)
        os.makedirs(self.sibling)

    def _write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(path, mode) as f:
            f.write(content)
        return path

    def test_error_hierarchy(self):
        self.assertTrue(issubclass(SessionPathConfinementError, ValueError))
        self.assertTrue(
            issubclass(SessionConfinementContextError, RuntimeError)
        )
        self.assertFalse(
            issubclass(SessionConfinementContextError, ValueError)
        )
        self.assertTrue(issubclass(ConfinedFileTooLargeError, ValueError))
        self.assertFalse(
            issubclass(ConfinedFileTooLargeError, SessionPathConfinementError)
        )

    def test_validate_session_dir(self):
        expected = os.path.normpath(os.path.abspath(self.session))
        self.assertEqual(validate_session_dir(self.session), expected)
        self.assertEqual(validate_session_dir(self.session + os.sep), expected)
        self.assertEqual(
            validate_session_dir(os.path.join(self.session, ".")), expected
        )
        for bad in (
            None,
            "",
            "   ",
            123,
            f"{self.session}\x00x",
            f"/{self.session}",
            "/",
            f"{self.session}/bad\ud800dir",
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(SessionPathConfinementError):
                    validate_session_dir(bad)

    def test_accepts_valid_and_nonexistent_paths_inside_session(self):
        real_session = os.path.realpath(self.session)
        existing = self._write(os.path.join(self.session, "a.txt"), "ok")
        self.assertEqual(
            safe_session_path(self.session, existing),
            os.path.join(real_session, "a.txt"),
        )
        # Dot segments and names starting with ".." (not equal to "..") pass.
        dot_path = self._write(
            os.path.join(self.session, "google3", "sim.txt"), "ok"
        )
        self.assertEqual(
            safe_session_path(
                self.session,
                os.path.join(self.session, "google3", ".", "sim.txt"),
            ),
            os.path.realpath(dot_path),
        )
        hidden = self._write(os.path.join(self.session, "..hidden"), "ok")
        self.assertEqual(
            safe_session_path(self.session, hidden), os.path.realpath(hidden)
        )
        # Trailing slash on session_dir is normalized away.
        self.assertEqual(
            safe_session_path(self.session + os.sep, existing),
            os.path.join(real_session, "a.txt"),
        )
        # Nonexistent target inside existing or not-yet-created session dir.
        pending = os.path.join(self.session, "fake_home")
        self.assertEqual(
            safe_session_path(self.session, pending),
            os.path.join(real_session, "fake_home"),
        )
        missing_session = os.path.join(self.tmp, "session-missing-0001")
        missing_child = os.path.join(missing_session, "nested", "file.txt")
        self.assertEqual(
            safe_session_path(missing_session, missing_child),
            os.path.realpath(missing_child),
        )

    def test_allows_symlink_above_session_dir(self):
        real_root = os.path.join(self.tmp, "real_root")
        link_root = os.path.join(self.tmp, "link_root")
        os.makedirs(real_root)
        os.symlink(real_root, link_root)
        real_session = os.path.join(real_root, "session-test-0003")
        link_session = os.path.join(link_root, "session-test-0003")
        os.makedirs(real_session)
        target = self._write(os.path.join(real_session, "cfg.yaml"), "a: 1\n")
        expected = os.path.realpath(target)
        self.assertEqual(
            safe_session_path(
                link_session, os.path.join(link_session, "cfg.yaml")
            ),
            expected,
        )
        self.assertEqual(
            safe_session_path(link_session, target), expected
        )

    def test_rejects_invalid_session_dir(self):
        regular_file = self._write(os.path.join(self.tmp, "not_a_dir"), "x")
        for bad_base in (
            None,
            "",
            "   ",
            123,
            f"{self.session}\x00x",
            f"/{self.session}",
            "/",
            f"{self.session}/bad\ud800",
            regular_file,
        ):
            with self.subTest(bad_base=bad_base):
                with self.assertRaises(SessionPathConfinementError):
                    safe_session_path(
                        bad_base, os.path.join(self.session, "a.txt")
                    )

    def test_rejects_invalid_traversal_sibling_double_slash_nul_and_trailing_sep(
        self,
    ):
        self._write(os.path.join(self.session, "a.txt"), "ok")
        os.makedirs(os.path.join(self.session, "sub"))
        bad_paths = [
            None,
            "",
            "   ",
            False,
            0,
            [],
            {},
            "a.txt",
            "../a.txt",
            "/etc/passwd",
            self.session,
            self.session + os.sep,
            os.path.join(self.session, "."),
            os.path.join(self.session, "sub"),
            os.path.join(self.session, "sub") + os.sep,
            os.path.join(self.session, "a.txt") + os.sep,
            os.path.join(self.session, "missing") + os.sep,
            os.path.join(self.session, "a.txt", "child"),
            os.path.join(self.session, "a.txt\x00.yaml"),
            os.path.join(self.session, "bad\ud800.yaml"),
            f"{self.session}/../outside/a.txt",
            f"{self.session}/sub/../../session-test-0001/a.txt",
            f"{self.session}/sub/..",
            os.path.join(self.sibling, "a.txt"),
            os.path.join(self.tmp, "session-test-0001_other", "a.txt"),
            f"/{self.session}/a.txt",
            "//etc/passwd",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(SessionPathConfinementError):
                    safe_session_path(self.session, bad)

    def test_rejects_symlinks_and_fifo(self):
        outside = self._write(os.path.join(self.outside, "secret.txt"), "s")
        inside = self._write(os.path.join(self.session, "real.txt"), "r")
        subdir = os.path.join(self.session, "sub")
        os.makedirs(subdir)

        ext_link = os.path.join(self.session, "ext.txt")
        int_link = os.path.join(self.session, "int.txt")
        ext_dir = os.path.join(self.session, "ext_dir")
        int_dir = os.path.join(self.session, "int_dir")
        dangling = os.path.join(self.session, "dangling.txt")
        dangling_dir = os.path.join(self.session, "dangling_dir")
        os.symlink(outside, ext_link)
        os.symlink(inside, int_link)
        os.symlink(self.outside, ext_dir)
        os.symlink(subdir, int_dir)
        os.symlink(os.path.join(self.session, "missing.txt"), dangling)
        os.symlink(os.path.join(self.tmp, "nope"), dangling_dir)

        for linked in (
            ext_link,
            int_link,
            os.path.join(ext_dir, "secret.txt"),
            os.path.join(int_dir, "real.txt"),
            ext_dir,
            int_dir,
            dangling,
            os.path.join(dangling_dir, "child.txt"),
        ):
            with self.subTest(linked=linked):
                with self.assertRaises(SessionPathConfinementError):
                    safe_session_path(self.session, linked)
                with self.assertRaises(SessionPathConfinementError):
                    safe_session_path(
                        self.session, linked, allow_directory=True
                    )

        sym_session = os.path.join(self.tmp, "session-sym-0001")
        os.symlink(self.session, sym_session)
        dangling_session = os.path.join(self.tmp, "session-sym-dangling")
        os.symlink(os.path.join(self.tmp, "missing-target"), dangling_session)
        for bad_session in (
            sym_session,
            sym_session + os.sep,
            dangling_session,
        ):
            with self.subTest(bad_session=bad_session):
                with self.assertRaises(SessionPathConfinementError):
                    safe_session_path(
                        bad_session, os.path.join(bad_session, "real.txt")
                    )

        if hasattr(os, "mkfifo"):
            fifo = os.path.join(self.session, "pipe")
            os.mkfifo(fifo)
            for allow_dir in (False, True):
                with self.assertRaises(SessionPathConfinementError):
                    safe_session_path(
                        self.session, fifo, allow_directory=allow_dir
                    )

    def test_allow_directory_option(self):
        subdir = os.path.join(self.session, "skills")
        os.makedirs(subdir)
        regular = self._write(os.path.join(self.session, "file.txt"), "ok")
        self.assertEqual(
            safe_session_path(self.session, subdir, allow_directory=True),
            os.path.realpath(subdir),
        )
        self.assertEqual(
            safe_session_path(
                self.session, subdir + os.sep, allow_directory=True
            ),
            os.path.realpath(subdir),
        )
        # Session root itself, outside dirs, and trailing slash on a file fail.
        for bad in (self.session, self.sibling, regular + os.sep):
            with self.assertRaises(SessionPathConfinementError):
                safe_session_path(self.session, bad, allow_directory=True)


class ReadConfinedTextTest(_TempDirTestCase):

    def setUp(self):
        super().setUp()
        self.session = os.path.join(self.tmp, "session-read-0001")
        self.sibling = os.path.join(self.tmp, "session-read-0002")
        os.makedirs(self.session)
        os.makedirs(self.sibling)

    def _write(self, path, content):
        os.makedirs(os.path.dirname(path), exist_ok=True)
        mode = "wb" if isinstance(content, bytes) else "w"
        with open(path, mode) as f:
            f.write(content)
        return path

    def test_reads_valid_files_and_through_symlink_above_base(self):
        target = self._write(
            os.path.join(self.session, "google3", "sim.txt"), "hello"
        )
        self.assertEqual(read_confined_text(self.session, target, max_bytes=5), "hello")
        self.assertEqual(
            read_confined_text(
                self.session,
                os.path.join(self.session, "google3", ".", "sim.txt"),
                max_bytes=16,
            ),
            "hello",
        )
        empty = self._write(os.path.join(self.session, "empty.txt"), "")
        self.assertEqual(read_confined_text(self.session, empty, max_bytes=0), "")

        real_root = os.path.join(self.tmp, "real_root")
        link_root = os.path.join(self.tmp, "link_root")
        os.makedirs(real_root)
        os.symlink(real_root, link_root)
        real_session = os.path.join(real_root, "session-read-0003")
        link_session = os.path.join(link_root, "session-read-0003")
        os.makedirs(real_session)
        file_path = self._write(os.path.join(real_session, "ok.txt"), "via-link")
        self.assertEqual(
            read_confined_text(
                link_session, os.path.join(link_session, "ok.txt"), max_bytes=32
            ),
            "via-link",
        )
        self.assertEqual(
            read_confined_text(link_session, file_path, max_bytes=32),
            "via-link",
        )

    def test_rejects_invalid_max_bytes(self):
        target = self._write(os.path.join(self.session, "a.txt"), "a")
        for bad in (-1, True, False, 1.5, "10", None):
            with self.assertRaises(ValueError):
                read_confined_text(self.session, target, max_bytes=bad)

    def test_rejects_confinement_violations(self):
        outside = self._write(os.path.join(self.outside, "secret.txt"), "s")
        sibling_file = self._write(os.path.join(self.sibling, "s.txt"), "s")
        inside = self._write(os.path.join(self.session, "a.txt"), "a")
        subdir = os.path.join(self.session, "sub")
        os.makedirs(subdir)
        link = os.path.join(self.session, "link.txt")
        dir_link = os.path.join(self.session, "dir_link")
        dangling = os.path.join(self.session, "dangling.txt")
        os.symlink(outside, link)
        os.symlink(subdir, dir_link)
        os.symlink(os.path.join(self.session, "missing.txt"), dangling)

        for bad in (
            outside,
            sibling_file,
            self.session,
            f"{self.session}/../outside/secret.txt",
            f"/{inside}",
            f"{inside}\x00.txt",
            os.path.join(self.session, "bad\ud800.txt"),
            inside + os.sep,
            subdir + os.sep,
            link,
            dir_link,
            os.path.join(dir_link, "x.txt"),
            dangling,
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(SessionPathConfinementError):
                    read_confined_text(self.session, bad, max_bytes=128)

        sym_session = os.path.join(self.tmp, "session-read-sym")
        os.symlink(self.session, sym_session)
        with self.assertRaises(SessionPathConfinementError):
            read_confined_text(
                sym_session, os.path.join(sym_session, "a.txt"), max_bytes=128
            )

    def test_rejects_hardlinks_unless_opted_out(self):
        outside = self._write(os.path.join(self.outside, "secret.txt"), "secret")
        hardlink = os.path.join(self.session, "hard.txt")
        os.link(outside, hardlink)
        with self.assertRaises(SessionPathConfinementError):
            read_confined_text(self.session, hardlink, max_bytes=128)
        self.assertEqual(
            read_confined_text(
                self.session, hardlink, max_bytes=128, reject_hardlinks=False
            ),
            "secret",
        )

    def test_rejects_fifo_without_hanging_including_on_race(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo is unavailable on this platform")
        fifo = os.path.join(self.session, "pipe")
        os.mkfifo(fifo)

        for bypass_precheck in (False, True):
            with self.subTest(bypass_precheck=bypass_precheck):
                outcome = []

                def worker():
                    try:
                        if bypass_precheck:
                            with mock.patch.object(
                                safepath,
                                "safe_session_path",
                                return_value=os.path.realpath(fifo),
                            ):
                                read_confined_text(
                                    self.session, fifo, max_bytes=128
                                )
                        else:
                            read_confined_text(
                                self.session, fifo, max_bytes=128
                            )
                    except BaseException as exc:  # noqa: BLE001
                        outcome.append(exc)

                thread = threading.Thread(target=worker, daemon=True)
                thread.start()
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive(), "read_confined_text hung")
                self.assertEqual(len(outcome), 1)
                self.assertIsInstance(outcome[0], SessionPathConfinementError)

    def test_rejects_symlink_and_nondir_races(self):
        outside = self._write(os.path.join(self.outside, "secret.txt"), "s")
        leaf_link = os.path.join(self.session, "leaf.txt")
        os.symlink(outside, leaf_link)
        with mock.patch.object(
            safepath,
            "safe_session_path",
            return_value=os.path.join(os.path.realpath(self.session), "leaf.txt"),
        ):
            with self.assertRaises(SessionPathConfinementError):
                read_confined_text(self.session, leaf_link, max_bytes=128)

        dir_link = os.path.join(self.session, "dlink")
        os.symlink(self.outside, dir_link)
        with mock.patch.object(
            safepath,
            "safe_session_path",
            return_value=os.path.join(
                os.path.realpath(self.session), "dlink", "secret.txt"
            ),
        ):
            with self.assertRaises(SessionPathConfinementError):
                read_confined_text(
                    self.session,
                    os.path.join(dir_link, "secret.txt"),
                    max_bytes=128,
                )

        sym_session = os.path.join(self.tmp, "session-race-sym")
        os.symlink(self.session, sym_session)
        with mock.patch.object(
            safepath,
            "safe_session_path",
            return_value=os.path.join(os.path.realpath(self.session), "a.txt"),
        ):
            with self.assertRaises(SessionPathConfinementError):
                read_confined_text(
                    sym_session,
                    os.path.join(sym_session, "a.txt"),
                    max_bytes=128,
                )

        reg = self._write(os.path.join(self.session, "reg"), "x")
        with mock.patch.object(
            safepath,
            "safe_session_path",
            return_value=os.path.join(
                os.path.realpath(self.session), "reg", "child"
            ),
        ):
            with self.assertRaises(SessionPathConfinementError):
                read_confined_text(
                    self.session, os.path.join(reg, "child"), max_bytes=128
                )

    def test_rejects_enxio_socket_swap_and_sets_noctty(self):
        target = self._write(os.path.join(self.session, "sock"), "placeholder")
        real_open = os.open
        seen_leaf_flags = []

        def recording_open(path, flags, *args, **kwargs):
            if path == "sock" and "dir_fd" in kwargs:
                seen_leaf_flags.append(flags)
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(safepath.os, "open", side_effect=recording_open):
            self.assertEqual(
                read_confined_text(self.session, target, max_bytes=64),
                "placeholder",
            )
        if hasattr(os, "O_NOCTTY"):
            self.assertEqual(len(seen_leaf_flags), 1)
            self.assertTrue(seen_leaf_flags[0] & os.O_NOCTTY)

        def enxio_open(path, flags, *args, **kwargs):
            if path == "sock" and "dir_fd" in kwargs:
                raise OSError(errno.ENXIO, "No such device or address")
            return real_open(path, flags, *args, **kwargs)

        with mock.patch.object(safepath.os, "open", side_effect=enxio_open):
            with self.assertRaises(SessionPathConfinementError):
                read_confined_text(self.session, target, max_bytes=64)

        if hasattr(socket, "AF_UNIX"):
            sock_path = os.path.join(self.session, "swap.sock")
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            self.addCleanup(sock.close)
            sock.bind(sock_path)
            with mock.patch.object(
                safepath,
                "safe_session_path",
                return_value=os.path.realpath(sock_path),
            ):
                with self.assertRaises(SessionPathConfinementError):
                    read_confined_text(self.session, sock_path, max_bytes=64)

    def test_enforces_max_bytes_including_zero_st_size_and_multibyte(self):
        big = self._write(os.path.join(self.session, "big.txt"), "abcdef")
        with self.assertRaises(ConfinedFileTooLargeError):
            read_confined_text(self.session, big, max_bytes=5)

        # Multi-byte UTF-8 truncated mid-character must report too-large, not
        # UnicodeDecodeError.
        utf8 = self._write(
            os.path.join(self.session, "utf8.txt"), "é".encode("utf-8") * 4
        )
        with self.assertRaises(ConfinedFileTooLargeError):
            read_confined_text(self.session, utf8, max_bytes=4)

        # Zero-sized stat (like virtual procfs files) still respects max_bytes.
        real_fstat = os.fstat

        def zero_size_fstat(fd):
            st = real_fstat(fd)
            return SimpleNamespace(
                st_mode=st.st_mode, st_nlink=st.st_nlink, st_size=0
            )

        with mock.patch.object(safepath.os, "fstat", side_effect=zero_size_fstat):
            with self.assertRaises(ConfinedFileTooLargeError):
                read_confined_text(self.session, big, max_bytes=5)
            self.assertEqual(
                read_confined_text(self.session, big, max_bytes=6), "abcdef"
            )

    def test_binary_missing_and_own_session_directory(self):
        blob = self._write(os.path.join(self.session, "blob.bin"), b"\xff\xfe")
        with self.assertRaises(UnicodeDecodeError):
            read_confined_text(self.session, blob, max_bytes=64)

        with self.assertRaises(FileNotFoundError):
            read_confined_text(
                self.session,
                os.path.join(self.session, "missing.txt"),
                max_bytes=64,
            )

        missing_base = os.path.join(self.tmp, "session-missing-0002")
        with self.assertRaises(FileNotFoundError):
            read_confined_text(
                missing_base,
                os.path.join(missing_base, "fake_home"),
                max_bytes=64,
            )

        subdir = os.path.join(self.session, "skills")
        os.makedirs(subdir)
        with self.assertRaises(IsADirectoryError):
            read_confined_text(self.session, subdir, max_bytes=64)


class OpenConfinedDirTest(_TempDirTestCase):

    def setUp(self):
        super().setUp()
        self.session = os.path.join(self.tmp, "session-dir-0001")
        self.sibling = os.path.join(self.tmp, "session-dir-0002")
        os.makedirs(self.session)
        os.makedirs(self.sibling)

    def _open_fd_count(self):
        if os.path.isdir("/proc/self/fd"):
            return len(os.listdir("/proc/self/fd"))
        return None

    def test_opens_existing_dir_and_closes_without_leaking(self):
        nested = os.path.join(self.session, "a", "b")
        os.makedirs(nested)
        with open(os.path.join(nested, "marker.txt"), "w") as f:
            f.write("ok")
        before = self._open_fd_count()

        for candidate in (nested, nested + os.sep):
            with self.subTest(candidate=candidate):
                fd = open_confined_dir(self.session, candidate)
                try:
                    st = os.fstat(fd)
                    self.assertTrue(stat.S_ISDIR(st.st_mode))
                    self.assertEqual(os.listdir(fd), ["marker.txt"])
                finally:
                    os.close(fd)
                with self.assertRaises(OSError) as ctx:
                    os.fstat(fd)
                self.assertEqual(ctx.exception.errno, errno.EBADF)

        after = self._open_fd_count()
        if before is not None:
            self.assertEqual(after, before)

    def test_allows_symlink_above_base_dir(self):
        real_root = os.path.join(self.tmp, "real_root")
        link_root = os.path.join(self.tmp, "link_root")
        os.makedirs(real_root)
        os.symlink(real_root, link_root)
        real_session = os.path.join(real_root, "session-dir-0003")
        link_session = os.path.join(link_root, "session-dir-0003")
        real_sub = os.path.join(real_session, "sub")
        os.makedirs(real_sub)

        for candidate in (os.path.join(link_session, "sub"), real_sub):
            with self.subTest(candidate=candidate):
                fd = open_confined_dir(link_session, candidate)
                try:
                    self.assertTrue(stat.S_ISDIR(os.fstat(fd).st_mode))
                finally:
                    os.close(fd)

    def test_missing_dir_or_base_raises_file_not_found(self):
        before = self._open_fd_count()
        missing = os.path.join(self.session, "nope")
        for candidate in (
            missing,
            missing + os.sep,
            os.path.join(self.session, "nope", "deep"),
        ):
            with self.subTest(candidate=candidate):
                with self.assertRaises(FileNotFoundError):
                    open_confined_dir(self.session, candidate)

        missing_base = os.path.join(self.tmp, "session-dir-missing")
        with self.assertRaises(FileNotFoundError):
            open_confined_dir(missing_base, os.path.join(missing_base, "sub"))
        after = self._open_fd_count()
        if before is not None:
            self.assertEqual(after, before)

    def test_rejects_regular_files_and_symlinks(self):
        before = self._open_fd_count()
        reg = os.path.join(self.session, "file.txt")
        with open(reg, "w") as f:
            f.write("x")
        subdir = os.path.join(self.session, "sub")
        os.makedirs(subdir)
        outside_file = os.path.join(self.outside, "out.txt")
        with open(outside_file, "w") as f:
            f.write("o")

        link_to_dir = os.path.join(self.session, "link_dir")
        link_to_file = os.path.join(self.session, "link_file")
        link_outside = os.path.join(self.session, "link_out")
        os.symlink(subdir, link_to_dir)
        os.symlink(reg, link_to_file)
        os.symlink(self.outside, link_outside)

        for bad in (
            reg,
            reg + os.sep,
            link_to_dir,
            link_to_file,
            link_outside,
            os.path.join(link_outside, "nested"),
            self.session,
            self.sibling,
            os.path.join(self.session, "bad\ud800"),
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(SessionPathConfinementError):
                    open_confined_dir(self.session, bad)

        sym_session = os.path.join(self.tmp, "session-dir-sym")
        os.symlink(self.session, sym_session)
        with self.assertRaises(SessionPathConfinementError):
            open_confined_dir(sym_session, os.path.join(sym_session, "sub"))
        with mock.patch.object(
            safepath,
            "safe_session_path",
            return_value=os.path.join(os.path.realpath(self.session), "sub"),
        ):
            with self.assertRaises(SessionPathConfinementError):
                open_confined_dir(sym_session, os.path.join(sym_session, "sub"))

        after = self._open_fd_count()
        if before is not None:
            self.assertEqual(after, before)


class ServerSessionConfinementContextTest(unittest.TestCase):

    def test_latch_and_context_var(self):
        prev = context.is_server_session_confinement_enabled()
        self.addCleanup(
            setattr, context, "_server_session_confinement_enabled", prev
        )
        context._reset_server_session_confinement_for_tests()
        self.assertFalse(context.is_server_session_confinement_enabled())
        context.enable_server_session_confinement()
        self.assertTrue(context.is_server_session_confinement_enabled())
        context._reset_server_session_confinement_for_tests()
        self.assertFalse(context.is_server_session_confinement_enabled())

        self.assertIsNone(context.confined_session_dir_var.get())
        token = context.confined_session_dir_var.set("/tmp_sessions/sess-0001")
        try:
            self.assertEqual(
                context.confined_session_dir_var.get(),
                "/tmp_sessions/sess-0001",
            )
        finally:
            context.confined_session_dir_var.reset(token)
        self.assertIsNone(context.confined_session_dir_var.get())


if __name__ == "__main__":
    unittest.main()
