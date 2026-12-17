"""Tests for server-mode environment allowlisting in run_script."""

import os
import shutil
import tempfile
import unittest
import uuid
from unittest.mock import patch

import grpc
import yaml

import eval_service
from evalproto import eval_config_pb2, eval_request_pb2, eval_service_pb2_grpc
from util import get_SessionManager, scriptrunner


class TestServerScriptEnvNames(unittest.TestCase):

    def test_defaults_include_base_vars_only(self):
        names = scriptrunner.server_script_env_names({})
        self.assertEqual(names, scriptrunner.DEFAULT_SERVER_SCRIPT_ENV_VARS)
        for required in (
            "PATH",
            "HOME",
            "VIRTUAL_ENV",
            "PYTHONPATH",
            "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION",
            "CLOUDSDK_CONFIG",
            "GCLOUD_CONFIG",
            "GOOGLE_CLOUD_PROJECT",
            "GOOGLE_CLOUD_LOCATION",
            "EVAL_GCP_PROJECT_ID",
            "EVAL_GCP_PROJECT_REGION",
            "UV_CACHE_DIR",
            "TMPDIR",
            "LANG",
            "LC_ALL",
        ):
            self.assertIn(required, names)
        for opt_in_or_secret in (
            "EVAL_DB_PASSWORD",
            "GOOGLE_APPLICATION_CREDENTIALS",
            "CLOUDSDK_AUTH_CREDENTIAL_FILE_OVERRIDE",
            "EVAL_DATAFORM_SETUP_ENV_FILES_DIR",
            scriptrunner.SCRIPT_ENV_VARS_SETTING,
        ):
            self.assertNotIn(opt_in_or_secret, names)

    def test_adds_extra_vars_from_setting_on_top_of_base(self):
        names = scriptrunner.server_script_env_names({
            scriptrunner.SCRIPT_ENV_VARS_SETTING: " FOO_VAR ,, BAR_VAR , ",
        })
        self.assertTrue(
            scriptrunner.DEFAULT_SERVER_SCRIPT_ENV_VARS.issubset(names)
        )
        self.assertIn("FOO_VAR", names)
        self.assertIn("BAR_VAR", names)
        self.assertNotIn("", names)


class TestBuildScriptEnv(unittest.TestCase):

    def test_none_allowlist_copies_all_vars_for_cli(self):
        source = {
            "PATH": "/usr/bin",
            "EVAL_DB_PASSWORD": "secret",
            "CUSTOM_CLI_VAR": "1",
        }
        result = scriptrunner.build_script_env(
            source, allowed_env_names=None, env_updates={"EXTRA": "2"}
        )
        self.assertEqual(result["EVAL_DB_PASSWORD"], "secret")
        self.assertEqual(result["CUSTOM_CLI_VAR"], "1")
        self.assertEqual(result["EXTRA"], "2")
        self.assertNotIn("EXTRA", source)

    def test_allowlist_strips_unlisted_vars_and_applies_updates(self):
        source = {
            "PATH": "/usr/bin",
            "EVAL_GCP_PROJECT_ID": "proj-1",
            "EVAL_DB_PASSWORD": "secret",
            "OTHER_SERVER_SECRET": "top-secret",
        }
        result = scriptrunner.build_script_env(
            source,
            allowed_env_names={"PATH", "EVAL_GCP_PROJECT_ID", "MISSING_VAR"},
            env_updates={"SCENARIO_ID": "s1"},
        )
        self.assertEqual(
            result,
            {
                "PATH": "/usr/bin",
                "EVAL_GCP_PROJECT_ID": "proj-1",
                "SCENARIO_ID": "s1",
            },
        )


class TestRunScriptSubprocessEnv(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.out_file = os.path.join(self.tmp, "captured_env.txt")
        self.script = os.path.join(self.tmp, "dump_env.sh")
        with open(self.script, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                f'cat > "{self.out_file}" <<EOF\n'
                'EVAL_GCP_PROJECT_ID=${EVAL_GCP_PROJECT_ID-UNSET}\n'
                'EXTRA_OPT_IN=${EXTRA_OPT_IN-UNSET}\n'
                'EVAL_DB_PASSWORD=${EVAL_DB_PASSWORD-UNSET}\n'
                'UNLISTED_SECRET=${UNLISTED_SECRET-UNSET}\n'
                "EOF\n"
            )
        os.chmod(self.script, 0o755)

    def _read_captured(self) -> dict[str, str]:
        with open(self.out_file, encoding="utf-8") as f:
            return dict(
                line.strip().split("=", 1) for line in f if "=" in line
            )

    def test_server_allowlist_strips_unlisted_vars_in_real_bash(self):
        with patch.dict(
            os.environ,
            {
                "EVAL_GCP_PROJECT_ID": "demo-proj",
                "EXTRA_OPT_IN": "allowed-value",
                "EVAL_DB_PASSWORD": "db-password-secret",
                "UNLISTED_SECRET": "must-not-leak",
                scriptrunner.SCRIPT_ENV_VARS_SETTING: "EXTRA_OPT_IN",
            },
        ):
            rc = scriptrunner.run_script(
                self.script,
                self.tmp,
                "setup",
                allowed_env_names=scriptrunner.server_script_env_names(),
            )
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._read_captured(),
            {
                "EVAL_GCP_PROJECT_ID": "demo-proj",
                "EXTRA_OPT_IN": "allowed-value",
                "EVAL_DB_PASSWORD": "UNSET",
                "UNLISTED_SECRET": "UNSET",
            },
        )

    def test_cli_default_keeps_full_environment(self):
        with patch.dict(
            os.environ,
            {
                "EVAL_GCP_PROJECT_ID": "demo-proj",
                "EXTRA_OPT_IN": "cli-value",
                "EVAL_DB_PASSWORD": "db-password-secret",
                "UNLISTED_SECRET": "visible-in-cli",
            },
        ):
            rc = scriptrunner.run_script(self.script, self.tmp, "setup")
        self.assertEqual(rc, 0)
        self.assertEqual(
            self._read_captured(),
            {
                "EVAL_GCP_PROJECT_ID": "demo-proj",
                "EXTRA_OPT_IN": "cli-value",
                "EVAL_DB_PASSWORD": "db-password-secret",
                "UNLISTED_SECRET": "visible-in-cli",
            },
        )


