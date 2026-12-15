import unittest
from unittest.mock import MagicMock, patch

from google.cloud.alloydb.connector import IPTypes as AlloyDBIPTypes

from databases.alloydb import AlloyDB, _resolve_ip_type
from generators.models.alloydb_ai_nl import AlloyDBGenerator


class AlloyDBTest(unittest.TestCase):

    def _base_config(self, **overrides):
        cfg = {
            "db_type": "alloydb",
            "database_name": "mydb",
            "database_path": "projects/p/locations/r/clusters/c/instances/i",
            "user_name": "u",
            "password": "pw",
            "max_executions_per_minute": 60,
        }
        cfg.update(overrides)
        return cfg

    @patch("databases.alloydb.sqlalchemy.create_engine")
    @patch("databases.alloydb.get_connector")
    @patch("databases.postgres.get_adc_user_email")
    def test_adc_init(self, mock_get_email, mock_get_connector, mock_create_engine):
        mock_get_email.return_value = "dummy@google.com"
        mock_connector = MagicMock()
        mock_get_connector.return_value = mock_connector

        db_config = {
            "database_path": "projects/p/locations/l/clusters/c/instances/i",
            "database_name": "db",
            "db_type": "alloydb",
            "max_executions_per_minute": 10,
            "nl_config": {},
        }

        alloydb = AlloyDB(db_config)

        # Verify that use_adc is True (inherited from PGDB) and username derives from ADC email
        self.assertTrue(alloydb.use_adc)
        self.assertEqual(alloydb.username, "dummy@google.com")

        creator = mock_create_engine.call_args.kwargs["creator"]
        creator()
        mock_connector.connect.assert_called_once()
        _, kwargs = mock_connector.connect.call_args
        self.assertEqual(kwargs["user"], "dummy@google.com")
        self.assertTrue(kwargs["enable_iam_auth"])
        self.assertEqual(kwargs["ip_type"], AlloyDBIPTypes.PUBLIC)

    @patch("databases.alloydb.sqlalchemy.create_engine")
    @patch("databases.alloydb.get_connector")
    def test_ip_type_defaults_and_variants(self, mock_get_connector, mock_create_engine):
        cases = [
            (None, AlloyDBIPTypes.PUBLIC),
            ("", AlloyDBIPTypes.PUBLIC),
            ("   ", AlloyDBIPTypes.PUBLIC),
            ("PUBLIC", AlloyDBIPTypes.PUBLIC),
            ("private", AlloyDBIPTypes.PRIVATE),
            (" Psc ", AlloyDBIPTypes.PSC),
            (AlloyDBIPTypes.PRIVATE, AlloyDBIPTypes.PRIVATE),
        ]
        for raw, expected in cases:
            with self.subTest(raw=raw):
                mock_connector = MagicMock()
                mock_get_connector.return_value = mock_connector
                mock_create_engine.reset_mock()
                cfg = self._base_config()
                if raw is not None:
                    cfg["ip_type"] = raw
                db = AlloyDB(cfg)
                self.assertEqual(db.ip_type, expected)
                creator = mock_create_engine.call_args.kwargs["creator"]
                creator()
                mock_connector.connect.assert_called_once()
                _, kwargs = mock_connector.connect.call_args
                self.assertEqual(kwargs["ip_type"], expected)

    def test_invalid_ip_type_fails_fast_before_super_init(self):
        with patch("databases.alloydb.PGDB.__init__") as mock_super:
            with self.assertRaises(ValueError):
                AlloyDB(self._base_config(ip_type="INVALID"))
            mock_super.assert_not_called()

    def test_resolve_ip_type_non_string_rejected(self):
        with self.assertRaises(ValueError):
            _resolve_ip_type(123)

    @patch("databases.alloydb.sqlalchemy.create_engine")
    @patch("databases.alloydb.get_connector")
    def test_nl_config_missing_or_null_normalizes_to_empty(self, *_):
        db_missing = AlloyDB(self._base_config())
        self.assertEqual(db_missing.nl_config, "")

        db_null = AlloyDB(self._base_config(nl_config=None))
        self.assertEqual(db_null.nl_config, "")

        with self.assertRaises(ValueError):
            AlloyDBGenerator(db_null, {"dialect": "postgres"})

        db_set = AlloyDB(self._base_config(nl_config="my_nl_cfg"))
        gen = AlloyDBGenerator(db_set, {"dialect": "postgres"})
        self.assertEqual(gen.name, "alloydb_ai_nl")


if __name__ == "__main__":
    unittest.main()
