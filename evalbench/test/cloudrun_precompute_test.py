"""Tests for the background updater that shares a Cloud Run instance with the viewer."""

import configparser
from pathlib import Path
import subprocess
import unittest

_SERVICE = Path(__file__).resolve().parents[2] / "evalbench_service"


def _start_service(**env):
    # Capture what the entrypoint exports instead of starting Supervisor.
    stub = 'exec() { echo "CONFIG=$3"; env; }; source "$1"'
    result = subprocess.run(
        ["bash", "-c", stub, "bash", _SERVICE / "entrypoint.sh"],
        env=env, capture_output=True, text=True, check=True, timeout=5,
    )
    return dict(line.split("=", 1) for line in result.stdout.splitlines() if "=" in line)


class TestCloudRunPrecompute(unittest.TestCase):

    def test_service_defaults_and_independent_overrides(self):
        for overrides, workers, batch_size in (
            ({}, "2", "8"),
            ({"PRECOMPUTE_WORKERS": "1"}, "1", "8"),
            ({"PRECOMPUTE_BATCH_SIZE": "4"}, "2", "4"),
        ):
            with self.subTest(overrides=overrides):
                env = _start_service(CLOUD_RUN="True", **overrides)
                self.assertEqual(env["CONFIG"], "/evalbench/supervisord_cloudrun.conf")
                self.assertEqual(env.get("PRECOMPUTE_WORKERS"), workers)
                self.assertEqual(env.get("PRECOMPUTE_BATCH_SIZE"), batch_size)

    def test_supervisor_does_not_override_service_limits(self):
        config = configparser.ConfigParser()
        config.read(_SERVICE / "supervisord_cloudrun.conf")
        environment = config["program:precompute_trends"]["environment"]
        self.assertNotIn("PRECOMPUTE_WORKERS", environment)
        self.assertNotIn("PRECOMPUTE_BATCH_SIZE", environment)
        self.assertIn("PRECOMPUTE_INTERVAL=600", environment)

    def test_other_services_do_not_inherit_cloud_run_defaults(self):
        for settings in ({}, {"KUBERNETES_SERVICE_HOST": "cluster"}):
            with self.subTest(settings=settings):
                env = _start_service(**settings)
                self.assertNotIn("PRECOMPUTE_WORKERS", env)
                self.assertNotIn("PRECOMPUTE_BATCH_SIZE", env)
