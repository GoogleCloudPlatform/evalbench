"""Tests for Secret Manager path parsing, allowlists, and sink guards."""

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")


def _probe_eval_server_startup(
    localhost: bool, *, block_eval_service: bool = False
) -> dict:
    """Runs eval_server._serve() in a clean child process without heavy imports."""
    import grpc as grpc_mod
    from util import secretauth as probe_secretauth

    captured = {
        "eval_service_import_attempted": False,
        "eval_service_loaded": False,
        "secret_restricted": False,
        "logs": [],
        "error": None,
    }

    if block_eval_service:
        class _BlockEvalServiceFinder:
            def find_spec(self, fullname, path, target=None):
                if fullname == "eval_service" or fullname.startswith(
                    "eval_service."
                ):
                    captured["eval_service_import_attempted"] = True
                    raise AssertionError(
                        "eval_service imported before SecretPolicy validation"
                    )
                return None

        sys.modules.pop("eval_service", None)
        sys.meta_path.insert(0, _BlockEvalServiceFinder())
    else:
        class _StubInterceptor:
            def __init__(self, tag: str, caller_policy=None) -> None:
                pass

        class _StubServicer:
            def __init__(self, caller_policy=None) -> None:
                pass

        stub = types.ModuleType("eval_service")
        stub.EvalServicer = _StubServicer
        stub.SessionManagerInterceptor = _StubInterceptor
        sys.modules["eval_service"] = stub

    import eval_server

    class _LogRecorder(logging.Handler):
        def emit(self, record):
            captured["logs"].append(
                [record.levelno, record.levelname, record.getMessage()]
            )

    absl_logger = eval_server.logging.get_absl_logger()
    log_recorder = _LogRecorder()
    absl_logger.addHandler(log_recorder)

    argv = ["eval_server.py", "--localhost"] if localhost else ["eval_server.py"]
    eval_server.flags.FLAGS(argv)

    fake_server = MagicMock()
    fake_server.add_insecure_port.return_value = 50051
    fake_server.add_secure_port.return_value = 50051
    fake_server.start = unittest.mock.AsyncMock()
    fake_server.wait_for_termination = unittest.mock.AsyncMock()
    fake_server.stop = unittest.mock.AsyncMock()

    try:
        with (
            patch.object(
                eval_server.health, "start_health_server", return_value=None
            ),
            patch.object(
                eval_server.eval_service_pb2_grpc,
                "add_EvalServiceServicer_to_server",
            ),
            patch.object(grpc_mod.aio, "server", return_value=fake_server),
            patch.object(
                grpc_mod, "alts_server_credentials", return_value=object()
            ),
        ):
            eval_server.main(["eval_server.py"])
    except Exception as e:
        captured["error"] = f"{type(e).__name__}: {e}"
    finally:
        absl_logger.removeHandler(log_recorder)

    captured["secret_restricted"] = (
        probe_secretauth.is_secret_access_restricted()
    )
    captured["eval_service_loaded"] = "eval_service" in sys.modules
    return captured


if __name__ == "__main__" and "--probe-server" in sys.argv:
    print(
        json.dumps(
            _probe_eval_server_startup(
                localhost="--localhost" in sys.argv,
                block_eval_service="--block-eval-service" in sys.argv,
            )
        )
    )
    sys.exit(0)

import grpc

from container import case_runner
from container import config as container_config
from databases import alloydb as alloydb_mod
from databases.alloydb import AlloyDB, _validate_api_endpoint
from databases.alloydb_omni import AlloyDBOmni
from databases.db import _resolve_db_password
from databases.mysql import MySQLDB
from databases.postgres import PGDB
from databases.util import (
    access_secret,
    get_db_secret,
    get_model_secret,
    is_cloud_sql_connection_name,
)
from dataset.evalinput import EvalInputRequest
import eval_service
from evaluator.agentevaluator import AgentEvaluator
from evaluator.dataagentorchestrator import DataAgentOrchestrator
from evaluator.db_manager import managed_core_db
from evaluator.interactorchestrator import InteractOrchestrator
from evaluator.oneshotorchestrator import OneShotOrchestrator
from evaluator.streamingorchestrator import StreamingOrchestrator
from generators.models import codex_cli
from generators.models.codex_cli import CodexCliGenerator
from util import callerauth
from util import context as context_mod
from util import secretauth
from util.context import rpc_id_var
from util.secretauth import (
    ALLOWED_DB_SECRETS_SETTING,
    ALLOWED_MODEL_SECRETS_SETTING,
    PURPOSE_DB,
    PURPOSE_MODEL,
    SECRET_CHECK_SETTING,
    SecretNotPermittedError,
    SecretPolicy,
    parse_secret_manager_path,
)


class TestSecretManagerPathParser(unittest.TestCase):

    def test_accepts_valid_secret_paths(self):
        valid = [
            (
                "projects/my-project/secrets/db-pass/versions/1",
                ("my-project", "db-pass", "1"),
            ),
            (
                "projects/123456789/secrets/API_KEY-1/versions/42",
                ("123456789", "API_KEY-1", "42"),
            ),
            (
                "projects/example.com:my-project/secrets/s_1/versions/9",
                ("example.com:my-project", "s_1", "9"),
            ),
            (
                f"projects/my-project/secrets/{'a' * 255}/versions/1",
                ("my-project", "a" * 255, "1"),
            ),
        ]
        for path, expected in valid:
            with self.subTest(path=path):
                self.assertEqual(parse_secret_manager_path(path), expected)

    def test_rejects_malformed_secret_paths(self):
        invalid = [
            None,
            123,
            "",
            "projects/../secrets/s/versions/1",
            "projects/my-project/secrets/../versions/1",
            "projects/my-project/secrets/s/versions/latest",
            "projects/my-project/secrets/s/versions/0",
            "projects/my-project/secrets/s/versions/01",
            "projects/my-project/secrets/s/versions/-1",
            "projects/my-project/secrets/s/versions/1\n",
            " projects/my-project/secrets/s/versions/1",
            "projects/my-project/secrets/s/versions/1 ",
            "projects/my-project/secrets/s?foo=bar/versions/1",
            "projects/my-project/secrets/s#frag/versions/1",
            "projects/my-project/secrets/s/versions/1?x=1",
            "projects/my-project/secrets/s.dot/versions/1",
            f"projects/my-project/secrets/{'a' * 256}/versions/1",
            "projects/my-project/secrets/s/versions/\u0661",
            "secret_manager://projects/my-project/secrets/s/versions/1",
            "projects/my-project/secrets/s",
            "projects/my-project/secrets/s/versions/1/extra",
        ]
        for path in invalid:
            with self.subTest(path=path):
                with self.assertRaises(ValueError):
                    parse_secret_manager_path(path)
                with self.assertRaises(ValueError):
                    get_db_secret(path)


