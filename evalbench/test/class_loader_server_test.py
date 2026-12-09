"""Tests for the custom classes that a restricted process can load."""

import collections
import collections.abc
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import patch

from container import case_runner
from databases import get_database
from eval_service import EvalServicer
from generators.models import get_generator
from util import class_loader
from util.class_loader import load_custom_class

# The values of `restricted` for _load.
_LOCAL, _SERVER = False, True


def _load(class_path, restricted, modules=None):
    env = {} if modules is None else {
        class_loader.PERMITTED_MODULES_SETTING: modules}
    with patch.dict(os.environ, env), \
            patch.object(class_loader, "_restricted", restricted):
        if modules is None:
            os.environ.pop(class_loader.PERMITTED_MODULES_SETTING, None)
        return load_custom_class(class_path)


class LocalRunTest(unittest.TestCase):

    def test_loads_each_class(self):
        self.assertIs(
            _load("collections:OrderedDict", _LOCAL),
            collections.OrderedDict)


class EvalServerTest(unittest.TestCase):

    def test_default_list_permits_no_class(self):
        for class_path in ("subprocess:Popen", "collections.OrderedDict"):
            with self.assertRaises(PermissionError) as raised:
                _load(class_path, _SERVER)
            self.assertIn(
                class_loader.PERMITTED_MODULES_SETTING, str(raised.exception))

    def test_empty_value_permits_no_class(self):
        # The deployment files set the variable with an empty value.
        for modules in ("", " ", ","):
            with self.assertRaises(PermissionError):
                _load("collections:OrderedDict", _SERVER, modules)

    def test_loads_a_class_from_a_permitted_module(self):
        modules = "my_package, collections"

        self.assertIs(
            _load("collections:OrderedDict", _SERVER, modules),
            collections.OrderedDict)
        self.assertIs(
            _load("collections.abc:Mapping", _SERVER, modules),
            collections.abc.Mapping)

    def test_rejects_a_module_that_is_not_permitted(self):
        for class_path in ("subprocess:Popen", "collectionsx:OrderedDict",
                           "os.path:join"):
            with self.assertRaises(PermissionError):
                _load(class_path, _SERVER, "collections")

    def test_rejects_a_class_that_a_permitted_module_only_imports(self):
        # The module has "from subprocess import Popen" and its own class.
        module = types.ModuleType("permitted_module")
        module.Popen = subprocess.Popen
        module.subprocess = subprocess
        module.Own = type("Own", (), {"__module__": "permitted_module"})

        with patch.dict(sys.modules, {"permitted_module": module}):
            self.assertIs(
                _load("permitted_module:Own", _SERVER, "permitted_module"),
                module.Own)
            for class_path in ("permitted_module:Popen",
                               "permitted_module:subprocess"):
                with self.assertRaises(PermissionError):
                    _load(class_path, _SERVER, "permitted_module")
            # A local run has no limit.
            self.assertIs(
                _load("permitted_module:Popen", _LOCAL),
                subprocess.Popen)

    def test_does_not_import_a_rejected_module(self):
        with patch.object(class_loader.importlib, "import_module") as imported:
            with self.assertRaises(PermissionError):
                _load("subprocess:Popen", _SERVER)

        imported.assert_not_called()

    def test_generator_class_does_not_run_on_the_server(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = os.path.join(tmp, "MARKER")
            config_path = os.path.join(tmp, "model.yaml")
            with open(config_path, "w") as f:
                # subprocess.Popen(config) uses the keys as the command.
                f.write(f'"/usr/bin/touch": 1\n"{marker}": 2\n'
                        'generator_class: "subprocess:Popen"\n')
            global_models = {
                "lock": threading.Lock(), "registered_models": {}}

            with patch.dict(os.environ), \
                    patch.object(class_loader, "_restricted", True):
                os.environ.pop(class_loader.PERMITTED_MODULES_SETTING, None)
                with self.assertRaises(PermissionError):
                    get_generator(global_models, config_path)

            self.assertFalse(os.path.exists(marker))

    def test_connector_class_does_not_load_on_the_server(self):
        db_config = {"connector_class": "subprocess:Popen"}

        with patch.dict(os.environ), \
                patch.object(class_loader, "_restricted", True):
            os.environ.pop(class_loader.PERMITTED_MODULES_SETTING, None)
            with self.assertRaises(PermissionError):
                get_database(db_config, None)


class RestrictedProcessTest(unittest.TestCase):
    """The eval server and the case runner turn the limit on."""

    def setUp(self):
        patcher = patch.object(class_loader, "_restricted", False)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(class_loader.PERMITTED_MODULES_SETTING, None)

    def test_eval_servicer_turns_the_limit_on_with_each_start_command(self):
        # The limit does not depend on sys.argv. An empty sys.argv is
        # possible in an embedded interpreter.
        for argv in (["/evalbench/evalbench/eval_server.py"],
                     ["/usr/local/bin/evalbench-server"],
                     ["/app/my_eval_server.py"],
                     []):
            with self.subTest(argv=argv), patch.object(sys, "argv", argv), \
                    patch.object(class_loader, "_restricted", False):
                self.assertIs(
                    load_custom_class("collections:OrderedDict"),
                    collections.OrderedDict)

                EvalServicer()

                with self.assertRaises(PermissionError):
                    load_custom_class("subprocess:Popen")

    def test_case_runner_turns_the_limit_on_before_it_runs_the_case(self):
        seen = []

        def run_case(case_dir):
            seen.append(class_loader._restricted)
            with self.assertRaises(PermissionError):
                load_custom_class("subprocess:Popen")
            return {"case_id": "c1", "agent_results": [],
                    "scoring_results": []}

        with tempfile.TemporaryDirectory() as tmp, \
                patch.object(case_runner, "run_case", run_case), \
                patch.object(case_runner, "_emit"), \
                patch.object(case_runner, "_configure_logging"), \
                patch.object(case_runner, "_install_sigterm_handler"):
            self.assertEqual(case_runner.main(["--case_dir", tmp]), 0)

        self.assertEqual(seen, [True])

    def test_a_script_name_does_not_turn_the_limit_on(self):
        with patch.object(sys, "argv", ["/evalbench/evalbench/eval_server.py"]):
            self.assertIs(
                load_custom_class("collections:OrderedDict"),
                collections.OrderedDict)


if __name__ == "__main__":
    unittest.main()
