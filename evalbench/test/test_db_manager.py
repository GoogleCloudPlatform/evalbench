import unittest
from unittest.mock import patch
import os
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

# Ensure evalbench is in sys.path
sys.path.append(os.path.join(os.path.dirname(__file__), '..'))

from evalbench.evaluator.db_manager import _get_setup_values  # noqa: E402
from util import config, context  # noqa: E402
from util.safepath import (  # noqa: E402
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
)


class TestDbManagerSetup(unittest.TestCase):

    @patch('evalbench.evaluator.db_manager.load_setup_scripts')
    @patch('evalbench.evaluator.db_manager.load_db_data_from_csvs')
    @patch('os.path.isdir')
    def test_get_setup_values_with_dialect_exists(
        self, mock_isdir, mock_load_data, mock_load_scripts
    ):
        # Setup: dialect directory exists
        mock_isdir.side_effect = lambda path: "spanner_gsql" in path

        setup_config = {"setup_directory": "setup"}
        db_name = "test_db"
        db_type = "spanner"
        dialect = "spanner_gsql"

        mock_load_scripts.return_value = (["pre"], ["setup"], ["post"])
        mock_load_data.return_value = {"table1": ["data"]}

        setup_scripts, data = _get_setup_values(
            setup_config, db_name, db_type, dialect
        )

        # Assert: loaded from spanner_gsql
        mock_load_scripts.assert_called_once_with("setup/test_db/spanner_gsql")
        mock_load_data.assert_called_once_with("setup/test_db/data")
        self.assertEqual(setup_scripts, (["pre"], ["setup"], ["post"]))
        self.assertEqual(data, {"table1": ["data"]})

    @patch('evalbench.evaluator.db_manager.load_setup_scripts')
    @patch('evalbench.evaluator.db_manager.load_db_data_from_csvs')
    @patch('os.path.isdir')
    def test_get_setup_values_with_dialect_missing_fallback(
        self, mock_isdir, mock_load_data, mock_load_scripts
    ):
        # Setup: dialect directory does not exist, but db_type directory exists
        mock_isdir.return_value = False

        setup_config = {"setup_directory": "setup"}
        db_name = "test_db"
        db_type = "spanner"
        dialect = "spanner_gsql"

        mock_load_scripts.return_value = (["pre"], ["setup"], ["post"])
        mock_load_data.return_value = {"table1": ["data"]}

        setup_scripts, data = _get_setup_values(
            setup_config, db_name, db_type, dialect
        )

        # Assert: loaded from fallback spanner
        mock_load_scripts.assert_called_once_with("setup/test_db/spanner")
        mock_load_data.assert_called_once_with("setup/test_db/data")

    @patch('evalbench.evaluator.db_manager.load_setup_scripts')
    @patch('evalbench.evaluator.db_manager.load_db_data_from_csvs')
    @patch('os.path.isdir')
    def test_get_setup_values_no_dialect(
        self, mock_isdir, mock_load_data, mock_load_scripts
    ):
        setup_config = {"setup_directory": "setup"}
        db_name = "test_db"
        db_type = "spanner"

        mock_load_scripts.return_value = (["pre"], ["setup"], ["post"])
        mock_load_data.return_value = {"table1": ["data"]}

        setup_scripts, data = _get_setup_values(
            setup_config, db_name, db_type, None
        )

        # Assert: loaded from spanner
        mock_load_scripts.assert_called_once_with("setup/test_db/spanner")
        mock_load_data.assert_called_once_with("setup/test_db/data")