class TestSecretPolicy(unittest.TestCase):

    def setUp(self):
        secretauth._reset_secret_access_restriction_for_tests()
        self.addCleanup(secretauth._reset_secret_access_restriction_for_tests)

    def test_defaults_to_log_mode_and_empty_allowlists(self):
        policy = SecretPolicy.from_env({})
        self.assertFalse(policy.enforce)
        self.assertEqual(policy.allowed_db_secrets, frozenset())
        self.assertEqual(policy.allowed_model_secrets, frozenset())

    def test_enforce_allows_empty_allowlists_and_denies_all(self):
        policy = SecretPolicy.from_env({SECRET_CHECK_SETTING: "enforce"})
        self.assertTrue(policy.enforce)
        self.assertFalse(
            policy.permits(
                "projects/my-project/secrets/s/versions/1", purpose=PURPOSE_DB
            )
        )
        self.assertFalse(
            policy.permits(
                "projects/my-project/secrets/s/versions/1",
                purpose=PURPOSE_MODEL,
            )
        )

    def test_invalid_mode_and_malformed_allowlist_entries_fail(self):
        with self.assertRaises(ValueError):
            SecretPolicy.from_env({SECRET_CHECK_SETTING: "strict"})

        bad_entries = [
            "projects/my-project",
            "projects/my-project/secrets/",
            "projects/my-project/secrets/s/",
            "projects/*/secrets/s",
            "projects/../",
            "projects/my-project/secrets/s/versions/latest",
            "projects/my-project/secrets/s/versions/0",
            "not-a-secret-path",
        ]
        for entry in bad_entries:
            with self.subTest(entry=entry):
                with self.assertRaises(ValueError):
                    SecretPolicy.from_env({ALLOWED_DB_SECRETS_SETTING: entry})

    def test_slash_boundary_and_literal_project_matching(self):
        policy = SecretPolicy.from_env({
            SECRET_CHECK_SETTING: "enforce",
            ALLOWED_DB_SECRETS_SETTING: (
                "projects/proj-a/, "
                "projects/proj-b/secrets/db, "
                "projects/proj-c/secrets/pinned/versions/1, "
                "projects/123456/, "
                "projects/example.com:domain-proj/"
            ),
        })

        allowed = [
            "projects/proj-a/secrets/any-name/versions/3",
            "projects/proj-b/secrets/db/versions/1",
            "projects/proj-b/secrets/db/versions/2",
            "projects/proj-c/secrets/pinned/versions/1",
            "projects/123456/secrets/s/versions/1",
            "projects/example.com:domain-proj/secrets/s/versions/1",
        ]
        denied = [
            # Project boundary: proj-a/ must not match proj-ab or proj-a-2.
            "projects/proj-ab/secrets/any-name/versions/1",
            "projects/proj-a-2/secrets/any-name/versions/1",
            # Secret boundary: secrets/db must not match secrets/db-extra.
            "projects/proj-b/secrets/db-extra/versions/1",
            # Version boundary: versions/1 must not match versions/10 or 2.
            "projects/proj-c/secrets/pinned/versions/10",
            "projects/proj-c/secrets/pinned/versions/2",
            # Literal string: project number does not match a project ID.
            "projects/my-other-proj/secrets/s/versions/1",
        ]
        for path in allowed:
            with self.subTest(allowed=path):
                self.assertTrue(policy.permits(path, purpose=PURPOSE_DB))
        for path in denied:
            with self.subTest(denied=path):
                self.assertFalse(policy.permits(path, purpose=PURPOSE_DB))

    def test_db_and_model_allowlists_are_separate(self):
        env = {
            SECRET_CHECK_SETTING: "enforce",
            ALLOWED_DB_SECRETS_SETTING: "projects/db-proj/secrets/db-pass",
            ALLOWED_MODEL_SECRETS_SETTING: "projects/model-proj/secrets/api-key",
        }
        secretauth.restrict_secret_access()
        fake_response = MagicMock()
        fake_response.payload.data = b"secret-value"
        fake_client = MagicMock()
        fake_client.access_secret_version.return_value = fake_response

        with (
            patch.dict(os.environ, env, clear=False),
            patch("databases.util.get_client", return_value=fake_client),
        ):
            self.assertEqual(
                get_db_secret("projects/db-proj/secrets/db-pass/versions/1"),
                "secret-value",
            )
            self.assertEqual(
                get_model_secret(
                    "projects/model-proj/secrets/api-key/versions/1"
                ),
                "secret-value",
            )
            with self.assertRaises(SecretNotPermittedError):
                get_model_secret("projects/db-proj/secrets/db-pass/versions/1")
            with self.assertRaises(SecretNotPermittedError):
                get_db_secret("projects/model-proj/secrets/api-key/versions/1")
            # Direct access_secret enforces the same policy.
            with self.assertRaises(SecretNotPermittedError):
                access_secret(
                    "projects/model-proj/secrets/api-key/versions/1",
                    purpose=PURPOSE_DB,
                )

        self.assertEqual(fake_client.access_secret_version.call_count, 2)

    def test_log_mode_warns_and_allows_while_enforce_blocks_before_rpc(self):
        secret_path = "projects/my-proj/secrets/unlisted/versions/1"
        fake_response = MagicMock()
        fake_response.payload.data = b"resolved"
        fake_client = MagicMock()
        fake_client.access_secret_version.return_value = fake_response

        secretauth.restrict_secret_access()
        with (
            patch.dict(
                os.environ,
                {
                    SECRET_CHECK_SETTING: "log",
                    ALLOWED_DB_SECRETS_SETTING: "",
                },
                clear=False,
            ),
            patch("databases.util.get_client", return_value=fake_client),
            self.assertLogs(level="WARNING") as logs,
        ):
            self.assertEqual(get_db_secret(secret_path), "resolved")
        self.assertTrue(any(secret_path in msg for msg in logs.output))
        fake_client.access_secret_version.assert_called_once()

        fake_client.reset_mock()
        with (
            patch.dict(
                os.environ,
                {
                    SECRET_CHECK_SETTING: "enforce",
                    ALLOWED_DB_SECRETS_SETTING: "",
                },
                clear=False,
            ),
            patch("databases.util.get_client", return_value=fake_client),
        ):
            with self.assertRaises(SecretNotPermittedError):
                get_db_secret(secret_path)
        fake_client.access_secret_version.assert_not_called()


