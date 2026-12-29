import os
import shutil
import tempfile
import unittest
from unittest.mock import MagicMock, patch
from dataset.evalgeminicliinput import EvalGeminiCliRequest
from evaluator.agentevaluator import AgentEvaluator
from generators.models.agent_cli import AgentCliGenerator
from mp.mprunner import MPRunner
from util.safepath import CONFINEMENT_ERRORS
from util.secretauth import SecretNotPermittedError


class TestAgentEvaluatorShutdown(unittest.TestCase):

    def test_secret_denial_waits_for_active_work_and_cancels_queued_work(self):
        for stage in ("setup", "worker"):
            with self.subTest(stage=stage):
                generator = MagicMock(spec=AgentCliGenerator)
                denial = SecretNotPermittedError("not permitted")
                runner = MPRunner(2)
                item = EvalGeminiCliRequest("1", '{"id":"1","starting_prompt":"hi"}')
                with (
                    patch("evaluator.agentevaluator.get_generator", return_value=generator),
                    patch("evaluator.agentevaluator.SimulatedUser") as user,
                    patch("evaluator.agentevaluator.mprunner.MPRunner", return_value=runner),
                    patch.object(
                        runner.executor, "shutdown", wraps=runner.executor.shutdown
                    ) as shutdown,
                ):
                    if stage == "setup":
                        user.side_effect = denial
                    else:
                        generator.create_command.side_effect = denial
                    evaluator = AgentEvaluator({"model_config": "model.yaml"})
                    with self.assertRaises(SecretNotPermittedError) as raised:
                        evaluator.evaluate([item], "job", None)
                    self.assertIs(raised.exception, denial)
                    shutdown.assert_called_once_with(wait=True, cancel_futures=True)

    def test_worker_preserves_confinement_errors_and_waits_for_shutdown(self):
        for error_type in CONFINEMENT_ERRORS:
            with self.subTest(error_type=error_type.__name__):
                error = error_type("rejected")
                runner = MPRunner(1)
                item = EvalGeminiCliRequest("1", '{"id":"1","starting_prompt":"hi"}')
                with (
                    patch("evaluator.agentevaluator.get_generator", return_value=MagicMock(spec=AgentCliGenerator)),
                    patch("evaluator.agentevaluator.SimulatedUser"),
                    patch("evaluator.agentevaluator.mprunner.MPRunner", return_value=runner),
                    patch.object(AgentEvaluator, "process_scenario", side_effect=error),
                    patch.object(runner.executor, "shutdown", wraps=runner.executor.shutdown) as shutdown,
                ):
                    evaluator = AgentEvaluator({"model_config": "model.yaml"})
                    with self.assertRaises(error_type) as raised:
                        evaluator.evaluate([item], "job", None)
                    self.assertIs(raised.exception, error)
                    shutdown.assert_called_once_with(wait=True, cancel_futures=True)


class TestAgentEvaluatorEnvSetup(unittest.TestCase):
    """Tests for AgentEvaluator environment file setup logic."""

    def setUp(self):
        # Create a temporary directory for the session
        self.test_dir = tempfile.mkdtemp()
        self.session_id = "test_session_123"
        self.session_dir = os.path.join(self.test_dir, self.session_id)
        self.fake_home = os.path.join(self.session_dir, "fake_home")

        # Create the simulated upload directory structure
        self.upload_env_dir = os.path.join(
            self.session_dir, "env_files", "env"
        )
        os.makedirs(self.upload_env_dir, exist_ok=True)

        # Create a dummy env file in the upload directory
        self.dummy_file_path = os.path.join(self.upload_env_dir, "sleep.py")
        with open(self.dummy_file_path, "w") as f:
            f.write("print('mock sleep')")

    def tearDown(self):
        # Clean up the temporary directory
        shutil.rmtree(self.test_dir)

    def _process_scenario(self, env_files):
        """Runs process_scenario with a mock agent CLI for the given env_files."""
        mock_generator = MagicMock(spec=AgentCliGenerator)
        mock_generator.model_api_error.return_value = None
        # Set fake_home on the generator to point to our temp fake_home
        mock_generator.fake_home = self.fake_home
        mock_generator.name = "mock_agent_cli"

        # Mock the generator's generate/safe_generate to avoid actual CLI execution
        mock_result = MagicMock()
        mock_result.stdout = '{"session_id": "test_session_123"}'
        mock_result.stderr = ''
        mock_result.returncode = 0
        mock_generator.safe_generate.return_value = mock_result
        mock_generator.create_command.return_value = ["dummy_cmd"]
        mock_generator.parse_response.return_value = {
            "session_id": "test_session_123"
        }
        mock_generator.extract_tools.return_value = []
        mock_generator.extract_skills.return_value = []

        config = {
            "model_config": "dummy_model_config.yaml",
            "runners": {"agent_runners": 1}
        }
        with patch(
            "evaluator.agentevaluator.get_generator",
            return_value=mock_generator,
        ):
            evaluator = AgentEvaluator(config)

        # Mock finalize_scenario to avoid scoring
        evaluator._finalize_scenario = MagicMock()

        evaluator.process_scenario(
            scenario={
                "id": "test_scenario",
                "starting_prompt": "run sleep.py",
                "max_turns": 1,
                "env_files": env_files,
            },
            eval_result=MagicMock(),
            job_id="job1",
            metadata={}
        )

    def test_process_scenario_copies_env_files(self):
        self._process_scenario(["env/sleep.py"])

        expected_copied_path = os.path.join(self.fake_home, "env/sleep.py")
        self.assertTrue(os.path.exists(expected_copied_path))
        with open(expected_copied_path, "r") as f:
            content = f.read()
        self.assertEqual(content, "print('mock sleep')")

    def test_process_scenario_skips_env_files_outside_the_session(self):
        outside = os.path.join(self.test_dir, "outside")
        os.makedirs(outside)
        host_file = os.path.join(outside, "host.txt")
        with open(host_file, "w") as f:
            f.write("HOST_FILE")

        self._process_scenario(
            ["../../outside/host.txt", host_file, "env/sleep.py"])

        self.assertEqual(os.listdir(self.fake_home), ["env"])
        self.assertEqual(os.listdir(outside), ["host.txt"])

    def test_process_scenario_does_not_write_through_a_link_in_fake_home(self):
        # The agent can write its home, so a link in it can point outside.
        outside = os.path.join(self.test_dir, "outside")
        os.makedirs(outside)
        os.makedirs(self.fake_home)
        os.symlink(outside, os.path.join(self.fake_home, "env"))

        self._process_scenario(["env/sleep.py"])

        self.assertEqual(os.listdir(outside), [])


if __name__ == "__main__":
    unittest.main()