class TestEvalServiceScriptEnvAllowlist(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.session_id = uuid.uuid4().hex
        self.addCleanup(get_SessionManager().delete_session, self.session_id)
        patcher = patch.object(
            eval_service, "SESSION_RESOURCES_PATH", self.tmp
        )
        patcher.start()
        self.addCleanup(patcher.stop)

        self.server = grpc.aio.server(interceptors=[
            eval_service.SessionManagerInterceptor(
                "SessionManagerInterceptor"
            )
        ])
        eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
            eval_service.EvalServicer(), self.server
        )
        port = self.server.add_insecure_port("127.0.0.1:0")
        await self.server.start()
        self.channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
        self.stub = eval_service_pb2_grpc.EvalServiceStub(self.channel)

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)

    def _write_env_dump_script(self, filename: str, out_file: str) -> str:
        session_dir = os.path.join(self.tmp, self.session_id)
        os.makedirs(session_dir, exist_ok=True)
        script = os.path.join(session_dir, filename)
        with open(script, "w", encoding="utf-8") as f:
            f.write(
                "#!/bin/bash\n"
                f'printf "PROJ=%s\\nOPT=%s\\nDBPW=%s\\n" '
                '"${EVAL_GCP_PROJECT_ID-UNSET}" '
                '"${EXTRA_SCRIPT_VAR-UNSET}" '
                '"${EVAL_DB_PASSWORD-UNSET}" '
                f'> "{out_file}"\n'
            )
        os.chmod(script, 0o755)
        return script

    async def test_eval_setup_script_strips_unlisted_server_env(self):
        out_file = os.path.join(self.tmp, "setup_env.txt")
        setup_script = self._write_env_dump_script("setup.sh", out_file)

        req = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.safe_dump(
                {"set_up_script": setup_script}
            ).encode("utf-8")
        )
        metadata = [("client-rpc-id", self.session_id)]
        await self.stub.EvalConfig(req, metadata=metadata)

        async def _empty_stream():
            if False:
                yield eval_request_pb2.EvalInputRequest()

        with (
            patch.dict(
                os.environ,
                {
                    "EVAL_GCP_PROJECT_ID": "srv-proj",
                    "EXTRA_SCRIPT_VAR": "opt-in-ok",
                    "EVAL_DB_PASSWORD": "secret-password",
                    scriptrunner.SCRIPT_ENV_VARS_SETTING: "EXTRA_SCRIPT_VAR",
                },
            ),
            patch.object(
                eval_service,
                "get_orchestrator",
                side_effect=eval_service.EmptyEvalResultError("stop after setup"),
            ),
        ):
            call = self.stub.Eval(_empty_stream(), metadata=metadata)
            self.assertEqual(
                await call.code(), grpc.StatusCode.FAILED_PRECONDITION
            )

        with open(out_file, encoding="utf-8") as f:
            captured = f.read()
        self.assertIn("PROJ=srv-proj\n", captured)
        self.assertIn("OPT=opt-in-ok\n", captured)
        self.assertIn("DBPW=UNSET\n", captured)

    def test_run_tear_down_script_strips_unlisted_server_env(self):
        out_file = os.path.join(self.tmp, "teardown_env.txt")
        teardown_script = self._write_env_dump_script("teardown.sh", out_file)
        session_dir = os.path.join(self.tmp, self.session_id)

        with patch.dict(
            os.environ,
            {
                "EVAL_GCP_PROJECT_ID": "srv-proj",
                "EXTRA_SCRIPT_VAR": "opt-in-ok",
                "EVAL_DB_PASSWORD": "secret-password",
                scriptrunner.SCRIPT_ENV_VARS_SETTING: "EXTRA_SCRIPT_VAR",
            },
        ):
            eval_service._run_tear_down_script(
                {"tear_down_script": teardown_script}, session_dir
            )

        with open(out_file, encoding="utf-8") as f:
            captured = f.read()
        self.assertIn("PROJ=srv-proj\n", captured)
        self.assertIn("OPT=opt-in-ok\n", captured)
        self.assertIn("DBPW=UNSET\n", captured)


if __name__ == "__main__":
    unittest.main()
