"""Tests for file names that come from a dataset or a client."""

import os
import sqlite3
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
from util.safepath import (
    DEFAULT_MAX_CONFINED_READ_BYTES,
    contained_path,
    read_confined_text,
    safe_session_path,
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

    def test_accepts_existing_missing_and_internal_double_slash(self):
        existing = os.path.join(self.base, "sub", "dataset.json")
        os.makedirs(os.path.dirname(existing), exist_ok=True)
        with open(existing, "w", encoding="utf-8") as f:
            f.write("{}")

        self.assertEqual(
            safe_session_path(self.base, existing),
            os.path.realpath(existing),
        )
        pending = os.path.join(self.base, "google3", "new", "evalset.json")
        self.assertEqual(
            safe_session_path(self.base, pending),
            os.path.realpath(pending),
        )
        internal_double_slash = f"{self.base}/google3//tmp/evalset.json"
        self.assertEqual(
            safe_session_path(self.base, internal_double_slash),
            os.path.join(os.path.realpath(self.base), "google3", "tmp", "evalset.json"),
        )

    def test_allows_symlink_above_session_dir(self):
        real_root = os.path.join(self.tmp, "real_root")
        os.makedirs(os.path.join(real_root, "sid"))
        link_root = os.path.join(self.tmp, "link_root")
        os.symlink(real_root, link_root)

        session_dir = os.path.join(link_root, "sid")
        file_via_link = os.path.join(session_dir, "data.json")
        file_via_real = os.path.join(real_root, "sid", "data.json")
        with open(file_via_real, "w", encoding="utf-8") as f:
            f.write("{}")

        expected = os.path.realpath(file_via_real)
        self.assertEqual(safe_session_path(session_dir, file_via_link), expected)
        self.assertEqual(safe_session_path(session_dir, file_via_real), expected)

    def test_rejects_invalid_escaping_leading_double_slash_and_traversal(self):
        sibling = os.path.join(self.tmp, "base_other", "a.json")
        bad_paths = [
            None,
            "",
            "   ",
            0,
            3,
            False,
            True,
            [],
            {},
            "relative.json",
            "../outside/a.json",
            os.path.join(self.outside, "a.json"),
            sibling,
            self.base,
            f"//{self.base.lstrip('/')}/a.json",
            "//etc/passwd",
            f"{self.base}/a\x00.json",
            f"{self.base}/../outside/a.json",
            f"{self.base}/sub/../../base/a.json",
        ]
        for bad in bad_paths:
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    safe_session_path(self.base, bad)

    def test_rejects_bad_session_dir(self):
        for bad_dir in ("", "   ", "/", f"//{self.base.lstrip('/')}", None, 5):
            with self.subTest(bad_dir=bad_dir):
                with self.assertRaises(ValueError):
                    safe_session_path(bad_dir, os.path.join(self.base, "a.json"))

        sym_session = os.path.join(self.tmp, "sym_session")
        os.symlink(self.base, sym_session)
        with self.assertRaises(ValueError):
            safe_session_path(sym_session, os.path.join(sym_session, "a.json"))

    def test_rejects_symlinks_hardlinks_fifos_and_wrong_file_types(self):
        outside_file = os.path.join(self.outside, "secret.json")
        with open(outside_file, "w", encoding="utf-8") as f:
            f.write('{"secret": "x"}')
        inside_file = os.path.join(self.base, "real.json")
        with open(inside_file, "w", encoding="utf-8") as f:
            f.write("{}")
        subdir = os.path.join(self.base, "sub")
        os.makedirs(subdir)

        ext_link = os.path.join(self.base, "ext.json")
        os.symlink(outside_file, ext_link)
        int_link = os.path.join(self.base, "int.json")
        os.symlink(inside_file, int_link)
        dangling_link = os.path.join(self.base, "dangling.json")
        os.symlink(os.path.join(self.base, "missing.json"), dangling_link)
        ext_dir_link = os.path.join(self.base, "ext_dir")
        os.symlink(self.outside, ext_dir_link)
        int_dir_link = os.path.join(self.base, "int_dir")
        os.symlink(subdir, int_dir_link)
        hard_link = os.path.join(self.base, "hard.json")
        os.link(outside_file, hard_link)

        for bad in (
            ext_link,
            int_link,
            dangling_link,
            os.path.join(ext_dir_link, "secret.json"),
            os.path.join(int_dir_link, "a.json"),
            hard_link,
            subdir,
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    safe_session_path(self.base, bad)

        if hasattr(os, "mkfifo"):
            fifo = os.path.join(self.base, "pipe.json")
            os.mkfifo(fifo)
            with self.assertRaises(ValueError):
                safe_session_path(self.base, fifo)

        # expect_dir=True accepts directories (and root with allow_root=True),
        # and rejects regular files.
        self.assertEqual(
            safe_session_path(self.base, subdir, expect_dir=True),
            os.path.realpath(subdir),
        )
        self.assertEqual(
            safe_session_path(
                self.base, self.base, expect_dir=True, allow_root=True
            ),
            os.path.realpath(self.base),
        )
        with self.assertRaises(ValueError):
            safe_session_path(self.base, inside_file, expect_dir=True)
        with self.assertRaises(FileNotFoundError):
            safe_session_path(
                self.base,
                os.path.join(self.base, "does_not_exist.json"),
                allow_missing=False,
            )


class ReadConfinedTextTest(_TempDirTestCase):

    def test_reads_regular_file_and_internal_double_slash(self):
        nested = os.path.join(self.base, "google3", "tmp", "evalset.json")
        os.makedirs(os.path.dirname(nested), exist_ok=True)
        with open(nested, "w", encoding="utf-8") as f:
            f.write('{"ok": true}')

        self.assertEqual(read_confined_text(self.base, nested), '{"ok": true}')
        double_slash = f"{self.base}/google3//tmp/evalset.json"
        self.assertEqual(
            read_confined_text(self.base, double_slash), '{"ok": true}'
        )

    def test_reads_when_parent_above_session_dir_is_symlink(self):
        real_root = os.path.join(self.tmp, "real_root")
        os.makedirs(os.path.join(real_root, "sid"))
        link_root = os.path.join(self.tmp, "link_root")
        os.symlink(real_root, link_root)

        session_dir = os.path.join(link_root, "sid")
        target = os.path.join(real_root, "sid", "data.json")
        with open(target, "w", encoding="utf-8") as f:
            f.write("hello")

        self.assertEqual(
            read_confined_text(session_dir, os.path.join(session_dir, "data.json")),
            "hello",
        )
        self.assertEqual(read_confined_text(session_dir, target), "hello")

    def test_rejects_symlinks_hardlinks_dirs_and_escapes(self):
        outside_file = os.path.join(self.outside, "secret.json")
        with open(outside_file, "w", encoding="utf-8") as f:
            f.write('{"api_key": "secret"}')
        inside_file = os.path.join(self.base, "inside.json")
        with open(inside_file, "w", encoding="utf-8") as f:
            f.write('{"ok": 1}')
        subdir = os.path.join(self.base, "sub")
        os.makedirs(subdir)

        ext_link = os.path.join(self.base, "ext.json")
        os.symlink(outside_file, ext_link)
        int_link = os.path.join(self.base, "int.json")
        os.symlink(inside_file, int_link)
        ext_dir_link = os.path.join(self.base, "ext_dir")
        os.symlink(self.outside, ext_dir_link)
        int_dir_link = os.path.join(self.base, "int_dir")
        os.symlink(subdir, int_dir_link)
        with open(os.path.join(subdir, "child.json"), "w", encoding="utf-8") as f:
            f.write("{}")
        hard_link = os.path.join(self.base, "hard.json")
        os.link(outside_file, hard_link)

        for bad in (
            outside_file,
            ext_link,
            int_link,
            os.path.join(ext_dir_link, "secret.json"),
            os.path.join(int_dir_link, "child.json"),
            hard_link,
            subdir,
            f"//{self.base.lstrip('/')}/inside.json",
            f"{self.base}/../outside/secret.json",
            3,
            None,
        ):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    read_confined_text(self.base, bad)

        sym_session = os.path.join(self.tmp, "sym_base")
        os.symlink(self.base, sym_session)
        with self.assertRaises(ValueError):
            read_confined_text(
                sym_session, os.path.join(sym_session, "inside.json")
            )

    def test_rejects_fifo_without_blocking(self):
        if not hasattr(os, "mkfifo"):
            self.skipTest("os.mkfifo is unavailable on this platform")
        fifo = os.path.join(self.base, "pipe.json")
        os.mkfifo(fifo)
        errors = []

        def _reader():
            try:
                read_confined_text(self.base, fifo)
            except ValueError as exc:
                errors.append(exc)

        thread = threading.Thread(target=_reader, daemon=True)
        thread.start()
        thread.join(timeout=5)
        self.assertFalse(thread.is_alive(), "read_confined_text blocked on FIFO")
        self.assertEqual(len(errors), 1)

    def test_enforces_max_bytes_and_utf8(self):
        self.assertEqual(DEFAULT_MAX_CONFINED_READ_BYTES, 32 * 1024 * 1024)
        path = os.path.join(self.base, "sized.txt")
        with open(path, "w", encoding="utf-8") as f:
            f.write("0123456789")

        self.assertEqual(read_confined_text(self.base, path, max_bytes=10), "0123456789")
        with self.assertRaises(ValueError):
            read_confined_text(self.base, path, max_bytes=9)

        # Even if fstat reports st_size=0 (e.g. growing file), the read loop
        # still enforces max_bytes.
        real_fstat = os.fstat

        def _zero_size_fstat(fd):
            st = real_fstat(fd)
            return SimpleNamespace(
                st_mode=st.st_mode, st_nlink=st.st_nlink, st_size=0
            )

        with mock.patch("util.safepath.os.fstat", side_effect=_zero_size_fstat):
            with self.assertRaises(ValueError):
                read_confined_text(self.base, path, max_bytes=9)

        for bad_limit in (0, -1, True, "10"):
            with self.assertRaises(ValueError):
                read_confined_text(self.base, path, max_bytes=bad_limit)

        bad_utf8 = os.path.join(self.base, "bad.bin")
        with open(bad_utf8, "wb") as f:
            f.write(b"\xff\xfeinvalid")
        with self.assertRaises(ValueError):
            read_confined_text(self.base, bad_utf8)

        with self.assertRaises(FileNotFoundError):
            read_confined_text(
                self.base, os.path.join(self.base, "missing.json")
            )

    def test_non_dir_fd_fallback_enforces_protections(self):
        inside = os.path.join(self.base, "ok.json")
        with open(inside, "w", encoding="utf-8") as f:
            f.write("ok")
        outside = os.path.join(self.outside, "secret.json")
        with open(outside, "w", encoding="utf-8") as f:
            f.write("secret")
        link = os.path.join(self.base, "link.json")
        os.symlink(outside, link)
        hard = os.path.join(self.base, "hard.json")
        os.link(outside, hard)

        with mock.patch.object(os, "supports_dir_fd", set()):
            self.assertEqual(read_confined_text(self.base, inside), "ok")
            with self.assertRaises(ValueError):
                read_confined_text(self.base, link)
            with self.assertRaises(ValueError):
                read_confined_text(self.base, hard)
            with self.assertRaises(ValueError):
                read_confined_text(self.base, inside, max_bytes=1)


if __name__ == "__main__":
    unittest.main()
