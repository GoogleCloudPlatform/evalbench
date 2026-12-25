"""Unit and gRPC integration tests for dataset_config session confinement."""

import asyncio
import json
import os
from pathlib import Path
import shutil
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

import grpc
import yaml

_EVALBENCH_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO_ROOT = os.path.dirname(_EVALBENCH_DIR)
_PROTO_DIR = os.path.join(_EVALBENCH_DIR, "evalproto")
for _path in (_EVALBENCH_DIR, _PROTO_DIR):
    if _path not in sys.path:
        sys.path.insert(0, _path)

import eval_service  # noqa: E402
from client import eval_client as eval_client_mod  # noqa: E402
from dataset import dataset as dataset_mod  # noqa: E402
from evalproto import (  # noqa: E402
    eval_config_pb2,
    eval_connect_pb2,
    eval_request_pb2,
    eval_service_pb2_grpc,
)
from generators.models.agent_grpc_proxy import (  # noqa: E402
    AGENT_GRPC_PROXY_QUEUES,
)
from generators.models.grpc_proxy import PROXY_QUEUES  # noqa: E402
from util import config as config_mod  # noqa: E402
from util import get_SessionManager  # noqa: E402
from util import sessionmgr  # noqa: E402
from util.safepath import (  # noqa: E402
    ConfinedFileTooLargeError,
    SessionConfinementContextError,
    SessionPathConfinementError,
)


def _has_error_or_traceback(records) -> bool:
    for record in records:
        if record.levelno >= 40 or record.exc_info is not None:
            return True
        if "Traceback (most recent call last)" in record.getMessage():
            return True
    return False


async def _start_server():
    server = grpc.aio.server(
        interceptors=[
            eval_service.SessionManagerInterceptor("SessionManagerInterceptor")
        ]
    )
    eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
        eval_service.EvalServicer(), server
    )
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    return server, channel, eval_service_pb2_grpc.EvalServiceStub(channel), port


def _bird_interact_line(selected_database: str) -> str:
    return json.dumps({
        "instance_id": "inst-1",
        "category": "Query",
        "selected_database": selected_database,
        "amb_user_query": "Show rows",
        "difficulty_tier": "Simple",
        "user_query_ambiguity": {"critical_ambiguity": []},
        "knowledge_ambiguity": [],
    })