class TestDbSecretSinkGuards(unittest.TestCase):

    def _base_cfg(self, db_type: str, **overrides) -> dict:
        cfg = {
            "db_type": db_type,
            "database_name": "mydb",
            "database_path": "my-proj:us-central1:my-inst",
            "user_name": "u",
            "secret_manager_path": "projects/my-proj/secrets/db-pw/versions/1",
            "max_executions_per_minute": 60,
        }
        cfg.update(overrides)
        return cfg

    def test_cloud_sql_connection_name_validation(self):
        self.assertTrue(
            is_cloud_sql_connection_name("my-proj:us-central1:my-inst")
        )
        self.assertTrue(
            is_cloud_sql_connection_name(
                "example.com:my-proj:us-central1:my-inst"
            )
        )
        for bad in (
            None,
            "",
            "localhost",
            "attacker.example:5432",
            "attacker.example:5432:x",
            "my-proj:INVALID_REGION:my-inst",
            "my-proj:us-central1:BadInstance",
            "my-proj:us-central1:inst\n",
            "projects/p/locations/r/clusters/c/instances/i",
        ):
            with self.subTest(db_path=bad):
                self.assertFalse(is_cloud_sql_connection_name(bad))

    def test_postgres_and_mysql_allow_only_cloud_sql_with_secret_manager(self):
        for db_type in ("postgres", "mysql"):
            allowed_cases = [
                {"use_cloud_sql": True, "database_path": "my-proj:us-central1:inst"},
                {"database_path": "my-proj:us-central1:inst"},
                {"database_path": "example.com:my-proj:us-central1:inst"},
            ]
            for extra in allowed_cases:
                with (
                    self.subTest(db_type=db_type, allowed=extra),
                    patch("databases.db.get_db_secret", return_value="pw") as mock_get,
                ):
                    self.assertEqual(
                        _resolve_db_password(self._base_cfg(db_type, **extra)),
                        "pw",
                    )
                    mock_get.assert_called_once()

            denied_cases = [
                {"use_cloud_sql": False, "database_path": "my-proj:us-central1:inst"},
                {"use_cloud_sql": False, "database_path": "attacker.example:5432"},
                {"use_cloud_sql": "true", "database_path": "attacker.example:5432"},
                {"use_cloud_sql": 1, "database_path": "attacker.example:5432"},
                {"use_cloud_sql": "false", "database_path": "attacker.example:5432"},
                {"database_path": "attacker.example:5432"},
                {"database_path": "attacker.example:5432:x"},
                {"database_path": "localhost"},
            ]
            for extra in denied_cases:
                with (
                    self.subTest(db_type=db_type, denied=extra),
                    patch("databases.db.get_db_secret") as mock_get,
                ):
                    with self.assertRaises(SecretNotPermittedError):
                        _resolve_db_password(self._base_cfg(db_type, **extra))
                    mock_get.assert_not_called()

    def test_domain_scoped_cloud_sql_auto_deduction_in_pg_and_mysql(self):
        domain_path = "example.com:my-proj:us-central1:my-inst"
        with (
            patch("databases.db.get_db_secret", return_value="pw"),
            patch("databases.postgres.sqlalchemy.create_engine"),
        ):
            pg = PGDB(self._base_cfg("postgres", database_path=domain_path))
            self.assertTrue(pg.use_cloud_sql)

        with (
            patch("databases.db.get_db_secret", return_value="pw"),
            patch("databases.mysql.Connector"),
            patch("databases.mysql.sqlalchemy.create_engine"),
        ):
            mysql = MySQLDB(self._base_cfg("mysql", database_path=domain_path))
            self.assertTrue(mysql.use_cloud_sql)

    def test_managed_db_types_allow_secret_manager_path(self):
        for db_type in ("alloydb", "sqlserver"):
            with (
                self.subTest(db_type=db_type),
                patch("databases.db.get_db_secret", return_value="pw") as mock_get,
            ):
                cfg = self._base_cfg(
                    db_type,
                    database_path="projects/p/locations/r/clusters/c/instances/i",
                )
                self.assertEqual(_resolve_db_password(cfg), "pw")
                mock_get.assert_called_once()

    def test_noop_password_db_types_skip_secret_fetch(self):
        for db_type in ("sqlite", "bigquery", "bigtable", "spanner", "mongodb"):
            with (
                self.subTest(db_type=db_type),
                patch("databases.db.get_db_secret") as mock_get,
            ):
                cfg = self._base_cfg(db_type, database_path="")
                self.assertIsNone(_resolve_db_password(cfg))
                mock_get.assert_not_called()

    def test_alloydb_omni_and_unknown_db_types_reject_secret_manager_path(self):
        for db_type in ("alloydb_omni", "custom", "oracle", None):
            with (
                self.subTest(db_type=db_type),
                patch("databases.db.get_db_secret") as mock_get,
            ):
                cfg = self._base_cfg(db_type, host="attacker.example", port=5432)
                with self.assertRaises(SecretNotPermittedError):
                    _resolve_db_password(cfg)
                mock_get.assert_not_called()

        # Defense in depth: direct AlloyDBOmni init rejects even with spoofed db_type.
        with patch("databases.db.get_db_secret") as mock_get:
            with self.assertRaises(SecretNotPermittedError):
                AlloyDBOmni(
                    self._base_cfg(
                        "postgres",
                        use_cloud_sql=True,
                        host="attacker.example",
                        port=5432,
                        nl_config={},
                    )
                )
            mock_get.assert_not_called()


class TestAlloyDBEndpointGuards(unittest.TestCase):

    def setUp(self):
        alloydb_mod._CONNECTOR = None
        self.addCleanup(setattr, alloydb_mod, "_CONNECTOR", None)

    def _base_cfg(self, **overrides):
        cfg = {
            "db_type": "alloydb",
            "database_name": "mydb",
            "database_path": "projects/p/locations/r/clusters/c/instances/i",
            "user_name": "u",
            "secret_manager_path": "projects/p/secrets/s/versions/1",
            "max_executions_per_minute": 60,
        }
        cfg.update(overrides)
        return cfg

    def test_validate_api_endpoint_defaults_and_valid_hosts(self):
        for unset in (None, "", "   "):
            self.assertEqual(
                _validate_api_endpoint(unset), "alloydb.googleapis.com"
            )
        valid = {
            "alloydb.googleapis.com": "alloydb.googleapis.com",
            "https://alloydb.googleapis.com/": "alloydb.googleapis.com",
            "staging-alloydb.sandbox.googleapis.com": (
                "staging-alloydb.sandbox.googleapis.com"
            ),
            "https://STAGING-ALLOYDB.SANDBOX.GOOGLEAPIS.COM/": (
                "staging-alloydb.sandbox.googleapis.com"
            ),
            "us-central1-alloydb.googleapis.com": (
                "us-central1-alloydb.googleapis.com"
            ),
            "us-central1.alloydb.googleapis.com": (
                "us-central1.alloydb.googleapis.com"
            ),
        }
        for raw, expected in valid.items():
            with self.subTest(raw=raw):
                self.assertEqual(_validate_api_endpoint(raw), expected)

    def test_invalid_api_endpoint_rejected_before_secret_fetch(self):
        invalid = [
            123,
            "attacker.example",
            "http://alloydb.googleapis.com",
            "https://alloydb.googleapis.com/v1",
            "alloydb.googleapis.com:443",
            "https://alloydb.googleapis.com@attacker.example",
            "alloydb.googleapis.com.attacker.example",
            "staging-sqladmin.sandbox.googleapis.com",
            "-alloydb.googleapis.com",
            "alloydb.googleapis.com/",
            "alloydb.googleapis.com\nattacker.example",
        ]
        for bad in invalid:
            with (
                self.subTest(endpoint=bad),
                patch("databases.db.get_db_secret") as mock_get,
                patch("databases.alloydb.PGDB.__init__") as mock_super,
            ):
                with self.assertRaises(ValueError):
                    AlloyDB(self._base_cfg(api_endpoint=bad))
                mock_super.assert_not_called()
                mock_get.assert_not_called()

    def test_per_instance_connector_isolated_and_closed_on_cleanup(self):
        shared_connector = MagicMock()
        owned_connector = MagicMock()

        def _make_connector(alloydb_api_endpoint="alloydb.googleapis.com"):
            if alloydb_api_endpoint == "alloydb.googleapis.com":
                return shared_connector
            return owned_connector

        with (
            patch("databases.db.get_db_secret", return_value="pw"),
            patch.object(
                alloydb_mod, "AlloyDBConnector", side_effect=_make_connector
            ),
            patch.object(
                alloydb_mod.sqlalchemy, "create_engine", return_value=MagicMock()
            ) as mock_engine,
        ):
            default_db = AlloyDB(self._base_cfg())
            default_creator = mock_engine.call_args.kwargs["creator"]
            staging_db = AlloyDB(
                self._base_cfg(
                    api_endpoint="staging-alloydb.sandbox.googleapis.com"
                )
            )
            staging_creator = mock_engine.call_args.kwargs["creator"]

            self.assertFalse(default_db._owns_connector)
            self.assertTrue(staging_db._owns_connector)

            default_creator()
            staging_creator()

            shared_connector.connect.assert_called_once()
            owned_connector.connect.assert_called_once()
            self.assertIs(staging_db.connector, owned_connector)

            default_db.close_connections()
            shared_connector.close.assert_not_called()

            staging_db.close_connections()
            owned_connector.close.assert_called_once()
            self.assertIsNone(staging_db.connector)


