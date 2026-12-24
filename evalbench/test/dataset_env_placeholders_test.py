"""Tests for the ${VAR} placeholders of a dataset."""

import json
import os
import sys
import tempfile
import unittest
from unittest.mock import patch

import eval_service
from dataset import dataset
from dataset.dataset import (
    _expand_env_placeholders,
    load_dataset_from_json,
    load_gemini_cli_json,
    server_env_names,
)

_ENV = {
    "EVAL_GCP_PROJECT_ID": "my-project",
    "SERVER_SECRET": "secret-value",
    "TEAM_VAR": "team-value",
}

_DEFAULT_NAMES = {
    "EVAL_GCP_PROJECT_ID", "EVAL_GCP_PROJECT_REGION", "GOOGLE_CLOUD_PROJECT"}


def _expand(text, allowed_env_names=None):
    with patch.dict(os.environ, _ENV):
        os.environ.pop("NOT_SET_VAR", None)
        return _expand_env_placeholders(
            text, "dataset.json", allowed_env_names)


def _server_env_names(setting=None):
    env = {} if setting is None else {dataset.SERVER_ENV_VARS_SETTING: setting}
    with patch.dict(os.environ, env):
        if setting is None:
            os.environ.pop(dataset.SERVER_ENV_VARS_SETTING, None)
        return server_env_names()


class _EvalsetTestCase(unittest.TestCase):
    """Writes an agent-format evalset with the given starting prompt."""

    def _write_evalset(self, starting_prompt):
        temp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(temp_dir.cleanup)
        path = os.path.join(temp_dir.name, "evalset.json")
        with open(path, "w") as f:
            json.dump({"scenarios": [{
                "id": "s1",
                "starting_prompt": starting_prompt,
            }]}, f)
        return path


class NoAllowlistTest(unittest.TestCase):
    """A local run gives no allowlist."""

    def test_expands_each_variable(self):
        self.assertEqual(
            _expand("${EVAL_GCP_PROJECT_ID} ${SERVER_SECRET}"),
            "my-project secret-value",
        )

    def test_unresolved_placeholder_fails(self):
        with self.assertRaisesRegex(ValueError, "NOT_SET_VAR.*Export"):
            _expand("${NOT_SET_VAR}")


class AllowlistTest(unittest.TestCase):

    def test_expands_a_variable_in_the_list(self):
        self.assertEqual(
            _expand("p=${EVAL_GCP_PROJECT_ID}", _DEFAULT_NAMES),
            "p=my-project")

    def test_rejects_a_variable_that_is_not_in_the_list(self):
        with self.assertRaises(ValueError) as raised:
            _expand("${EVAL_GCP_PROJECT_ID} ${SERVER_SECRET}", _DEFAULT_NAMES)

        message = str(raised.exception)
        self.assertIn("SERVER_SECRET", message)
        self.assertIn(dataset.SERVER_ENV_VARS_SETTING, message)
        self.assertNotIn("secret-value", message)

    def test_does_not_expand_a_variable_without_braces(self):
        self.assertEqual(
            _expand("$SERVER_SECRET $EVAL_GCP_PROJECT_ID", _DEFAULT_NAMES),
            "$SERVER_SECRET $EVAL_GCP_PROJECT_ID",
        )

    def test_empty_list_rejects_each_variable(self):
        with self.assertRaises(ValueError):
            _expand("${EVAL_GCP_PROJECT_ID}", set())

    def test_unset_variable_in_the_list_fails(self):
        with self.assertRaises(ValueError):
            _expand("${NOT_SET_VAR}", {"NOT_SET_VAR"})


class ServerEnvNamesTest(unittest.TestCase):

    def test_default_list(self):
        self.assertEqual(_server_env_names(), _DEFAULT_NAMES)

    def test_setting_replaces_the_default_list(self):
        self.assertEqual(
            _server_env_names("TEAM_VAR, OTHER"), {"TEAM_VAR", "OTHER"})
        self.assertEqual(_server_env_names(""), set())


class DatasetLoadTest(_EvalsetTestCase):

    def test_load_with_an_allowlist_rejects_a_server_variable(self):
        path = self._write_evalset("${SERVER_SECRET}")
        config = {"dataset_format": "agent-format"}

        with patch.dict(os.environ, _ENV):
            with self.assertRaises(ValueError):
                load_gemini_cli_json(path, {}, _DEFAULT_NAMES)
            with self.assertRaises(ValueError):
                load_dataset_from_json(path, config, _DEFAULT_NAMES)

    def test_load_with_no_allowlist_expands_the_variable(self):
        path = self._write_evalset("${SERVER_SECRET}")
        config = {"dataset_format": "agent-format"}

        with patch.dict(os.environ, _ENV):
            items = load_dataset_from_json(path, config)

        self.assertIn("secret-value", items["gemini-cli-format"][0].payload)


class EvalServiceTest(_EvalsetTestCase):
    """The eval service gives the allowlist for a dataset from a client."""

    CONFIG = {"dataset_format": "agent-format"}

    def _load(self, starting_prompt, argv0):
        path = self._write_evalset(starting_prompt)
        with patch.dict(os.environ, _ENV), patch.object(sys, "argv", [argv0]):
            os.environ.pop(dataset.SERVER_ENV_VARS_SETTING, None)
            return eval_service._load_client_dataset(
                path, dict(self.CONFIG), session_dir=os.path.dirname(path)
            )

    def test_rejects_a_server_variable_with_each_start_command(self):
        for argv0 in (
                "/evalbench/evalbench/eval_server.py",
                "/usr/local/bin/evalbench-server",
                "/app/server_main.py"):
            with self.subTest(argv0=argv0):
                with self.assertRaises(ValueError):
                    self._load("${SERVER_SECRET}", argv0)

    def test_expands_a_variable_in_the_default_list(self):
        items = self._load("p=${EVAL_GCP_PROJECT_ID}", "/app/server_main.py")

        self.assertIn("p=my-project", items["gemini-cli-format"][0].payload)


if __name__ == "__main__":
    unittest.main()