class TestDatasetConfinementGrpc(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.session_root = os.path.join(self.tmp, "sessions")
        self.outside = os.path.join(self.tmp, "outside")
        os.makedirs(self.session_root)
        os.makedirs(self.outside)

        self.victim_secret = "SYNTHETIC_VICTIM_TOKEN_VALUE"
        self.victim_file = os.path.join(self.outside, "victim_auth.json")
        with open(self.victim_file, "w", encoding="utf-8") as f:
            json.dump({"token": self.victim_secret}, f)

        self.sibling_dir = os.path.join(
            self.session_root, "victim_session_0123456789"
        )
        os.makedirs(self.sibling_dir)
        self.sibling_file = os.path.join(self.sibling_dir, "auth.json")
        with open(self.sibling_file, "w", encoding="utf-8") as f:
            json.dump({"token": self.victim_secret}, f)

        self._patches = [
            patch.object(sessionmgr, "SESSION_RESOURCES_PATH", self.session_root),
            patch.object(config_mod, "SESSION_RESOURCES_PATH", self.session_root),
            patch.object(eval_service, "SESSION_RESOURCES_PATH", self.session_root),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)

        self.server, self.channel, self.stub, self.port = await _start_server()
        self.sessions_to_clean: list[str] = []

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)
        mgr = get_SessionManager()
        for sid in self.sessions_to_clean:
            mgr.delete_session(sid)
            mgr.prune_resource_files(sid)
            PROXY_QUEUES.pop(sid, None)
            AGENT_GRPC_PROXY_QUEUES.pop(sid, None)

    def _sid(self, name: str) -> str:
        # Session IDs must be 16-128 characters under sessionmgr.validate_session_id.
        sid = f"dsconf_{name}_0123456789"[:64]
        self.sessions_to_clean.append(sid)
        return sid

    async def _eval_config(self, sid: str, cfg, resources=()):
        yaml_bytes = (
            cfg
            if isinstance(cfg, bytes)
            else yaml.safe_dump(cfg).encode("utf-8")
        )
        req = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml_bytes,
            resources=[
                eval_config_pb2.Google3Resources(address=addr, content=data)
                for addr, data in resources
            ],
        )
        return await self.stub.EvalConfig(
            req, metadata=[("client-rpc-id", sid)]
        )

    async def _list_inputs(self, sid: str):
        items = []
        async for item in self.stub.ListEvalInputs(
            eval_request_pb2.EvalInputRequest(),
            metadata=[("client-rpc-id", sid)],
        ):
            items.append(item)
        return items

    async def test_eval_config_rejects_escaping_and_malformed_dataset_paths(self):
        bad_configs = [
            ("outside_abs", lambda _: {"dataset_config": self.victim_file, "dataset_format": "dea-format"}),
            ("sibling_session", lambda _: {"dataset_config": self.sibling_file, "dataset_format": "dea-format"}),
            ("server_relative", lambda _: {"dataset_config": ".ci/release/release_smoke.evalset.json"}),
            ("parent_traversal", lambda sdir: {"dataset_config": f"{sdir}/../victim_session_0123456789/auth.json"}),
            ("google3_traversal", lambda _: {"dataset_config": "google3/../../victim_session_0123456789/auth.json"}),
            ("leading_double_slash", lambda sdir: {"dataset_config": f"//{sdir.lstrip('/')}/ds.json"}),
            ("int_fd", lambda _: {"dataset_config": 3, "dataset_format": "dea-format"}),
            ("zero_int", lambda _: {"dataset_config": 0}),
            ("bool_false", lambda _: {"dataset_config": False}),
            ("bool_true", lambda _: {"dataset_config": True}),
            ("list_val", lambda _: {"dataset_config": ["a.json"]}),
            ("dict_missing_prompts_file", lambda _: {"dataset_config": {}}),
            ("dict_other_key", lambda _: {"dataset_config": {"other": self.victim_file}}),
            ("dict_prompts_file_outside", lambda _: {"dataset_config": {"prompts_file": self.victim_file}}),
            ("dict_prompts_file_int", lambda _: {"dataset_config": {"prompts_file": 3}}),
            ("dict_prompts_file_empty", lambda _: {"dataset_config": {"prompts_file": ""}}),
            (
                "bird_missing_dataset_dir",
                lambda _: {"dataset_config": "google3/p.jsonl", "dataset_format": "bird-interact-format"},
            ),
            (
                "bird_outside_dataset_dir",
                lambda _: {
                    "dataset_config": "google3/p.jsonl",
                    "dataset_format": "bird-interact-format",
                    "dataset_directory": self.outside,
                },
            ),
            ("non_dict_str_yaml", lambda _: b"just-a-string\n"),
            ("non_dict_list_yaml", lambda _: b"- item1\n- item2\n"),
            ("non_dict_empty_yaml", lambda _: b""),
        ]

        for label, build_cfg in bad_configs:
            with self.subTest(case=label):
                case_sid = self._sid(f"bad_{label}")
                case_session_dir = os.path.join(self.session_root, case_sid)
                cfg = build_cfg(case_session_dir)
                with self.assertLogs("absl", level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self._eval_config(case_sid, cfg)
                self.assertEqual(
                    err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self.assertFalse(
                    _has_error_or_traceback(logs.records), logs.output
                )
                self.assertNotIn(self.victim_secret, err.exception.details())
                self.assertNotIn(self.victim_secret, "\n".join(logs.output))

    async def test_allows_none_empty_and_omitted_dataset_config(self):
        for label, cfg in (
            ("omitted", {"experiment_name": "datasetless"}),
            ("none", {"dataset_config": None}),
            ("empty", {"dataset_config": ""}),
        ):
            with self.subTest(case=label):
                sid = self._sid(f"empty_{label}")
                resp = await self._eval_config(sid, cfg)
                self.assertEqual(resp.response, "ack")
                items = await self._list_inputs(sid)
                self.assertEqual(items, [])

    async def test_list_eval_inputs_missing_config_returns_failed_precondition(self):
        # 1. Absent session (no prior Ping/Connect/EvalConfig)
        absent_sid = self._sid("unconfigured_absent")
        with self.assertRaises(grpc.aio.AioRpcError) as err:
            await self._list_inputs(absent_sid)
        self.assertEqual(
            err.exception.code(), grpc.StatusCode.FAILED_PRECONDITION
        )
        self.assertIn("Session not configured", err.exception.details())

        # 2. Live session created by Ping without EvalConfig
        ping_sid = self._sid("unconfigured_ping_only")
        await self.stub.Ping(
            eval_request_pb2.PingRequest(),
            metadata=[("client-rpc-id", ping_sid)],
        )
        with self.assertRaises(grpc.aio.AioRpcError) as err:
            await self._list_inputs(ping_sid)
        self.assertEqual(
            err.exception.code(), grpc.StatusCode.FAILED_PRECONDITION
        )
        self.assertIn("Session not configured", err.exception.details())

    async def test_accepts_internal_double_slash_two_step_and_prompts_file(self):
        dea_bytes = json.dumps({
            "scenarios": [{"id": "s1", "prompt": "hi"}]
        }).encode("utf-8")

        # 1. Internal double slash (google3//tmp/...)
        sid_slash = self._sid("internal_double_slash")
        await self._eval_config(
            sid_slash,
            {
                "dataset_config": "google3//tmp/dea.json",
                "dataset_format": "dea-format",
            },
            resources=[("google3//tmp/dea.json", dea_bytes)],
        )
        items = await self._list_inputs(sid_slash)
        self.assertEqual(len(items), 1)
        self.assertIn("s1", items[0].payload)

        # 2. Two-step EvalConfig upload (resources in step 1, config in step 2)
        sid_two_step = self._sid("two_step_upload")
        await self._eval_config(
            sid_two_step,
            {},
            resources=[("google3/shared/dea.json", dea_bytes)],
        )
        await self._eval_config(
            sid_two_step,
            {
                "dataset_config": "google3/shared/dea.json",
                "dataset_format": "dea-format",
            },
            resources=[],
        )
        items = await self._list_inputs(sid_two_step)
        self.assertEqual(len(items), 1)
        self.assertIn("s1", items[0].payload)

        # 3. Dict dataset_config with prompts_file
        sid_dict = self._sid("dict_prompts_file")
        await self._eval_config(
            sid_dict,
            {
                "dataset_config": {"prompts_file": "google3/nested/dea.json"},
                "dataset_format": "dea-format",
            },
            resources=[("google3/nested/dea.json", dea_bytes)],
        )
        items = await self._list_inputs(sid_dict)
        self.assertEqual(len(items), 1)
        self.assertIn("s1", items[0].payload)

    async def test_list_eval_inputs_rejects_post_config_symlinks_hardlinks_fifos(self):
        dea_bytes = json.dumps({"scenarios": [{"id": "ok"}]}).encode("utf-8")

        def _swap_external_symlink(session_dir, ds_path):
            os.unlink(ds_path)
            os.symlink(self.victim_file, ds_path)

        def _swap_internal_symlink(session_dir, ds_path):
            other = os.path.join(session_dir, "other.json")
            with open(other, "w", encoding="utf-8") as f:
                f.write('{"scenarios": [{"id": "other"}]}')
            os.unlink(ds_path)
            os.symlink(other, ds_path)

        def _swap_dir_symlink(session_dir, ds_path):
            parent = os.path.dirname(ds_path)
            shutil.rmtree(parent)
            os.symlink(self.outside, parent)

        def _swap_hardlink(session_dir, ds_path):
            os.unlink(ds_path)
            os.link(self.victim_file, ds_path)

        def _swap_fifo(session_dir, ds_path):
            os.unlink(ds_path)
            os.mkfifo(ds_path)

        def _delete_file(session_dir, ds_path):
            os.unlink(ds_path)

        tamper_cases = [
            ("ext_symlink", _swap_external_symlink),
            ("int_symlink", _swap_internal_symlink),
            ("dir_symlink", _swap_dir_symlink),
            ("hardlink", _swap_hardlink),
            ("missing_file", _delete_file),
        ]
        if hasattr(os, "mkfifo"):
            tamper_cases.append(("fifo", _swap_fifo))

        for label, tamper in tamper_cases:
            with self.subTest(case=label):
                sid = self._sid(f"race_{label}")
                await self._eval_config(
                    sid,
                    {
                        "dataset_config": "google3/sub/ds.json",
                        "dataset_format": "dea-format",
                    },
                    resources=[("google3/sub/ds.json", dea_bytes)],
                )
                session_dir = os.path.join(self.session_root, sid)
                ds_path = os.path.join(session_dir, "google3", "sub", "ds.json")
                tamper(session_dir, ds_path)

                with self.assertLogs("absl", level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self._list_inputs(sid)
                self.assertEqual(
                    err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self.assertFalse(
                    _has_error_or_traceback(logs.records), logs.output
                )
                self.assertNotIn(self.victim_secret, err.exception.details())
                self.assertNotIn(self.victim_secret, "\n".join(logs.output))

    async def test_unknown_dataset_format_rejects_without_opening_file(self):
        for label, bad_fmt in (
            ("unknown_str", "not-a-real-format"),
            ("unhashable_list", ["dea-format"]),
            ("unhashable_dict", {"format": "dea-format"}),
        ):
            with self.subTest(case=label):
                sid = self._sid(f"unknown_format_{label}")
                await self._eval_config(
                    sid,
                    {
                        "dataset_config": "google3/ds.json",
                        "dataset_format": bad_fmt,
                    },
                    resources=[("google3/ds.json", b'{"scenarios": []}')],
                )
                with patch.object(
                    dataset_mod,
                    "_read_dataset_text",
                    side_effect=AssertionError(
                        "Must not open file for unknown format"
                    ),
                ):
                    with self.assertLogs("absl", level="WARNING") as logs:
                        with self.assertRaises(grpc.aio.AioRpcError) as err:
                            await self._list_inputs(sid)
                self.assertEqual(
                    err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self.assertFalse(
                    _has_error_or_traceback(logs.records), logs.output
                )

    async def test_oversized_dataset_maps_to_invalid_argument_without_traceback(self):
        sid = self._sid("oversized_dataset")
        payload = json.dumps({"scenarios": [{"id": "x" * 64}]}).encode("utf-8")
        await self._eval_config(
            sid,
            {
                "dataset_config": "google3/ds.json",
                "dataset_format": "dea-format",
            },
            resources=[("google3/ds.json", payload)],
        )
        with patch.object(eval_service, "MAX_DATASET_FILE_BYTES", 16):
            with self.assertLogs("absl", level="WARNING") as logs:
                with self.assertRaises(grpc.aio.AioRpcError) as err:
                    await self._list_inputs(sid)
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertFalse(_has_error_or_traceback(logs.records), logs.output)

    async def test_bird_interact_confinement_and_selected_database(self):
        # Valid confined bird-interact dataset with schema and kb.
        sid = self._sid("bird_valid")
        prompts = (_bird_interact_line("mydb") + "\n").encode("utf-8")
        schema = b"CREATE TABLE t (id INT);\n"
        kb = (json.dumps({"id": 1, "text": "fact"}) + "\n").encode("utf-8")
        await self._eval_config(
            sid,
            {
                "dataset_config": "google3/bird/prompts.jsonl",
                "dataset_directory": "google3/bird",
                "dataset_format": "bird-interact-format",
            },
            resources=[
                ("google3/bird/prompts.jsonl", prompts),
                ("google3/bird/mydb/mydb_schema.txt", schema),
                ("google3/bird/mydb/mydb_kb.jsonl", kb),
            ],
        )
        session = get_SessionManager().get_session(sid)
        cfg = session["config"]
        loaded = eval_service._load_client_dataset(
            cfg["dataset_config"],
            cfg,
            session_dir=os.path.join(self.session_root, sid),
        )
        self.assertEqual(len(loaded["dql"]), 1)
        payload = loaded["dql"][0].payload
        self.assertIn("CREATE TABLE t", payload["schema"])
        self.assertIn("fact", payload["knowledge"])

        # Missing optional schema/kb still returns empty strings.
        opt_sid = self._sid("bird_optional_schema")
        await self._eval_config(
            opt_sid,
            {
                "dataset_config": "google3/bird/prompts.jsonl",
                "dataset_directory": "google3/bird",
                "dataset_format": "bird-interact-format",
            },
            resources=[("google3/bird/prompts.jsonl", prompts)],
        )
        opt_cfg = get_SessionManager().get_session(opt_sid)["config"]
        opt_loaded = eval_service._load_client_dataset(
            opt_cfg["dataset_config"],
            opt_cfg,
            session_dir=os.path.join(self.session_root, opt_sid),
        )
        self.assertEqual(opt_loaded["dql"][0].payload["schema"], "")
        self.assertEqual(opt_loaded["dql"][0].payload["knowledge"], "")

        # Regular file passed as dataset_directory must fail with INVALID_ARGUMENT.
        file_dir_sid = self._sid("bird_file_as_dir")
        await self._eval_config(
            file_dir_sid,
            {},
            resources=[("google3/not_a_dir.txt", b"plain file")],
        )
        with self.assertLogs("absl", level="WARNING") as logs:
            with self.assertRaises(grpc.aio.AioRpcError) as err:
                await self._eval_config(
                    file_dir_sid,
                    {
                        "dataset_config": "google3/bird/prompts.jsonl",
                        "dataset_directory": "google3/not_a_dir.txt",
                        "dataset_format": "bird-interact-format",
                    },
                    resources=[("google3/bird/prompts.jsonl", prompts)],
                )
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertFalse(_has_error_or_traceback(logs.records), logs.output)

        # Traversal selected_database must fail with INVALID_ARGUMENT.
        for bad_db in ("../outside", "../../etc", "/etc", "a/b", "..", "."):
            with self.subTest(bad_db=bad_db):
                bad_sid = self._sid(f"bird_bad_{abs(hash(bad_db))}")
                await self._eval_config(
                    bad_sid,
                    {
                        "dataset_config": "google3/bird/prompts.jsonl",
                        "dataset_directory": "google3/bird",
                        "dataset_format": "bird-interact-format",
                    },
                    resources=[
                        (
                            "google3/bird/prompts.jsonl",
                            (_bird_interact_line(bad_db) + "\n").encode("utf-8"),
                        ),
                    ],
                )
                with self.assertLogs("absl", level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self._list_inputs(bad_sid)
                self.assertEqual(
                    err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self.assertFalse(
                    _has_error_or_traceback(logs.records), logs.output
                )

        # Symlinked schema and hardlinked kb inside dataset_directory must fail
        # (never silently return "").
        sym_sid = self._sid("bird_sym_schema")
        await self._eval_config(
            sym_sid,
            {
                "dataset_config": "google3/bird/prompts.jsonl",
                "dataset_directory": "google3/bird",
                "dataset_format": "bird-interact-format",
            },
            resources=[
                ("google3/bird/prompts.jsonl", prompts),
                ("google3/bird/mydb/mydb_schema.txt", schema),
                ("google3/bird/mydb/mydb_kb.jsonl", kb),
            ],
        )
        schema_disk = os.path.join(
            self.session_root,
            sym_sid,
            "google3",
            "bird",
            "mydb",
            "mydb_schema.txt",
        )
        os.unlink(schema_disk)
        os.symlink(self.victim_file, schema_disk)
        with self.assertLogs("absl", level="WARNING") as logs:
            with self.assertRaises(grpc.aio.AioRpcError) as err:
                await self._list_inputs(sym_sid)
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertFalse(_has_error_or_traceback(logs.records), logs.output)

        # Restore schema, replace kb with hardlink to victim file.
        os.unlink(schema_disk)
        with open(schema_disk, "wb") as f:
            f.write(schema)
        kb_disk = os.path.join(
            self.session_root,
            sym_sid,
            "google3",
            "bird",
            "mydb",
            "mydb_kb.jsonl",
        )
        os.unlink(kb_disk)
        os.link(self.victim_file, kb_disk)
        with self.assertLogs("absl", level="WARNING") as logs:
            with self.assertRaises(grpc.aio.AioRpcError) as err:
                await self._list_inputs(sym_sid)
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertFalse(_has_error_or_traceback(logs.records), logs.output)

    async def test_all_dataset_formats_load_confined_and_reject_escapes(self):
        format_cases = [
            (
                "evalbench-standard-format",
                {},
                json.dumps([{
                    "id": 1,
                    "nl_prompt": "SELECT 1",
                    "query_type": "dql",
                    "database": "db1",
                    "dialects": ["sqlite"],
                    "golden_sql": {"sqlite": ["SELECT 1"]},
                }]),
            ),
            (
                "bird-standard-format",
                {"dialects": ["sqlite"]},
                json.dumps([{
                    "question_id": 1,
                    "question": "Count rows",
                    "evidence": "",
                    "db_id": "db1",
                    "difficulty": "simple",
                    "SQL": "SELECT 1",
                }]),
            ),
            (
                "gemini-cli-format",
                {},
                json.dumps({"id": "1", "scenarios": [{"id": "s1"}]}),
            ),
            (
                "agent-format",
                {},
                json.dumps({"id": "1", "scenarios": [{"id": "s1"}]}),
            ),
            (
                "dataset-quality-format",
                {},
                json.dumps({"id": "1", "scenarios": [{"id": "s1"}]}),
            ),
            (
                "cortado-format",
                {},
                json.dumps({"scenarios": [{"id": "s1"}]}),
            ),
            (
                "dea-format",
                {},
                json.dumps({"scenarios": [{"id": "s1"}]}),
            ),
        ]
        for fmt, extra_cfg, content in format_cases:
            with self.subTest(dataset_format=fmt):
                sid = self._sid(f"fmt_{fmt.replace('-', '_')}")
                await self._eval_config(
                    sid,
                    {
                        "dataset_config": "google3/ds.json",
                        "dataset_format": fmt,
                        **extra_cfg,
                    },
                    resources=[("google3/ds.json", content.encode("utf-8"))],
                )
                items = await self._list_inputs(sid)
                self.assertEqual(len(items), 1)

                # Mutating session config to point outside must still fail.
                session = get_SessionManager().get_session(sid)
                session["config"]["dataset_config"] = self.victim_file
                with self.assertLogs("absl", level="WARNING") as logs:
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await self._list_inputs(sid)
                self.assertEqual(
                    err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT
                )
                self.assertFalse(
                    _has_error_or_traceback(logs.records), logs.output
                )

    async def test_interact_and_agent_interact_reject_tampered_dataset_and_clean_queues(self):
        # Interact RPC
        interact_sid = self._sid("interact_tampered")
        model_yaml = b"generator: grpc_proxy\n"
        ds_bytes = json.dumps({"scenarios": [{"id": "s1"}]}).encode("utf-8")
        await self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
            metadata=[("client-rpc-id", interact_sid)],
        )
        await self._eval_config(
            interact_sid,
            {
                "model_config": "model.yaml",
                "dataset_config": "ds.json",
                "dataset_format": "dea-format",
            },
            resources=[("model.yaml", model_yaml), ("ds.json", ds_bytes)],
        )
        ds_path = os.path.join(self.session_root, interact_sid, "ds.json")
        os.unlink(ds_path)
        os.symlink(self.victim_file, ds_path)

        with self.assertLogs("absl", level="WARNING") as logs:
            call = self.stub.Interact(metadata=[("client-rpc-id", interact_sid)])
            await call.done_writing()
            with self.assertRaises(grpc.aio.AioRpcError) as err:
                async for _ in call:
                    pass
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertFalse(_has_error_or_traceback(logs.records), logs.output)
        self.assertNotIn(interact_sid, PROXY_QUEUES)

        # AgentInteract RPC: rejected dataset must not leak AGENT_GRPC_PROXY_QUEUES.
        agent_sid = self._sid("agent_interact_tampered")
        agent_model_yaml = b"generator: agent_grpc_proxy\n"
        await self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
            metadata=[("client-rpc-id", agent_sid)],
        )
        await self._eval_config(
            agent_sid,
            {
                "model_config": "model.yaml",
                "dataset_config": "ds.json",
                "dataset_format": "agent-format",
            },
            resources=[("model.yaml", agent_model_yaml), ("ds.json", ds_bytes)],
        )
        agent_ds_path = os.path.join(self.session_root, agent_sid, "ds.json")
        os.unlink(agent_ds_path)
        os.symlink(self.victim_file, agent_ds_path)

        with self.assertLogs("absl", level="WARNING") as logs:
            call = self.stub.AgentInteract(
                metadata=[("client-rpc-id", agent_sid)]
            )
            await call.done_writing()
            with self.assertRaises(grpc.aio.AioRpcError) as err:
                async for _ in call:
                    pass
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        self.assertFalse(_has_error_or_traceback(logs.records), logs.output)
        self.assertNotIn(agent_sid, AGENT_GRPC_PROXY_QUEUES)

    async def test_streaming_rpcs_return_internal_if_session_context_is_missing(self):
        cases = (
            ("Interact", "grpc_proxy", PROXY_QUEUES),
            ("AgentInteract", "agent_grpc_proxy", AGENT_GRPC_PROXY_QUEUES),
        )
        message = "A session directory is required to load YAML in server mode."
        for rpc_name, generator, queues in cases:
            for phase in ("constructor", "worker"):
                with self.subTest(rpc=rpc_name, phase=phase):
                    sid = self._sid(f"{rpc_name}_{phase}_no_context")
                    metadata = [("client-rpc-id", sid)]
                    await self.stub.Connect(
                        eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
                        metadata=metadata,
                    )
                    await self._eval_config(
                        sid,
                        {"model_config": "model.yaml"},
                        resources=[("model.yaml", f"generator: {generator}\n".encode())],
                    )
                    error = SessionConfinementContextError(message)
                    orchestrator = Mock()
                    orchestrator.evaluate.side_effect = error
                    with (
                        patch.object(
                            eval_service,
                            "get_orchestrator",
                            return_value=orchestrator,
                            side_effect=error if phase == "constructor" else None,
                        ),
                        self.assertLogs("absl", level="ERROR") as logs,
                        self.assertRaises(grpc.aio.AioRpcError) as err,
                    ):
                        call = getattr(self.stub, rpc_name)(metadata=metadata, timeout=10)
                        await call.done_writing()
                        async for _ in call:
                            self.fail("The RPC must not yield results without session context.")
                    self.assertEqual(err.exception.code(), grpc.StatusCode.INTERNAL)
                    self.assertEqual(err.exception.details(), message)
                    self.assertTrue(any(
                        f"{rpc_name} missing confined session context" in line
                        for line in logs.output
                    ))
                    self.assertTrue(all(record.exc_info is None for record in logs.records))
                    self.assertNotIn(sid, queues)

    async def test_eval_client_uploads_shared_model_yaml_once(self):
        model_path = os.path.join(self.outside, "model.yaml")
        model_yaml = b"generator: noop\n"
        with open(model_path, "wb") as f:
            f.write(model_yaml)
        run_path = os.path.join(self.outside, "run.yaml")
        with open(run_path, "w", encoding="utf-8") as f:
            yaml.safe_dump({
                "model_config": model_path,
                "scorers": {"goal_completion": {"model_config": "./model.yaml"}},
            }, f)

        request = eval_client_mod.build_eval_config_request(run_path)

        self.assertEqual(len(request.resources), 1)
        upload = request.resources[0]
        self.assertFalse(os.path.isabs(upload.address))
        self.assertEqual(upload.content, model_yaml)
        rewritten = yaml.safe_load(request.yaml_config)
        self.assertEqual(rewritten["model_config"], upload.address)
        self.assertEqual(
            rewritten["scorers"]["goal_completion"]["model_config"], upload.address
        )
        sid = self._sid("client_shared_yaml")
        response = await self.stub.EvalConfig(
            request, metadata=[("client-rpc-id", sid)]
        )
        self.assertEqual(response.response, "ack")
        session = get_SessionManager().get_session(sid)
        self.assertEqual(session["model_config"], {"generator": "noop"})

    async def test_eval_rejects_invalid_setup_in_batch_and_streaming_modes(self):
        setup_dir = "google3/setup"
        for orchestrator, streaming in (("oneshot", False), ("oneshot", True), ("dataagent", False)):
            with self.subTest(orchestrator=orchestrator, streaming=streaming):
                sid = self._sid(f"setup_{orchestrator}_{streaming}")
                metadata = [("client-rpc-id", sid)]
                await self.stub.Connect(
                    eval_connect_pb2.EvalConnectRequest(streaming_eval=streaming),
                    metadata=metadata,
                )
                await self._eval_config(
                    sid,
                    {
                        "orchestrator": orchestrator,
                        "dialect": "sqlite",
                        "database_configs": ["db.yaml"],
                        "model_config": "model.yaml",
                        "prompt_generator": "NOOPGenerator",
                        "setup_directory": setup_dir,
                    },
                    resources=[
                        ("db.yaml", b"db_type: sqlite\ndialect: sqlite\ndatabase_path: test_dbs\nmax_executions_per_minute: 180\n"),
                        ("model.yaml", b"generator: noop\n"),
                        (f"{setup_dir}/test_db/sqlite/setup.sql", b"SELECT 1;"),
                    ],
                )
                with patch.object(config_mod, "MAX_SETUP_FILE_BYTES", 8):
                    call = self.stub.Eval(metadata=metadata, timeout=15)
                    await call.write(eval_request_pb2.EvalInputRequest(
                        id=1, database="test_db", dialects=["sqlite"], query_type="dql",
                    ))
                    await call.done_writing()
                    with self.assertRaises(grpc.aio.AioRpcError) as err:
                        await call
                self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT, err.exception.details())
                self.assertIn("8 bytes", err.exception.details())

    async def test_interact_rejects_invalid_database_setup(self):
        sid = self._sid("interact_setup")
        metadata = [("client-rpc-id", sid)]
        await self.stub.Connect(
            eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
            metadata=metadata,
        )
        setup_dir = "google3/setup"
        prompts = "google3/bird/prompts.jsonl"
        await self._eval_config(
            sid,
            {
                "orchestrator": "interact",
                "dataset_config": prompts,
                "dataset_directory": "google3/bird",
                "dataset_format": "bird-interact-format",
                "database_configs": ["db.yaml"],
                "model_config": "model.yaml",
                "prompt_generator": "NOOPGenerator",
                "setup_directory": setup_dir,
            },
            resources=[
                (prompts, _bird_interact_line("test_db").encode()),
                # BIRD items use the postgres dialect. SQLite needs no external server.
                ("db.yaml", b"db_type: sqlite\ndialect: postgres\ndatabase_path: test_dbs\nmax_executions_per_minute: 180\n"),
                ("model.yaml", b"generator: grpc_proxy\n"),
                (f"{setup_dir}/test_db/sqlite/post_setup.json", b"{}"),
            ],
        )
        call = self.stub.Interact(metadata=metadata, timeout=15)
        await call.done_writing()
        with self.assertRaises(grpc.aio.AioRpcError) as err:
            await call.read()
        self.assertEqual(err.exception.code(), grpc.StatusCode.INVALID_ARGUMENT, err.exception.details())
        self.assertEqual(err.exception.details(), "Expected a list in post_setup.json.")
        self.assertNotIn(sid, PROXY_QUEUES)

    async def test_interact_awaits_the_reader_on_confinement_errors(self):
        for error_type, status in (
            (SessionPathConfinementError, grpc.StatusCode.INVALID_ARGUMENT),
            (ConfinedFileTooLargeError, grpc.StatusCode.INVALID_ARGUMENT),
            (SessionConfinementContextError, grpc.StatusCode.INTERNAL),
        ):
            with self.subTest(error=error_type.__name__):
                sid = self._sid(f"reader_{error_type.__name__}")
                metadata = [("client-rpc-id", sid)]
                await self.stub.Connect(
                    eval_connect_pb2.EvalConnectRequest(bidirectional_stream=True),
                    metadata=metadata,
                )
                await self._eval_config(
                    sid, {"model_config": "model.yaml"},
                    resources=[("model.yaml", b"generator: grpc_proxy\n")],
                )
                session = get_SessionManager().get_session(sid)
                reader_started = asyncio.Event()
                reader_cancelled = asyncio.Event()
                reader_can_finish = asyncio.Event()
                reader_finished = asyncio.Event()

                async def request_iterator():
                    reader_started.set()
                    try:
                        await asyncio.Future()
                        yield eval_request_pb2.EvalInputRequest()
                    finally:
                        reader_cancelled.set()
                        await reader_can_finish.wait()
                        reader_finished.set()

                context = Mock()
                executor = Mock()
                worker = asyncio.get_running_loop().create_future()
                executor.run.return_value = worker
                with (
                    patch.object(eval_service, "get_orchestrator"),
                    patch.object(eval_service, "get_eval_executor", return_value=executor),
                ):
                    stream = eval_service.EvalServicer()._interact_locked(
                        sid, session, os.path.join(self.session_root, sid), request_iterator(), context,
                    )
                    stream_task = asyncio.create_task(anext(stream, None))
                    try:
                        await asyncio.wait_for(reader_started.wait(), timeout=5)
                        worker.set_exception(error_type("Test confinement error"))
                        await asyncio.wait_for(reader_cancelled.wait(), timeout=5)
                        self.assertFalse(stream_task.done())
                    finally:
                        reader_can_finish.set()
                        self.assertIsNone(await asyncio.wait_for(stream_task, timeout=5))
                        await stream.aclose()

                self.assertTrue(reader_finished.is_set())
                context.set_code.assert_called_once_with(status)
                self.assertNotIn(sid, PROXY_QUEUES)

    def test_setup_upload_skips_non_setup_files_and_symlinks(self):
        setup = Path(self.tmp) / "setup"
        db = setup / "example_db"
        scripts = db / "sqlite"
        tables = db / "data"
        scripts.mkdir(parents=True)
        tables.mkdir()
        (scripts / "setup.sql").write_bytes(b"SELECT 1;")
        (scripts / "notes.txt").write_bytes(b"notes")
        (tables / "table.csv").write_bytes(b"id\n1\n")
        (tables / "notes.txt").write_bytes(b"notes")
        (scripts / "pre_setup.sql").symlink_to(scripts / "setup.sql")
        (db / "alternate").symlink_to(scripts, target_is_directory=True)
        (setup / "alternate_db").symlink_to(db, target_is_directory=True)
        root_link = Path(self.tmp) / "setup_link"
        root_link.symlink_to(setup, target_is_directory=True)

        for path in (str(root_link), f"{root_link}/"):
            with self.subTest(path=path):
                self.assertEqual(list(eval_client_mod.iter_local_setup_files(path)), [])
        self.assertEqual(
            dict(eval_client_mod.iter_local_setup_files(str(setup))),
            {
                "example_db/sqlite/setup.sql": str(scripts / "setup.sql"),
                "example_db/data/table.csv": str(tables / "table.csv"),
            },
        )

    def test_setup_upload_respects_remaining_byte_limit(self):
        setup = Path(self.tmp) / "setup"
        scripts = setup / "example_db" / "sqlite"
        scripts.mkdir(parents=True)
        (scripts / "setup.sql").write_bytes(b"SELECT 1;")
        with self.assertRaisesRegex(ValueError, "Uploaded resources exceed 10 bytes"):
            eval_client_mod._collect_config_resources(
                {"setup_directory": str(setup)},
                self.tmp,
                initial_bytes=2,
                max_upload_bytes=10,
            )

    async def test_eval_client_uploads_relative_absolute_and_release_smoke_datasets(self):
        # 1. Release smoke config (relative path from repo root)
        smoke_cfg_path = os.path.join(
            _REPO_ROOT, ".ci", "release", "release_smoke_config.yaml"
        )
        orig_cwd = os.getcwd()
        os.chdir(_REPO_ROOT)
        try:
            smoke_req = eval_client_mod.build_eval_config_request(
                smoke_cfg_path
            )
            addresses = [r.address for r in smoke_req.resources]
            self.assertTrue({
                ".ci/release/release_smoke.evalset.json",
                "datasets/bat/db_configs/sqlite.yaml",
                "datasets/model_configs/gemini_4_neon_model.yaml",
            }.issubset(addresses))
            smoke_run = yaml.safe_load(smoke_req.yaml_config)
            setup_prefix = smoke_run["setup_directory"]
            self.assertEqual(setup_prefix, eval_client_mod._CLIENT_SETUP_DIR_PREFIX)
            self.assertIn(f"{setup_prefix}/db_blog/sqlite/setup.sql", addresses)
            self.assertIn(f"{setup_prefix}/db_blog/data/tbl_posts.csv", addresses)
            with patch.dict(
                os.environ,
                {
                    "EVALBENCH_HOST": "127.0.0.1",
                    "PORT": str(self.port),
                    "EVALBENCH_INSECURE": "true",
                },
            ):
                client = eval_client_mod.EvalbenchClient("local")
                self.addCleanup(
                    lambda: get_SessionManager().delete_session(
                        dict(client.metadata)["client-rpc-id"]
                    )
                )
                try:
                    resp = await client.set_evalconfig(smoke_cfg_path)
                    self.assertEqual(resp.response, "ack")
                    items = [item async for item in client.get_evalinputs()]
                    self.assertGreater(len(items), 0)
                finally:
                    await client.channel.close()
        finally:
            os.chdir(orig_cwd)

        # 2. Absolute dataset_config path mapped to safe relative address
        abs_ds = os.path.join(self.outside, "local_abs_dea.json")
        with open(abs_ds, "w", encoding="utf-8") as f:
            json.dump({"scenarios": [{"id": "abs-case"}]}, f)
        abs_cfg = os.path.join(self.outside, "abs_run.yaml")
        with open(abs_cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                {"dataset_config": abs_ds, "dataset_format": "dea-format"}, f
            )
        abs_req = eval_client_mod.build_eval_config_request(abs_cfg)
        self.assertEqual(len(abs_req.resources), 1)
        self.assertFalse(os.path.isabs(abs_req.resources[0].address))
        self.assertNotIn("..", abs_req.resources[0].address)

        sid_abs = self._sid("client_abs_upload")
        resp = await self.stub.EvalConfig(
            abs_req, metadata=[("client-rpc-id", sid_abs)]
        )
        self.assertEqual(resp.response, "ack")
        items = await self._list_inputs(sid_abs)
        self.assertEqual(len(items), 1)
        self.assertIn("abs-case", items[0].payload)

        # 3. Parent-relative path and dict prompts_file
        nested_cfg_dir = os.path.join(self.outside, "configs")
        os.makedirs(nested_cfg_dir)
        parent_cfg = os.path.join(nested_cfg_dir, "parent_run.yaml")
        with open(parent_cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                {
                    "dataset_config": {
                        "prompts_file": "../local_abs_dea.json"
                    },
                    "dataset_format": "dea-format",
                },
                f,
            )
        parent_req = eval_client_mod.build_eval_config_request(parent_cfg)
        self.assertEqual(len(parent_req.resources), 1)
        self.assertNotIn("..", parent_req.resources[0].address)
        sid_parent = self._sid("client_parent_upload")
        resp = await self.stub.EvalConfig(
            parent_req, metadata=[("client-rpc-id", sid_parent)]
        )
        self.assertEqual(resp.response, "ack")
        items = await self._list_inputs(sid_parent)
        self.assertEqual(len(items), 1)
        self.assertIn("abs-case", items[0].payload)

        # 4. bird-interact dataset_directory uploads only schema/kb files,
        # skips prompts_file duplicate and unrelated YAML/text files.
        bird_dir = os.path.join(self.outside, "bird_local")
        os.makedirs(os.path.join(bird_dir, "db1"))
        bird_prompts = os.path.join(bird_dir, "prompts.jsonl")
        with open(bird_prompts, "w", encoding="utf-8") as f:
            f.write(_bird_interact_line("db1") + "\n")
        with open(
            os.path.join(bird_dir, "db1", "db1_schema.txt"), "w", encoding="utf-8"
        ) as f:
            f.write("CREATE TABLE uploaded_tbl (x INT);\n")
        with open(
            os.path.join(bird_dir, "db1", "db1_kb.jsonl"), "w", encoding="utf-8"
        ) as f:
            f.write(json.dumps({"id": 1, "text": "kb_fact"}) + "\n")
        with open(
            os.path.join(bird_dir, "db1", "unused_extra.txt"),
            "w",
            encoding="utf-8",
        ) as f:
            f.write("should not upload\n")
        with open(
            os.path.join(bird_dir, "unrelated.yaml"), "w", encoding="utf-8"
        ) as f:
            f.write("secret: !ENV ${SHOULD_NOT_LOAD}\n")
        bird_cfg = os.path.join(self.outside, "bird_run.yaml")
        with open(bird_cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                {
                    "dataset_config": bird_prompts,
                    "dataset_directory": bird_dir,
                    "dataset_format": "bird-interact-format",
                },
                f,
            )
        bird_req = eval_client_mod.build_eval_config_request(bird_cfg)
        bird_addrs = [r.address for r in bird_req.resources]
        self.assertEqual(
            bird_addrs,
            [
                "client_uploads/0_prompts.jsonl",
                "google3/client_uploads/dataset_directory/db1/db1_schema.txt",
                "google3/client_uploads/dataset_directory/db1/db1_kb.jsonl",
            ],
        )
        sid_bird = self._sid("client_bird_upload")
        resp = await self.stub.EvalConfig(
            bird_req, metadata=[("client-rpc-id", sid_bird)]
        )
        self.assertEqual(resp.response, "ack")
        bird_session_cfg = get_SessionManager().get_session(sid_bird)["config"]
        bird_loaded = eval_service._load_client_dataset(
            bird_session_cfg["dataset_config"],
            bird_session_cfg,
            session_dir=os.path.join(self.session_root, sid_bird),
        )
        self.assertEqual(len(bird_loaded["dql"]), 1)
        self.assertIn("uploaded_tbl", bird_loaded["dql"][0].payload["schema"])
        self.assertIn("kb_fact", bird_loaded["dql"][0].payload["knowledge"])

        # 5. Non-bird-interact format does not upload dataset_directory files.
        non_bird_cfg = os.path.join(self.outside, "non_bird_run.yaml")
        with open(non_bird_cfg, "w", encoding="utf-8") as f:
            yaml.safe_dump(
                {
                    "dataset_config": abs_ds,
                    "dataset_directory": bird_dir,
                    "dataset_format": "dea-format",
                },
                f,
            )
        non_bird_req = eval_client_mod.build_eval_config_request(non_bird_cfg)
        self.assertEqual(
            [r.address for r in non_bird_req.resources],
            ["client_uploads/0_local_abs_dea.json"],
        )

        # 6. Upload exceeding the 32 MiB cap fails fast with ValueError.
        with patch.object(eval_client_mod, "_MAX_UPLOAD_BYTES", 32):
            with self.assertRaises(ValueError):
                eval_client_mod.build_eval_config_request(abs_cfg)

    def test_local_cli_load_dataset_from_json_remains_unconfined(self):
        # Local CLI callers omit session_dir and keep full local path support.
        local_ds = os.path.join(self.outside, "cli_dea.json")
        with open(local_ds, "w", encoding="utf-8") as f:
            json.dump({"scenarios": [{"id": "local-cli"}]}, f)
        loaded = dataset_mod.load_dataset_from_json(
            local_ds, {"dataset_format": "dea-format"}
        )
        self.assertEqual(len(loaded["dea-format"]), 1)
        # Integer paths are still rejected even without session_dir.
        with self.assertRaises(ValueError):
            dataset_mod.load_dataset_from_json(
                3, {"dataset_format": "dea-format"}
            )


if __name__ == "__main__":
    unittest.main()