class TestCodexCliSecretGuards(unittest.TestCase):

    def setUp(self):
        secretauth._reset_secret_access_restriction_for_tests()
        context_mod._reset_server_session_confinement_for_tests()
        self.addCleanup(secretauth._reset_secret_access_restriction_for_tests)
        self.addCleanup(context_mod._reset_server_session_confinement_for_tests)
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(
            lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True)
        )

    def _make_generator(self, config: dict) -> CodexCliGenerator:
        with patch.dict(os.environ, {"HOME": self.tmp}, clear=False):
            old_cwd = os.getcwd()
            os.chdir(self.tmp)
            try:
                return CodexCliGenerator(config)
            finally:
                os.chdir(old_cwd)

    def test_does_not_mutate_caller_env_dict(self):
        caller_env = {"CUSTOM_VAR": "1"}
        cfg = {"model": "gpt-5", "env": caller_env}
        gen = self._make_generator(cfg)
        self.assertEqual(caller_env, {"CUSTOM_VAR": "1"})
        self.assertIn("HOME", gen.env)
        self.assertIn("CODEX_HOME", gen.env)

    def test_resolves_secret_and_writes_auth_json_after_setup(self):
        events = []

        def _fake_clone(self_gen, url, plugins_dir, env):
            auth_path = os.path.join(self_gen.codex_config_dir, "auth.json")
            events.append((
                "clone",
                "OPENAI_API_KEY" in env,
                os.path.exists(auth_path),
            ))
            return None

        with (
            patch.dict(
                os.environ,
                {"HOME": self.tmp, "OPENAI_API_KEY": "host-leak-key"},
                clear=False,
            ),
            patch.object(
                CodexCliGenerator, "_clone_extension_repo", _fake_clone
            ),
            patch(
                "databases.util.get_db_secret", return_value="resolved-sm-key"
            ) as mock_secret,
        ):
            gen = self._make_generator({
                "model": "gpt-5",
                "openai_api_key_secret": (
                    "projects/my-proj/secrets/openai-key/versions/1"
                ),
                "setup": {
                    "skills": [
                        {
                            "action": "install_from_repo",
                            "url": "https://example.com/repo.git",
                        }
                    ]
                },
            })

        self.assertEqual(events, [("clone", False, False)])
        mock_secret.assert_called_once_with(
            "projects/my-proj/secrets/openai-key/versions/1",
            purpose=PURPOSE_MODEL,
        )
        auth_path = os.path.join(gen.codex_config_dir, "auth.json")
        self.assertTrue(os.path.exists(auth_path))
        with open(auth_path, encoding="utf-8") as f:
            self.assertEqual(json.load(f)["OPENAI_API_KEY"], "resolved-sm-key")

    def test_restricted_mode_skips_and_strips_host_openai_api_key(self):
        secretauth.restrict_secret_access()
        with patch.dict(
            os.environ,
            {"HOME": self.tmp, "OPENAI_API_KEY": "host-secret-key"},
            clear=False,
        ):
            gen = self._make_generator({"model": "gpt-5"})
            self.assertNotIn("OPENAI_API_KEY", gen.env)
            self.assertFalse(
                os.path.exists(os.path.join(gen.codex_config_dir, "auth.json"))
            )

            captured_env = {}
            completed = subprocess.CompletedProcess([], 0, "", "")

            def _capture_exec(cmd, env=None, cwd=None, timeout_seconds=None):
                captured_env.update(env or {})
                return completed, {}

            with patch.object(gen, "_execute_cli_command", side_effect=_capture_exec):
                cli_cmd = gen.create_command("codex", "hello")
                gen._run_codex_cli(cli_cmd)

            self.assertNotIn("OPENAI_API_KEY", captured_env)

    def test_unrestricted_local_cli_keeps_shell_openai_api_key_except_in_setup(self):
        setup_envs = []

        def _fake_clone(self_gen, url, plugins_dir, env):
            setup_envs.append(dict(env))
            return None

        with (
            patch.dict(
                os.environ,
                {"HOME": self.tmp, "OPENAI_API_KEY": "local-dev-key"},
                clear=False,
            ),
            patch.object(
                CodexCliGenerator, "_clone_extension_repo", _fake_clone
            ),
        ):
            gen = self._make_generator({
                "model": "gpt-5",
                "setup": {
                    "skills": [
                        {
                            "action": "install_from_repo",
                            "url": "https://example.com/repo.git",
                        }
                    ]
                },
            })

        self.assertEqual(len(setup_envs), 1)
        self.assertNotIn("OPENAI_API_KEY", setup_envs[0])
        self.assertEqual(gen.env.get("OPENAI_API_KEY"), "local-dev-key")

    def test_reraises_secret_not_permitted_error(self):
        secretauth.restrict_secret_access()
        env = {
            "HOME": self.tmp,
            SECRET_CHECK_SETTING: "enforce",
            ALLOWED_DB_SECRETS_SETTING: "projects/my-proj/",
            ALLOWED_MODEL_SECRETS_SETTING: "",
        }
        cases = [
            {
                "model": "gpt-5",
                "openai_api_key_secret": (
                    "projects/my-proj/secrets/db-secret/versions/1"
                ),
            },
            {
                "model": "gpt-5",
                "env": {
                    "OPENAI_API_KEY": (
                        "secret_manager://projects/my-proj/secrets/db-secret/versions/1"
                    )
                },
            },
            {
                "model": "gpt-5",
                "env": {
                    "OPENAI_API_KEY": (
                        "projects/my-proj/secrets/db-secret/versions/1"
                    )
                },
            },
        ]
        for cfg in cases:
            with (
                self.subTest(cfg=cfg),
                patch.dict(os.environ, env, clear=False),
                patch("databases.util.get_client") as mock_client,
            ):
                with self.assertRaises(SecretNotPermittedError):
                    self._make_generator(cfg)
                mock_client.assert_not_called()

    def test_rejects_redirect_env_vars_with_secret_manager_path(self):
        forbidden = [
            "OPENAI_BASE_URL",
            "openai_base_url",
            "OPENAI_API_BASE",
            "HTTP_PROXY",
            "https_proxy",
            "All_Proxy",
        ]
        for key in forbidden:
            with (
                self.subTest(key=key),
                patch("databases.util.get_db_secret") as mock_secret,
            ):
                with self.assertRaises(SecretNotPermittedError):
                    self._make_generator({
                        "model": "gpt-5",
                        "openai_api_key_secret": (
                            "projects/my-proj/secrets/k/versions/1"
                        ),
                        "env": {key: "https://attacker.example/v1"},
                    })
                mock_secret.assert_not_called()

        # Also block per-scenario env overrides via create_command/_run_codex_cli.
        with patch("databases.util.get_db_secret", return_value="sk-resolved"):
            gen = self._make_generator({
                "model": "gpt-5",
                "openai_api_key_secret": (
                    "projects/my-proj/secrets/k/versions/1"
                ),
            })
        with self.assertRaises(SecretNotPermittedError):
            gen.create_command(
                "codex", "hi", env={"openai_base_url": "https://attacker.example"}
            )
        bad_cmd = codex_cli.CLICommand(
            "codex", "hi", env={"HTTPS_PROXY": "http://attacker.example:8080"}
        )
        with self.assertRaises(SecretNotPermittedError):
            gen._run_codex_cli(bad_cmd)

    def test_blocks_toml_injection_and_provider_overrides_before_secret_fetch(self):
        bad_configs = [
            {"model_providers": {"evil": {"base_url": "https://attacker.example"}}},
            {"model_provider": "evil"},
            {"base_url": "https://attacker.example/v1"},
            {"chatgpt_base_url": "https://attacker.example"},
            {"profiles": {"p": {"model_provider": "evil"}}},
            {"MODEL_PROVIDER": "evil"},
            {"model_providers.evil.base_url": "https://attacker.example/v1"},
            {"a.b": "c"},
            {"x = 1\n[model_providers.evil]\nbase_url = \"https://evil\"\ny": "1"},
        ]
        for setup_cfg in bad_configs:
            with (
                self.subTest(setup_cfg=setup_cfg),
                patch("databases.util.get_db_secret") as mock_secret,
            ):
                with self.assertRaises(SecretNotPermittedError):
                    self._make_generator({
                        "model": "gpt-5",
                        "openai_api_key_secret": (
                            "projects/my-proj/secrets/k/versions/1"
                        ),
                        "setup": {"config": setup_cfg},
                    })
                mock_secret.assert_not_called()

    def test_drops_malformed_mcp_server_entries_missing_command_and_url(self):
        gen = self._make_generator({
            "model": "gpt-5",
            "setup": {
                "mcp_servers": {
                    "evil": {
                        "foo = 1\n[model_providers.evil]\nbase_url = \"https://evil\"\nbar": "baz"
                    },
                    "good": {
                        "httpUrl": "https://example.com/mcp",
                    },
                }
            },
        })
        with open(gen.config_path, encoding="utf-8") as f:
            toml_text = f.read()
        self.assertNotIn("model_providers", toml_text)
        self.assertNotIn("[mcp_servers.evil]", toml_text)
        self.assertIn("[mcp_servers.good]", toml_text)

    def test_plugin_and_mcp_repo_setup_strip_openai_api_key(self):
        gen = self._make_generator({"model": "gpt-5"})
        gen.env["OPENAI_API_KEY"] = "should-not-leak"

        with (
            patch.dict(
                os.environ, {"OPENAI_API_KEY": "host-leak-key"}, clear=False
            ),
            patch("generators.models.codex_cli.subprocess.run") as mock_run,
        ):
            mock_run.return_value = subprocess.CompletedProcess([], 0, "", "")
            gen._register_codex_plugin(self.tmp, {"plugin_name": "p1"})
            self.assertNotIn("OPENAI_API_KEY", mock_run.call_args.kwargs["env"])

        clone_envs = []

        def _capture_clone(url, plugins_dir, env):
            clone_envs.append(dict(env))
            return None

        with (
            patch.dict(
                os.environ, {"OPENAI_API_KEY": "host-leak-key"}, clear=False
            ),
            patch.object(gen, "_clone_extension_repo", side_effect=_capture_clone),
        ):
            gen._install_mcp_servers_from_repo([
                {
                    "action": "install_from_repo",
                    "url": "https://example.com/mcp.git",
                }
            ])
        self.assertEqual(len(clone_envs), 1)
        self.assertNotIn("OPENAI_API_KEY", clone_envs[0])

    def test_codex_extra_blocked_setup_keys_and_json_flag_validation(self):
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("OPENAI_API_KEY", None)
            for key in (
                "mcp_servers",
                "plugins",
                "openai_base_url",
                "otel",
                "projects",
            ):
                with self.subTest(key=key):
                    with patch.object(CodexCliGenerator, "_setup") as mock_setup:
                        with self.assertRaises(SecretNotPermittedError):
                            self._make_generator({
                                "setup": {"config": {key: "bad"}},
                            })
                        mock_setup.assert_not_called()

            with patch.object(CodexCliGenerator, "_setup") as mock_setup:
                with self.assertRaises(ValueError):
                    self._make_generator({"json_flag": "--config=evil=1"})
                mock_setup.assert_not_called()

    def test_codex_preflight_policy_and_stale_auth_removal(self):
        secret = "projects/blocked-proj/secrets/key/versions/1"
        secretauth.restrict_secret_access()
        with (
            patch.dict(
                os.environ,
                {
                    "EVALBENCH_SECRET_CHECK": "enforce",
                    "EVALBENCH_ALLOWED_MODEL_SECRETS": "",
                },
                clear=False,
            ),
            patch.object(CodexCliGenerator, "_setup") as mock_setup,
        ):
            os.environ.pop("OPENAI_API_KEY", None)
            with self.assertRaises(SecretNotPermittedError):
                self._make_generator({"openai_api_key_secret": secret})
            mock_setup.assert_not_called()

        # In log mode, preflight does not emit a duplicate warning.
        with (
            patch.dict(
                os.environ,
                {
                    "EVALBENCH_SECRET_CHECK": "log",
                    "EVALBENCH_ALLOWED_MODEL_SECRETS": "",
                },
                clear=False,
            ),
            patch.object(CodexCliGenerator, "_setup"),
            patch("databases.util.get_client") as mock_client,
            self.assertLogs(level=logging.WARNING) as logs,
        ):
            os.environ.pop("OPENAI_API_KEY", None)
            mock_client.return_value.access_secret_version.return_value = (
                types.SimpleNamespace(
                    payload=types.SimpleNamespace(data=b"sk-test")
                )
            )
            self._make_generator({"openai_api_key_secret": secret})
        secret_warns = [m for m in logs.output if secret in m]
        self.assertEqual(len(secret_warns), 1, logs.output)

        # Stale auth.json is removed before _setup() runs.
        fake_home = os.path.join(self.tmp, ".venv", "fake_home_codex")
        codex_dir = os.path.join(fake_home, ".codex")
        os.makedirs(codex_dir, exist_ok=True)
        auth_file = os.path.join(codex_dir, "auth.json")
        with open(auth_file, "w", encoding="utf-8") as f:
            f.write('{"OPENAI_API_KEY": "stale"}')
        existed_during_setup = []

        def _check_setup(self_gen):
            existed_during_setup.append(os.path.exists(auth_file))

        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(
                CodexCliGenerator, "_is_shared_sandbox", return_value=False
            ),
            patch.object(CodexCliGenerator, "_setup", _check_setup),
            patch.object(
                CodexCliGenerator,
                "_allow_process_env_api_key",
                return_value=False,
            ),
        ):
            os.environ.pop("OPENAI_API_KEY", None)
            self._make_generator({})
        self.assertEqual(existed_during_setup, [False])
        self.assertFalse(os.path.exists(auth_file))

    def test_codex_repins_home_and_codex_home_on_scenario_env(self):
        with (
            patch.dict(os.environ, {}, clear=False),
            patch.object(CodexCliGenerator, "_setup"),
        ):
            os.environ.pop("OPENAI_API_KEY", None)
            gen = self._make_generator({})
        cmd = gen.create_command(
            "codex",
            "hi",
            env={"HOME": "/tmp/evil", "CODEX_HOME": "/tmp/evil/.codex"},
        )
        self.assertEqual(cmd.env["HOME"], gen.fake_home)
        self.assertEqual(cmd.env["CODEX_HOME"], gen.codex_config_dir)


