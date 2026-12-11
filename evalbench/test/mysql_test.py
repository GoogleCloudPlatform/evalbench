"""Tests for MySQL temporary user creation and least-privilege grants."""

import re
import unittest
from unittest.mock import MagicMock

from databases.mysql import CREATE_USERS_QUERY, MySQLDB


def _non_empty_statements(commands):
    """Normalizes split SQL command strings by stripping whitespace."""
    return [stmt.strip() for stmt in commands if stmt.strip()]


class MySQLCreateTmpUsersTest(unittest.TestCase):

    def _make_db(self, db_name="eval_target_db"):
        """Returns a MySQLDB instance without connecting to a MySQL server."""
        db = MySQLDB.__new__(MySQLDB)
        db.db_name = db_name
        db.batch_execute = MagicMock()
        return db

    def test_create_users_query_grants_expected_privileges_only(self):
        formatted = CREATE_USERS_QUERY.format(
            DQL_USERNAME="dql_user",
            DML_USERNAME="dml_user",
            PASSWORD="tmp_password",
            DATABASE="app_db",
        )
        statements = _non_empty_statements(formatted.split(";"))

        expected_statements = [
            'CREATE USER IF NOT EXISTS "dql_user"@"%" IDENTIFIED BY "tmp_password"',
            'GRANT USAGE ON *.* TO "dql_user"@"%"',
            'GRANT SELECT ON `app_db`.* TO "dql_user"@"%"',
            'GRANT SHOW DATABASES ON *.* TO "dql_user"@"%"',
            'GRANT SHOW VIEW ON *.* TO "dql_user"@"%"',
            'CREATE USER IF NOT EXISTS "dml_user"@"%" IDENTIFIED BY "tmp_password"',
            'GRANT USAGE ON *.* TO "dml_user"@"%"',
            'GRANT SELECT, INSERT, UPDATE, DELETE ON `app_db`.* TO "dml_user"@"%"',
            "FLUSH PRIVILEGES",
        ]
        self.assertEqual(statements, expected_statements)

    def test_create_users_query_excludes_mysql_system_schema_grants(self):
        formatted = CREATE_USERS_QUERY.format(
            DQL_USERNAME="dql_user",
            DML_USERNAME="dml_user",
            PASSWORD="tmp_password",
            DATABASE="app_db",
        )
        lowered = formatted.lower()

        self.assertNotIn("on mysql.", lowered)
        self.assertNotIn("mysql.*", lowered)
        self.assertNotIn("mysql.user", lowered)
        self.assertIsNone(
            re.search(r"\bon\s+`?mysql`?\.", formatted, re.IGNORECASE)
        )

    def test_create_tmp_users_executes_expected_statements(self):
        db = self._make_db(db_name="sales_db")
        db.create_tmp_users("tmp_dql_user", "tmp_dml_user", "s3cr3t")

        db.batch_execute.assert_called_once()
        (commands,) = db.batch_execute.call_args[0]
        statements = _non_empty_statements(commands)

        self.assertIn('GRANT USAGE ON *.* TO "tmp_dql_user"@"%"', statements)
        self.assertIn(
            'GRANT SELECT ON `sales_db`.* TO "tmp_dql_user"@"%"', statements
        )
        self.assertIn(
            'GRANT SHOW DATABASES ON *.* TO "tmp_dql_user"@"%"', statements
        )
        self.assertIn(
            'GRANT SHOW VIEW ON *.* TO "tmp_dql_user"@"%"', statements
        )
        self.assertIn('GRANT USAGE ON *.* TO "tmp_dml_user"@"%"', statements)
        self.assertIn(
            'GRANT SELECT, INSERT, UPDATE, DELETE ON `sales_db`.* TO "tmp_dml_user"@"%"',
            statements,
        )
        self.assertEqual(statements[-1], "FLUSH PRIVILEGES")

    def test_create_tmp_users_never_grants_mysql_system_schema_to_any_user(self):
        db = self._make_db(db_name="sales_db")
        db.create_tmp_users("tmp_dql_user", "tmp_dml_user", "s3cr3t")

        db.batch_execute.assert_called_once()
        (commands,) = db.batch_execute.call_args[0]
        statements = _non_empty_statements(commands)

        for stmt in statements:
            lowered = stmt.lower()
            self.assertNotIn("on mysql.", lowered)
            self.assertNotIn("mysql.*", lowered)
            self.assertNotIn("mysql.user", lowered)
            self.assertIsNone(
                re.search(r"\bon\s+`?mysql`?\.", stmt, re.IGNORECASE),
                msg=f"Unexpected mysql system schema grant: {stmt}",
            )

    def test_create_tmp_users_wraps_batch_execute_runtime_error(self):
        db = self._make_db(db_name="sales_db")
        db.batch_execute.side_effect = RuntimeError("permission denied")

        with self.assertRaisesRegex(
            RuntimeError, r"Could not setup users\. permission denied"
        ):
            db.create_tmp_users("tmp_dql_user", "tmp_dml_user", "s3cr3t")


if __name__ == "__main__":
    unittest.main()
