"""Tests for the custom classes that a restricted process can load."""

import asyncio
import collections
import collections.abc
import os
import subprocess
import sys
import tempfile
import threading
import types
import unittest
from unittest.mock import MagicMock, patch

import grpc

from container import case_runner
from container import config as container_config
from databases import get_database
from dataset.evalinput import EvalInputRequest
import eval_service
from evaluator.dataagentorchestrator import DataAgentOrchestrator
from evaluator.interactorchestrator import InteractOrchestrator
from evaluator.oneshotorchestrator import OneShotOrchestrator
from evaluator.streamingorchestrator import StreamingOrchestrator
from generators.models import get_generator
from util import class_loader
from util.class_loader import (
    CustomClassNotPermittedError,
    load_custom_class,
)
from util.context import rpc_id_var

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

    def test_rejects_a_non_class_callable_in_a_permitted_module(self):
        module = types.ModuleType("permitted_module")

        def helper(cfg):
            return cfg

        helper.__module__ = "permitted_module"
        module.helper = helper

        with patch.dict(sys.modules, {"permitted_module": module}):
            with self.assertRaises(CustomClassNotPermittedError):
                _load("permitted_module:helper", _SERVER, "permitted_module")
            self.assertIs(
                _load("permitted_module:helper", _LOCAL),
                helper)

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

                eval_service.EvalServicer()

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

    def test_case_container_inherits_custom_class_modules_env(self):
        self.assertIn(
            class_loader.PERMITTED_MODULES_SETTING,
            container_config.DEFAULT_INHERITED_ENV)
        cfg = container_config.ContainerizationConfig()
        resolved = cfg.resolved_env({
            class_loader.PERMITTED_MODULES_SETTING: "my_custom_pkg",
        })
        self.assertEqual(
            resolved.get(class_loader.PERMITTED_MODULES_SETTING),
            "my_custom_pkg")


class ErrorPropagationTest(unittest.TestCase):
    """Blocked custom classes propagate through DB orchestrators and Eval."""

    def setUp(self):
        patcher = patch.object(class_loader, "_restricted", True)
        patcher.start()
        self.addCleanup(patcher.stop)
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        os.environ.pop(class_loader.PERMITTED_MODULES_SETTING, None)

    def test_oneshot_orchestrator_propagates_blocked_connector_class(self):
        orch = OneShotOrchestrator(
            config={"runners": {"eval_runners": 1}, "model_config": "unused"},
            db_configs={"sql": [{"connector_class": "subprocess:Popen"}]},
            setup_config={},
        )
        with patch("evaluator.oneshotorchestrator.breakdown_datasets") as bd:
            bd.return_value = (
                {"sql": {"db1": {"dql": [{"id": "1"}]}}},
                1,
                1,
            )
            with self.assertRaises(CustomClassNotPermittedError):
                orch.evaluate([{"dialect": "sql", "database": "db1"}])

    def test_oneshot_orchestrator_propagates_blocked_generator_class(self):
        with tempfile.TemporaryDirectory() as tmp:
            model_path = os.path.join(tmp, "model.yaml")
            with open(model_path, "w") as f:
                f.write('generator_class: "subprocess:Popen"\n')
            orch = OneShotOrchestrator(
                config={
                    "runners": {"eval_runners": 1},
                    "model_config": model_path,
                },
                db_configs={"sql": [{"db_type": "sqlite"}]},
                setup_config={},
            )
            with patch("evaluator.oneshotorchestrator.breakdown_datasets") as bd, \
                    patch("evaluator.oneshotorchestrator.databases.get_database"), \
                    patch("evaluator.oneshotorchestrator.prompts.get_generator"):
                bd.return_value = (
                    {"sql": {"db1": {"dql": [{"id": "1"}]}}},
                    1,
                    1,
                )
                with self.assertRaises(CustomClassNotPermittedError):
                    orch.evaluate([{"dialect": "sql", "database": "db1"}])

    def test_interact_orchestrator_propagates_blocked_connector_class(self):
        orch = InteractOrchestrator(
            config={"model_config": "unused"},
            db_configs={},
            setup_config={},
        )
        with self.assertRaises(CustomClassNotPermittedError):
            orch.evaluate_sub_dataset(
                {"sql": {"db1": {"dql": []}}},
                {"connector_class": "subprocess:Popen"},
                "sql",
                "db1",
                None,
                {"lock": threading.Lock(), "registered_models": {}},
            )

    def test_dataagent_orchestrator_propagates_blocked_connector_class(self):
        orch = DataAgentOrchestrator(
            config={"model_config": "unused"},
            db_configs={},
            setup_config={},
        )
        with self.assertRaises(CustomClassNotPermittedError):
            orch.evaluate_sub_dataset(
                {"sql": {"db1": {"dql": []}}},
                {"connector_class": "subprocess:Popen"},
                "sql",
                "db1",
                None,
                {"lock": threading.Lock(), "registered_models": {}},
            )

    def test_streaming_orchestrator_propagates_blocked_connector_class(self):
        orch = StreamingOrchestrator(
            config={"model_config": "unused"},
            db_configs={"sql": [{"connector_class": "subprocess:Popen"}]},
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
        with self.assertRaises(CustomClassNotPermittedError):
            orch.evaluate_item(item)

    def test_eval_rpc_returns_permission_denied_for_blocked_custom_class(self):
        servicer = eval_service.EvalServicer()
        context = MagicMock()
        fake_orch = MagicMock()
        fake_orch.evaluate.side_effect = CustomClassNotPermittedError(
            "blocked by EVALBENCH_CUSTOM_CLASS_MODULES"
        )

        async def empty_requests():
            if False:
                yield None

        async def call_eval():
            token = rpc_id_var.set("class_loader_session_0123456789a")
            try:
                with patch.object(
                    eval_service.SESSIONMANAGER,
                    "acquire_execution_lock",
                    return_value={"streaming_eval": False},
                ), patch.object(
                    eval_service,
                    "load_session_configs",
                    return_value=({}, {}, {}, {}),
                ), patch.object(
                    eval_service,
                    "get_orchestrator",
                    return_value=fake_orch,
                ):
                    return await servicer.Eval(empty_requests(), context)
            finally:
                rpc_id_var.reset(token)

        asyncio.run(call_eval())

        context.set_code.assert_called_once_with(
            grpc.StatusCode.PERMISSION_DENIED)
        details = context.set_details.call_args[0][0]
        self.assertIn(class_loader.PERMITTED_MODULES_SETTING, details)


if __name__ == "__main__":
    unittest.main()