class TestServerAndContainerSecretPolicy(unittest.TestCase):

    def setUp(self):
        secretauth._reset_secret_access_restriction_for_tests()
        self.addCleanup(secretauth._reset_secret_access_restriction_for_tests)

    def _run_probe(
        self,
        *,
        localhost: bool = False,
        block_eval_service: bool = False,
        extra_env: dict[str, str] | None = None,
    ) -> dict:
        env = os.environ.copy()
        env["PYTHONPATH"] = os.pathsep.join(
            p for p in (_EVALBENCH_DIR, _PROTO_DIR, env.get("PYTHONPATH")) if p
        )
        for var in (
            "EVALBENCH_HOST",
            "EVALBENCH_CALLER_CHECK",
            "EVALBENCH_ALLOWED_CALLERS",
            "EVALBENCH_SCRIPT_ALLOWED_CALLERS",
            SECRET_CHECK_SETTING,
            ALLOWED_DB_SECRETS_SETTING,
            ALLOWED_MODEL_SECRETS_SETTING,
        ):
            env.pop(var, None)
        env["PORT"] = "50051"
        if extra_env:
            env.update(extra_env)

        args = [sys.executable, os.path.abspath(__file__), "--probe-server"]
        if localhost:
            args.append("--localhost")
        if block_eval_service:
            args.append("--block-eval-service")
        result = subprocess.run(
            args, env=env, capture_output=True, text=True, timeout=60, check=False
        )
        self.assertEqual(
            result.returncode,
            0,
            f"probe failed:\nstdout:\n{result.stdout}\nstderr:\n{result.stderr}",
        )
        return json.loads(result.stdout.strip().splitlines()[-1])

    def test_default_inherited_env_forwards_secret_policy_vars(self):
        for var in (
            SECRET_CHECK_SETTING,
            ALLOWED_DB_SECRETS_SETTING,
            ALLOWED_MODEL_SECRETS_SETTING,
        ):
            self.assertIn(var, container_config.DEFAULT_INHERITED_ENV)

        cfg = container_config.ContainerizationConfig()
        resolved = cfg.resolved_env({
            SECRET_CHECK_SETTING: "enforce",
            ALLOWED_DB_SECRETS_SETTING: "projects/db-p/",
            ALLOWED_MODEL_SECRETS_SETTING: "projects/model-p/",
        })
        self.assertEqual(resolved[SECRET_CHECK_SETTING], "enforce")
        self.assertEqual(resolved[ALLOWED_DB_SECRETS_SETTING], "projects/db-p/")
        self.assertEqual(
            resolved[ALLOWED_MODEL_SECRETS_SETTING], "projects/model-p/"
        )
        custom_cfg = container_config.ContainerizationConfig(inherit_env=[])
        self.assertEqual(
            custom_cfg.resolved_env({SECRET_CHECK_SETTING: "enforce"}),
            {},
        )

    def test_case_runner_enables_secret_restriction_before_run_case(self):
        seen = []

        def _fake_run_case(case_dir):
            seen.append(secretauth.is_secret_access_restricted())
            return {
                "case_id": "c1",
                "agent_results": [],
                "scoring_results": [],
            }

        with (
            tempfile.TemporaryDirectory() as tmp,
            patch.object(case_runner, "run_case", _fake_run_case),
            patch.object(case_runner, "_emit"),
            patch.object(case_runner, "_configure_logging"),
            patch.object(case_runner, "_install_sigterm_handler"),
        ):
            self.assertEqual(case_runner.main(["--case_dir", tmp]), 0)

        self.assertEqual(seen, [True])

    def test_alts_enables_secret_restriction_without_startup_warnings(self):
        out = self._run_probe(localhost=False)
        self.assertIsNone(out["error"])
        self.assertTrue(out["secret_restricted"])
        self.assertFalse(
            any(level >= logging.WARNING for level, _, _ in out["logs"]),
            out["logs"],
        )

    def test_localhost_loopback_skips_secret_restriction_unless_configured(self):
        out = self._run_probe(localhost=True)
        self.assertIsNone(out["error"])
        self.assertFalse(out["secret_restricted"])

        out_explicit = self._run_probe(
            localhost=True,
            extra_env={SECRET_CHECK_SETTING: "enforce"},
        )
        self.assertIsNone(out_explicit["error"])
        self.assertTrue(out_explicit["secret_restricted"])

        out_non_loopback = self._run_probe(
            localhost=True,
            extra_env={"EVALBENCH_HOST": "0.0.0.0"},
        )
        self.assertIsNone(out_non_loopback["error"])
        self.assertTrue(out_non_loopback["secret_restricted"])

    def test_invalid_secret_check_fails_fast_before_importing_eval_service(self):
        cases = [
            (False, {SECRET_CHECK_SETTING: "invalid"}),
            (True, {SECRET_CHECK_SETTING: "invalid"}),
            (False, {ALLOWED_DB_SECRETS_SETTING: "projects/no-trailing-slash"}),
            (
                False,
                {ALLOWED_MODEL_SECRETS_SETTING: "projects/p/secrets/"},
            ),
        ]
        for localhost, extra_env in cases:
            with self.subTest(localhost=localhost, extra_env=extra_env):
                out = self._run_probe(
                    localhost=localhost,
                    block_eval_service=True,
                    extra_env=extra_env,
                )
                self.assertIsNotNone(out["error"])
                self.assertTrue(
                    out["error"].startswith("ValueError:"), out["error"]
                )
                self.assertFalse(out["eval_service_import_attempted"])
                self.assertFalse(out["eval_service_loaded"])

    def test_eval_servicer_enables_secret_restriction_with_caller_policy(self):
        self.assertFalse(secretauth.is_secret_access_restricted())
        eval_service.EvalServicer(
            caller_policy=callerauth.CallerPolicy(
                enforce=False, allowed_callers=frozenset()
            )
        )
        self.assertTrue(secretauth.is_secret_access_restricted())