class TestConfinedDbSetup(unittest.TestCase):

    def setUp(self):
        tmp = self.enterContext(TemporaryDirectory())
        self.session = Path(tmp) / "session"
        self.setup = self.session / "setup"
        self.database = self.setup / "test_db"
        self.scripts = self.database / "sqlite"
        self.scripts.mkdir(parents=True)
        self.data = self.database / "data"
        self.data.mkdir()
        token = context.confined_session_dir_var.set(str(self.session))
        self.addCleanup(context.confined_session_dir_var.reset, token)
        self.config = {"setup_directory": str(self.setup)}

    def test_reads_setup_files_and_falls_back_to_database_type(self):
        (self.scripts / "setup.sql").write_text("SELECT 1;\n", encoding="utf-8")
        (self.scripts / "setup.json").write_text("{}", encoding="utf-8")
        (self.data / "test.csv").write_text("one,two\n", encoding="utf-8")
        scripts, data = _get_setup_values(
            self.config, "test_db", "sqlite", "alternate"
        )
        self.assertEqual(scripts, ([], ["SELECT 1", "{}"], []))
        self.assertEqual(data, {"test": [["one", "two"]]})

    def test_loads_csv_tables_in_filename_order(self):
        (self.data / "zebra.csv").write_text("id\n1\n", encoding="utf-8")
        (self.data / "apple.csv").write_text("id\n2\n", encoding="utf-8")
        with patch.object(config.os, "listdir", return_value=["zebra.csv", "apple.csv"]):
            _, data = _get_setup_values(self.config, "test_db", "sqlite")
        self.assertEqual(list(data), ["apple", "zebra"])
        self.assertEqual(data["apple"], [["id"], ["2"]])

    def test_server_setup_requires_session_context(self):
        token = context.confined_session_dir_var.set(None)
        self.addCleanup(context.confined_session_dir_var.reset, token)
        with patch.object(context, "_server_session_confinement_enabled", True):
            with self.assertRaises(SessionConfinementContextError):
                _get_setup_values(self.config, "test_db", "sqlite")

    def test_prefers_dialect_directory_and_post_setup_json(self):
        alternate = self.database / "alternate"
        alternate.mkdir()
        (self.scripts / "setup.sql").write_text("SELECT 1;", encoding="utf-8")
        (alternate / "setup.sql").write_text("SELECT 2;", encoding="utf-8")
        (alternate / "post_setup.sql").write_text("SELECT 3;", encoding="utf-8")
        (alternate / "post_setup.json").write_text('[{"table": "example"}]', encoding="utf-8")
        scripts, data = _get_setup_values(self.config, "test_db", "sqlite", "alternate")
        self.assertEqual(scripts, ([], ["SELECT 2"], ['{"table": "example"}']))
        self.assertEqual(data, {})

    def test_rejects_invalid_post_setup_json(self):
        for content in ("{", "{}"):
            with self.subTest(content=content):
                (self.scripts / "post_setup.json").write_text(content, encoding="utf-8")
                with self.assertRaises(SessionPathConfinementError):
                    _get_setup_values(self.config, "test_db", "sqlite")

    def test_rejects_post_setup_json_recursion_errors(self):
        (self.scripts / "post_setup.json").write_text('[{"table": "example"}]', encoding="utf-8")
        for operation in ("loads", "dumps"):
            with self.subTest(operation=operation):
                with patch.object(config.json, operation, side_effect=RecursionError):
                    with self.assertRaisesRegex(
                        SessionPathConfinementError, "Cannot read database setup files"
                    ):
                        _get_setup_values(self.config, "test_db", "sqlite")

    def test_rejects_oversized_setup_files(self):
        (self.scripts / "setup.sql").write_text("SELECT 1;", encoding="utf-8")
        with patch.object(config, "MAX_SETUP_FILE_BYTES", 8):
            with self.assertRaises(ConfinedFileTooLargeError):
                _get_setup_values(self.config, "test_db", "sqlite")

    def test_rejects_invalid_directory_names(self):
        for names in (("", "sqlite", None), ("test_db", ".", None), ("test_db", "sqlite", "")):
            with self.subTest(names=names):
                with self.assertRaises(SessionPathConfinementError):
                    _get_setup_values(self.config, *names)

    def test_does_not_follow_setup_file_symlinks(self):
        other = self.session / "other.sql"
        other.write_text("SELECT 1;\n", encoding="utf-8")
        (self.scripts / "setup.sql").symlink_to(other)
        with self.assertRaises(SessionPathConfinementError):
            _get_setup_values(self.config, "test_db", "sqlite")

    def test_does_not_follow_data_directory_symlinks(self):
        other = self.session / "other_data"
        other.mkdir()
        self.data.rmdir()
        self.data.symlink_to(other)
        with self.assertRaises(SessionPathConfinementError):
            _get_setup_values(self.config, "test_db", "sqlite")


if __name__ == '__main__':
    unittest.main()