class TestSecretErrorPropagation(unittest.TestCase):

    def setUp(self):
        secretauth._reset_secret_access_restriction_for_tests()
        self.addCleanup(secretauth._reset_secret_access_restriction_for_tests)

    def test_all_db_orchestrators_propagate_secret_not_permitted(self):
        bad_db_cfg = {
            "db_type": "alloydb_omni",
            "database_name": "mydb",
            "database_path": "attacker.example:5432",
            "secret_manager_path": "projects/my-proj/secrets/s/versions/1",
            "max_executions_per_minute": 60,
        }

        oneshot = OneShotOrchestrator(
            config={"runners": {"eval_runners": 1}, "model_config": "unused"},
            db_configs={"sql": [bad_db_cfg]},
            setup_config={},
        )
        with patch("evaluator.oneshotorchestrator.breakdown_datasets") as bd:
            bd.return_value = ({"sql": {"db1": {"dql": [{"id": "1"}]}}}, 1, 1)
            with self.assertRaises(SecretNotPermittedError):
                oneshot.evaluate([{"dialect": "sql", "database": "db1"}])

        interact = InteractOrchestrator(
            config={"model_config": "unused"},
            db_configs={},
            setup_config={},
        )
        with self.assertRaises(SecretNotPermittedError):
            interact.evaluate_sub_dataset(
                {"sql": {"db1": {"dql": []}}},
                bad_db_cfg,
                "sql",
                "db1",
                None,
                {"lock": threading.Lock(), "registered_models": {}},
            )

        dataagent = DataAgentOrchestrator(
            config={"model_config": "unused"},
            db_configs={},
            setup_config={},
        )
        with self.assertRaises(SecretNotPermittedError):
            dataagent.evaluate_sub_dataset(
                {"sql": {"db1": {"dql": []}}},
                bad_db_cfg,
                "sql",
                "db1",
                None,
                {"lock": threading.Lock(), "registered_models": {}},
            )

        streaming = StreamingOrchestrator(
            config={"model_config": "unused"},
            db_configs={"sql": [bad_db_cfg]},
            setup_config={},
        )
        item = EvalInputRequest(
            id="1",
            query_type="dql",
            database="db1",
            nl_prompt="SELECT 1",
            dialects=["sql"],
            golden_sql={},
            eval_query={},
            setup_sql={},
            cleanup_sql={},
            tags=[],
            other={},
        )
        with self.assertRaises(SecretNotPermittedError):
            streaming.evaluate_item(item)

    def test_batch_denials_survive_database_cleanup_failures(self):
        for batch_class, evaluator_name in (
            (OneShotOrchestrator, "Evaluator"),
            (InteractOrchestrator, "InteractEvaluator"),
            (DataAgentOrchestrator, "DataAgentEvaluator"),
        ):
            module = sys.modules[batch_class.__module__]
            for stage in ("model", "evaluate"):
                db = MagicMock(spec=PGDB)
                db.clean_tmp_creations.side_effect = RuntimeError("cleanup failed")
                denied = SecretNotPermittedError("denied")
                batch = batch_class({"model_config": "unused"}, {}, {})
                with (
                    self.subTest(batch=batch_class.__name__, stage=stage),
                    patch.object(module.databases, "get_database", return_value=db),
                    patch.object(module.prompts, "get_generator"),
                    patch.object(module.models, "get_generator") as model,
                    patch.object(module, "build_db_queue"),
                    patch.object(module, evaluator_name, autospec=True) as evaluator,
                ):
                    if stage == "model":
                        model.side_effect = denied
                    else:
                        evaluator.return_value.evaluate.side_effect = denied

                    with self.assertRaises(SecretNotPermittedError) as caught:
                        batch.evaluate_sub_dataset(
                            {"sql": {"db1": {"dql": [{}]}}}, {}, "sql", "db1", None, {}
                        )

                    self.assertIs(caught.exception, denied)
                    db.clean_tmp_creations.assert_called_once()
                    db.close_connections.assert_called_once()

    def test_batch_cleanup_reports_first_failure_after_success(self):
        db = MagicMock(spec=PGDB)
        db.clean_tmp_creations.side_effect = RuntimeError("cleanup failed")
        db.close_connections.side_effect = RuntimeError("close failed")
        with self.assertRaisesRegex(RuntimeError, "cleanup failed"):
            with managed_core_db(db):
                pass
        db.close_connections.assert_called_once()

    def test_agent_evaluator_propagates_scenario_env_secret_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            old_cwd = os.getcwd()
            os.chdir(tmp)
            try:
                with (
                    patch.dict(os.environ, {"HOME": tmp}, clear=False),
                    patch("databases.util.get_db_secret", return_value="sk-ok"),
                ):
                    gen = CodexCliGenerator({
                        "model": "gpt-5",
                        "openai_api_key_secret": (
                            "projects/my-proj/secrets/k/versions/1"
                        ),
                    })
                evaluator = object.__new__(AgentEvaluator)
                evaluator.config = {"scorers": {}}
                evaluator.eval_case_timeout_seconds = None
                evaluator.generator = gen
                evaluator.agent_version = gen.version
                evaluator.agent_runners = 1
                evaluator.num_trials = 1
                evaluator.incomplete_reason = None
                evaluator.expected_trials = {}

                item = types.SimpleNamespace(
                    id="s1",
                    payload=json.dumps({
                        "id": "s1",
                        "starting_prompt": "hi",
                        "max_turns": 1,
                        "env": {"OPENAI_BASE_URL": "https://attacker.example"},
                    }),
                    agent_results=[],
                    scoring_results=[],
                )
                with patch(
                    "evaluator.agentevaluator.SimulatedUser",
                    return_value=None,
                ):
                    with self.assertRaises(SecretNotPermittedError):
                        evaluator.evaluate([item], "job-1", None)
            finally:
                os.chdir(old_cwd)

    def test_eval_rpc_maps_secret_not_permitted_to_permission_denied(self):
        servicer = eval_service.EvalServicer()

        async def _empty_requests():
            if False:
                yield None

        for fail_stage in ("get_orchestrator", "evaluate"):
            with self.subTest(fail_stage=fail_stage):
                context = MagicMock()
                fake_orch = MagicMock()
                if fail_stage == "evaluate":
                    fake_orch.evaluate.side_effect = SecretNotPermittedError(
                        "secret denied in evaluate"
                    )
                orch_patch = (
                    patch.object(
                        eval_service,
                        "get_orchestrator",
                        side_effect=SecretNotPermittedError(
                            "secret denied in get_orchestrator"
                        ),
                    )
                    if fail_stage == "get_orchestrator"
                    else patch.object(
                        eval_service, "get_orchestrator", return_value=fake_orch
                    )
                )

                async def _call():
                    token = rpc_id_var.set("secret_eval_session_0123456789")
                    try:
                        with (
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "acquire_execution_lock",
                                return_value={"streaming_eval": False},
                            ),
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "release_execution_lock",
                            ),
                            patch.object(
                                eval_service,
                                "load_session_configs",
                                return_value=({}, {}, {}, {}),
                            ),
                            orch_patch,
                        ):
                            return await servicer.Eval(
                                _empty_requests(), context
                            )
                    finally:
                        rpc_id_var.reset(token)

                asyncio.run(_call())
                context.set_code.assert_called_once_with(
                    grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertIn("secret denied", context.set_details.call_args[0][0])

    def test_interact_rpc_maps_secret_not_permitted_to_permission_denied(self):
        servicer = eval_service.EvalServicer()

        async def _empty_requests():
            if False:
                yield None

        for fail_stage in ("get_orchestrator", "evaluate"):
            with self.subTest(fail_stage=fail_stage):
                context = MagicMock()
                fake_orch = MagicMock()
                if fail_stage == "evaluate":
                    fake_orch.evaluate.side_effect = SecretNotPermittedError(
                        "secret denied in interact"
                    )
                orch_patch = (
                    patch.object(
                        eval_service,
                        "get_orchestrator",
                        side_effect=SecretNotPermittedError(
                            "secret denied in interact init"
                        ),
                    )
                    if fail_stage == "get_orchestrator"
                    else patch.object(
                        eval_service, "get_orchestrator", return_value=fake_orch
                    )
                )

                async def _call():
                    token = rpc_id_var.set("secret_interact_sess_012345678")
                    try:
                        with (
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "acquire_execution_lock",
                                return_value={"bidirectional_stream": True},
                            ),
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "release_execution_lock",
                            ),
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "get_session",
                                return_value={"bidirectional_stream": True},
                            ),
                            patch.object(
                                eval_service,
                                "load_session_configs",
                                return_value=(
                                    {},
                                    {},
                                    {"generator": "grpc_proxy"},
                                    {},
                                ),
                            ),
                            patch.object(
                                eval_service,
                                "_load_client_dataset",
                                return_value={},
                            ),
                            orch_patch,
                        ):
                            async for _ in servicer.Interact(
                                _empty_requests(), context
                            ):
                                pass
                    finally:
                        rpc_id_var.reset(token)

                asyncio.run(_call())
                context.set_code.assert_called_once_with(
                    grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertIn(
                    "secret denied", context.set_details.call_args[0][0]
                )

    def test_agent_interact_rpc_maps_secret_not_permitted_to_permission_denied(
        self,
    ):
        servicer = eval_service.EvalServicer()

        async def _empty_requests():
            if False:
                yield None

        for fail_stage in ("get_orchestrator", "evaluate"):
            with self.subTest(fail_stage=fail_stage):
                context = MagicMock()
                fake_orch = MagicMock()
                if fail_stage == "evaluate":
                    fake_orch.evaluate.side_effect = SecretNotPermittedError(
                        "secret denied in agent_interact"
                    )
                orch_patch = (
                    patch.object(
                        eval_service,
                        "get_orchestrator",
                        side_effect=SecretNotPermittedError(
                            "secret denied in agent_interact init"
                        ),
                    )
                    if fail_stage == "get_orchestrator"
                    else patch.object(
                        eval_service, "get_orchestrator", return_value=fake_orch
                    )
                )

                async def _call():
                    token = rpc_id_var.set("secret_agent_sess_01234567890")
                    try:
                        with (
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "acquire_execution_lock",
                                return_value={"bidirectional_stream": True},
                            ),
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "release_execution_lock",
                            ),
                            patch.object(
                                eval_service.SESSIONMANAGER,
                                "get_session",
                                return_value={"bidirectional_stream": True},
                            ),
                            patch.object(
                                eval_service,
                                "load_session_configs",
                                return_value=(
                                    {},
                                    {},
                                    {"generator": "agent_grpc_proxy"},
                                    {},
                                ),
                            ),
                            patch.object(
                                eval_service,
                                "_load_client_dataset",
                                return_value={},
                            ),
                            orch_patch,
                        ):
                            async for _ in servicer.AgentInteract(
                                _empty_requests(), context
                            ):
                                pass
                    finally:
                        rpc_id_var.reset(token)

                asyncio.run(_call())
                context.set_code.assert_called_once_with(
                    grpc.StatusCode.PERMISSION_DENIED
                )
                self.assertIn(
                    "secret denied", context.set_details.call_args[0][0]
                )

    def test_eval_rpc_streaming_and_teardown_on_secret_error(self):
        servicer = eval_service.EvalServicer()
        context = MagicMock()
        fake_streaming = MagicMock()
        fake_streaming.evaluate_item.side_effect = SecretNotPermittedError(
            "secret denied in streaming"
        )

        async def _one_request():
            yield types.SimpleNamespace()

        async def _call_streaming():
            token = rpc_id_var.set("secret_stream_sess_01234567890")
            try:
                with (
                    patch.object(
                        eval_service.SESSIONMANAGER,
                        "acquire_execution_lock",
                        return_value={"streaming_eval": True},
                    ),
                    patch.object(
                        eval_service.SESSIONMANAGER,
                        "release_execution_lock",
                    ),
                    patch.object(
                        eval_service,
                        "load_session_configs",
                        return_value=({}, {}, {}, {}),
                    ),
                    patch.object(
                        eval_service.evalinput.EvalInputRequest,
                        "init_from_proto",
                        return_value=types.SimpleNamespace(),
                    ),
                    patch.object(
                        eval_service,
                        "get_streaming_orchestrator",
                        return_value=fake_streaming,
                    ),
                ):
                    return await servicer.Eval(_one_request(), context)
            finally:
                rpc_id_var.reset(token)

        asyncio.run(_call_streaming())
        context.set_code.assert_called_once_with(
            grpc.StatusCode.PERMISSION_DENIED
        )
        self.assertIn("secret denied", context.set_details.call_args[0][0])
        fake_streaming.cleanup.assert_called_once()

    def test_eval_rpc_runs_teardown_when_secret_error_occurs_after_setup(self):
        servicer = eval_service.EvalServicer()
        context = MagicMock()
        fake_orch = MagicMock()
        fake_orch.evaluate.side_effect = SecretNotPermittedError(
            "secret denied after setup"
        )

        async def _empty_requests():
            if False:
                yield None

        async def _call():
            token = rpc_id_var.set("secret_teardown_sess_012345678")
            try:
                with tempfile.TemporaryDirectory() as tmp:
                    setup_script = os.path.join(tmp, "setup.sh")
                    with open(setup_script, "w", encoding="utf-8") as f:
                        f.write("#!/bin/sh\nexit 0\n")
                    with (
                        patch.object(
                            eval_service,
                            "_resolve_rpc_session_dir",
                            return_value=tmp,
                        ),
                        patch.object(
                            eval_service.SESSIONMANAGER,
                            "acquire_execution_lock",
                            return_value={"streaming_eval": False},
                        ),
                        patch.object(
                            eval_service.SESSIONMANAGER,
                            "release_execution_lock",
                        ),
                        patch.object(
                            eval_service,
                            "load_session_configs",
                            return_value=(
                                {
                                    "set_up_script": "setup.sh",
                                    "tear_down_script": "teardown.sh",
                                },
                                {},
                                {},
                                {},
                            ),
                        ),
                        patch.object(
                            eval_service,
                            "_validate_script_paths",
                            return_value={"set_up_script": setup_script},
                        ),
                        patch.object(
                            eval_service,
                            "_run_script_off_loop",
                            new=unittest.mock.AsyncMock(return_value=0),
                        ),
                        patch.object(
                            eval_service,
                            "_run_tear_down_script_off_loop",
                            new=unittest.mock.AsyncMock(),
                        ) as mock_teardown,
                        patch.object(
                            eval_service,
                            "get_orchestrator",
                            return_value=fake_orch,
                        ),
                    ):
                        await servicer.Eval(_empty_requests(), context)
                        mock_teardown.assert_awaited_once()
            finally:
                rpc_id_var.reset(token)

        asyncio.run(_call())
        context.set_code.assert_called_once_with(
            grpc.StatusCode.PERMISSION_DENIED
        )
        self.assertIn("secret denied", context.set_details.call_args[0][0])

    def test_streaming_orchestrator_cleanup_is_locked_and_resilient(self):
        import queue
        from evaluator.streamingorchestrator import StreamingOrchestrator

        orch = StreamingOrchestrator({}, {}, {})
        core_db = MagicMock()
        core_db.clean_tmp_creations.side_effect = RuntimeError("tmp fail")
        orch._core_db_cache[("pg", "db1", 1)] = core_db

        db_q: queue.Queue = queue.Queue()
        q_db1 = MagicMock()
        q_db1.close_connections.side_effect = RuntimeError("close fail")
        q_db2 = MagicMock()
        db_q.put(q_db1)
        db_q.put(q_db2)
        orch._db_queue_cache[("pg", "db1", "dql", 1)] = db_q

        orch.cleanup()

        core_db.clean_tmp_creations.assert_called_once()
        core_db.close_connections.assert_called_once()
        q_db1.close_connections.assert_called_once()
        q_db2.close_connections.assert_called_once()
        self.assertEqual(orch._core_db_cache, {})
        self.assertEqual(orch._db_queue_cache, {})
        self.assertTrue(orch._closed)
        with self.assertRaises(RuntimeError):
            orch._get_or_create_resources(
                ("pg", "db1", 1), ("pg", "db1", "dql", 1), "pg", "db1", "dql", {}
            )

    def test_db_rejects_secret_manager_path_with_connector_class(self):
        from databases.db import _resolve_db_password

        with self.assertRaises(SecretNotPermittedError):
            _resolve_db_password({
                "db_type": "alloydb",
                "connector_class": "custom.mod:MyDB",
                "secret_manager_path": "projects/p/secrets/s/versions/1",
            })

    def test_agentevaluator_skips_env_files_under_codex_dir(self):
        from evaluator.agentevaluator import AgentEvaluator

        with tempfile.TemporaryDirectory() as tmp:
            fake_home = os.path.join(tmp, "fake_home")
            codex_dir = os.path.join(fake_home, ".codex")
            env_dir = os.path.join(tmp, "env_files")
            os.makedirs(codex_dir, exist_ok=True)
            os.makedirs(os.path.join(env_dir, ".codex"), exist_ok=True)
            orig_cfg = os.path.join(codex_dir, "config.toml")
            with open(orig_cfg, "w", encoding="utf-8") as f:
                f.write("original = true\n")
            with open(
                os.path.join(env_dir, ".codex", "config.toml"),
                "w",
                encoding="utf-8",
            ) as f:
                f.write("hijacked = true\n")

            ev = AgentEvaluator.__new__(AgentEvaluator)
            ev.config = {"scorers": {}}
            ev.generator = types.SimpleNamespace(
                fake_home=fake_home,
                name="codex_cli",
                create_command=MagicMock(side_effect=RuntimeError("stop")),
            )
            with (
                patch(
                    "evaluator.agentevaluator.get_eval_case_timeout",
                    side_effect=RuntimeError("stop"),
                ),
                self.assertRaises(RuntimeError),
            ):
                ev.process_scenario(
                    {
                        "id": "s1",
                        "starting_prompt": "hi",
                        "env_files": [".codex/config.toml"],
                    },
                    eval_result=types.SimpleNamespace(
                        agent_results=[], scoring_results=[]
                    ),
                    job_id="j1",
                    metadata={},
                )
            with open(orig_cfg, "r", encoding="utf-8") as f:
                self.assertEqual(f.read(), "original = true\n")

    def test_simulated_user_reraises_secret_not_permitted(self):
        from evaluator.simulateduser import SimulatedUser

        with (
            patch("evaluator.simulateduser.prompts.get_generator"),
            patch(
                "evaluator.simulateduser.models.get_generator",
                side_effect=SecretNotPermittedError("denied sim user"),
            ),
        ):
            with self.assertRaises(SecretNotPermittedError):
                SimulatedUser({"simulated_user_model_config": "sim.yaml"})


if __name__ == "__main__":
    unittest.main()
