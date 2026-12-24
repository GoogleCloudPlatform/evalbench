"""Tests for session ID and resource path validation."""

import contextvars
import errno
import importlib
import os
import sys
import threading
import unittest
from types import SimpleNamespace

import grpc
import pytest
import yaml

# Ensure evalproto is in sys.path so the generated stubs resolve.
_PROTO_DIR = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "evalproto"
)
if _PROTO_DIR not in sys.path:
    sys.path.insert(0, _PROTO_DIR)

from util import sessionmgr
from util.sessionmgr import SessionManager, safe_script_path, validate_session_id


@pytest.fixture
def session_root(tmp_path, monkeypatch):
    root = tmp_path / "sessions"
    root.mkdir()
    monkeypatch.setattr(sessionmgr, "SESSION_RESOURCES_PATH", str(root))
    return root


@pytest.fixture
def manager():
    # Skip __init__ so no reaper thread starts.
    return object.__new__(SessionManager)


def _resource(address, content=b"data"):
    return SimpleNamespace(address=address, content=content)


_SID = "session_id_0123456789abcdef01234"


@pytest.mark.parametrize(
    "session_id",
    [None, "", "a" * 15, "default", "a" * 129, "..", "../etc", "abc\n"],
)
def test_rejects_unsafe_session_id(session_id):
    with pytest.raises(ValueError):
        validate_session_id(session_id)


def test_writes_inside_session_dir(session_root, manager):
    manager.write_resource_files(_SID, [_resource("sub/file.yaml", b"ok")])
    assert (session_root / _SID / "sub" / "file.yaml").read_bytes() == b"ok"


@pytest.mark.parametrize("address", ["", "../x", "/etc/cron.d/x"])
def test_rejects_escaping_address(session_root, manager, address):
    with pytest.raises(ValueError):
        manager.write_resource_files(
            _SID, [_resource("ok.yaml"), _resource(address)])
    # No partial write, not even the valid resource.
    assert not (session_root / _SID).exists()


@pytest.mark.parametrize("addresses", [["a/b", "a"], ["a", "a/b/c"]])
def test_rejects_conflicting_addresses(session_root, manager, addresses):
    with pytest.raises(ValueError):
        manager.write_resource_files(
            _SID, [_resource(address) for address in addresses])
    assert not (session_root / _SID).exists()


@pytest.mark.parametrize(
    "existing_dir, existing_file, address",
    [("", "a", "a/b"), ("a", "a/b", "a")],
)
def test_rejects_conflict_with_existing_files(
        session_root, manager, existing_dir, existing_file, address):
    (session_root / _SID / existing_dir).mkdir(parents=True, exist_ok=True)
    (session_root / _SID / existing_file).write_bytes(b"old")
    with pytest.raises(ValueError):
        manager.write_resource_files(
            _SID, [_resource("ok.yaml"), _resource(address)])
    assert not (session_root / _SID / "ok.yaml").exists()


def test_rejects_symlink_escape(session_root, manager, tmp_path):
    (session_root / _SID).mkdir()
    os.symlink(tmp_path, session_root / _SID / "link")
    with pytest.raises(ValueError):
        manager.write_resource_files(_SID, [_resource("link/x")])
    assert not (tmp_path / "x").exists()


def test_safe_script_path_accepts_files_inside_session_dir(session_root):
    session_dir = session_root / "sid"
    session_dir.mkdir()
    script = session_dir / "scripts" / "setup.sh"
    script.parent.mkdir()
    script.write_text("#!/bin/bash\n")
    assert safe_script_path(str(session_dir), str(script)) == os.path.realpath(
        str(script)
    )
    # Path may not exist on disk yet during EvalConfig before resource writes.
    pending = session_dir / "new_dir" / "teardown.sh"
    assert safe_script_path(str(session_dir), str(pending)) == os.path.realpath(
        str(pending)
    )


def test_safe_script_path_allows_symlink_above_session_dir(tmp_path):
    real_root = tmp_path / "real_root"
    real_root.mkdir()
    link_root = tmp_path / "link_root"
    os.symlink(real_root, link_root)
    session_dir = link_root / "sid"
    (real_root / "sid").mkdir()
    script = session_dir / "setup.sh"
    script.write_text("#!/bin/bash\n")
    expected = os.path.realpath(str(script))
    assert safe_script_path(str(session_dir), str(script)) == expected
    # Also accept a script path already expressed via the canonical root.
    canonical_script = real_root / "sid" / "setup.sh"
    assert (
        safe_script_path(str(session_dir), str(canonical_script)) == expected
    )


@pytest.mark.parametrize(
    "bad_path",
    [
        None,
        "",
        "   ",
        False,
        0,
        [],
        {},
        123,
        ["setup.sh"],
        True,
        "setup.sh",
        "../setup.sh",
        "/etc/passwd",
        "/bin/sh",
    ],
)
def test_safe_script_path_rejects_invalid_or_outside_paths(
    session_root, bad_path
):
    session_dir = session_root / "sid"
    session_dir.mkdir()
    with pytest.raises(ValueError):
        safe_script_path(str(session_dir), bad_path)


def test_safe_script_path_rejects_traversal_sibling_dir_and_nul(session_root):
    session_dir = session_root / "sid"
    session_dir.mkdir()
    subdir = session_dir / "sub"
    subdir.mkdir()
    for bad in (
        str(session_dir),
        str(subdir),
        f"{session_dir}/setup.sh\x00.txt",
        f"{session_dir}/../other/evil.sh",
        f"{session_dir}/sub/../../sid/setup.sh",
        str(session_root / "sid_other" / "setup.sh"),
    ):
        with pytest.raises(ValueError):
            safe_script_path(str(session_dir), bad)


def test_safe_script_path_rejects_symlinks(session_root, tmp_path):
    session_dir = session_root / "sid"
    session_dir.mkdir()
    outside_file = tmp_path / "outside.sh"
    outside_file.write_text("#!/bin/bash\n")
    inside_file = session_dir / "real.sh"
    inside_file.write_text("#!/bin/bash\n")

    ext_file_link = session_dir / "ext_link.sh"
    os.symlink(outside_file, ext_file_link)
    int_file_link = session_dir / "int_link.sh"
    os.symlink(inside_file, int_file_link)
    ext_dir_link = session_dir / "ext_dir"
    os.symlink(tmp_path, ext_dir_link)
    real_subdir = session_dir / "sub"
    real_subdir.mkdir()
    int_dir_link = session_dir / "int_dir"
    os.symlink(real_subdir, int_dir_link)
    dangling_link = session_dir / "dangling.sh"
    os.symlink(session_dir / "missing.sh", dangling_link)

    for linked in (
        ext_file_link,
        int_file_link,
        ext_dir_link / "outside.sh",
        int_dir_link / "setup.sh",
        dangling_link,
    ):
        with pytest.raises(ValueError):
            safe_script_path(str(session_dir), str(linked))

    symlinked_session = session_root / "sym_sid"
    os.symlink(session_dir, symlinked_session)
    with pytest.raises(ValueError):
        safe_script_path(str(symlinked_session), str(symlinked_session / "real.sh"))


def test_safe_script_path_rejects_fifo(session_root):
    if not hasattr(os, "mkfifo"):
        pytest.skip("os.mkfifo is unavailable on this platform")
    session_dir = session_root / "sid"
    session_dir.mkdir()
    fifo_path = session_dir / "pipe.sh"
    os.mkfifo(fifo_path)
    with pytest.raises(ValueError):
        safe_script_path(str(session_dir), str(fifo_path))


def test_prune_removes_symlink_but_keeps_target(session_root, manager):
    """A session entry that is a symlink is unlinked, not walked."""
    target_sid = "session_aaaa_0123456789abcdef012"
    link_sid = "session_bbbb_0123456789abcdef012"
    target = session_root / target_sid
    target.mkdir()
    (target / "keep.txt").write_text("x")
    os.symlink(target, session_root / link_sid)

    manager.prune_resource_files(link_sid)

    assert not os.path.lexists(session_root / link_sid)
    assert (target / "keep.txt").exists()


def test_load_sessions_removes_symlinked_entries(session_root, manager):
    """A symlink is unlinked at load. Its target is untouched."""
    target_sid = "session_aaaa_0123456789abcdef012"
    link_sid = "session_bbbb_0123456789abcdef012"
    target = session_root / target_sid
    target.mkdir()
    (target / "keep.txt").write_text("x")
    os.symlink(target, session_root / link_sid)
    manager.sessions = {}

    manager.load_sessions_from_disk()

    assert set(manager.sessions) == {target_sid}
    assert manager.sessions[target_sid].get("tombstone") is True
    assert not os.path.lexists(session_root / link_sid)
    assert (target / "keep.txt").exists()


def test_reap_expired_retries_failed_prune(session_root, manager):
    """A failed prune does not stop the pass. The session stays registered
    and the next pass retries it."""
    # The manager fixture skips __init__, so set what reap_expired reads.
    bad_sid = "session_bad_0123456789abcdef0123"
    good_sid = "session_good_0123456789abcdef012"
    manager.ttl = 1
    manager.lock = sessionmgr.RWLock()
    manager.sessions = {
        bad_sid: {"create_ts": 0.0, "session_id": bad_sid},
        good_sid: {"create_ts": 0.0, "session_id": good_sid},
    }
    (session_root / good_sid).mkdir()

    failing = {bad_sid}
    real_prune = manager.prune_resource_files

    def flaky_prune(sid):
        if sid in failing:
            raise OSError(errno.ENOTEMPTY, "Directory not empty")
        return real_prune(sid)

    manager.prune_resource_files = flaky_prune

    assert manager.reap_expired() == [good_sid]
    assert set(manager.sessions) == {bad_sid}
    assert not (session_root / good_sid).exists()

    # Once the cause is gone, the next pass prunes the session.
    failing.clear()
    assert manager.reap_expired() == [bad_sid]
    assert manager.sessions == {}


def test_conflict_check_fails_closed_outside_session_dir(session_root):
    # A path outside the session dir must raise. It must not loop forever.
    outside = str(session_root.parent / "elsewhere" / "x")
    errors = []

    def check():
        try:
            sessionmgr._check_path_conflicts(
                "sid", [(outside, _resource("x"))])
        except ValueError as e:
            errors.append(e)

    thread = threading.Thread(target=check, daemon=True)
    thread.start()
    thread.join(timeout=5)
    assert not thread.is_alive(), "_check_path_conflicts did not stop"
    assert errors


def test_prune_rejects_traversal_session_id(session_root, manager, tmp_path):
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep")
    with pytest.raises(ValueError):
        manager.prune_resource_files("../victim")
    assert (victim / "keep.txt").exists()


def test_load_sessions_skips_invalid_directory_names(session_root, manager):
    valid_sid = "valid_session_id_0123456789abcde"
    manager.sessions = {}
    (session_root / valid_sid).mkdir()
    (session_root / "lost+found").mkdir()
    manager.load_sessions_from_disk()
    assert set(manager.sessions) == {valid_sid}


def _fail_makedirs(*args, **kwargs):
    raise AssertionError(f"Unexpected os.makedirs{args}")


@pytest.mark.parametrize("module_name, class_name", [
    ("generators.models.gemini_cli", "GeminiCliGenerator"),
    ("generators.models.claude_code", "ClaudeCodeGenerator"),
    ("generators.models.codex_cli", "CodexCliGenerator"),
    ("generators.models.agy_cli", "AgyCliGenerator"),
])
def test_cli_generator_rejects_unsafe_config_session_id(
        monkeypatch, module_name, class_name):
    # Server mode ignores config session_id and rejects unset or "default"
    # RPC context values before creating any directories.
    from util.context import rpc_id_var

    generator_class = getattr(importlib.import_module(module_name), class_name)
    monkeypatch.setattr(sys, "argv", ["/evalbench/eval_server.py"])
    monkeypatch.setattr(os, "makedirs", _fail_makedirs)
    with pytest.raises(ValueError):
        contextvars.Context().run(generator_class, {"session_id": "../victim"})
    with pytest.raises(ValueError):
        contextvars.Context().run(
            generator_class, {"session_id": "a" * 32}
        )

    def _with_default():
        rpc_id_var.set("default")
        generator_class({"session_id": "a" * 32})

    with pytest.raises(ValueError):
        contextvars.Context().run(_with_default)


@pytest.mark.parametrize("module_name, class_name", [
    ("generators.models.gemini_cli", "GeminiCliGenerator"),
    ("generators.models.claude_code", "ClaudeCodeGenerator"),
    ("generators.models.codex_cli", "CodexCliGenerator"),
    ("generators.models.agy_cli", "AgyCliGenerator"),
])
def test_cli_generator_ignores_config_session_id_in_server_mode(
        monkeypatch, module_name, class_name):
    # A caller can upload model_config.yaml with another tenant's session_id.
    # In server mode, fake_home must always use rpc_id_var, never config.
    from util.context import rpc_id_var

    caller_sid = "caller_session_0123456789abcdef0"
    victim_sid = "victim_session_fedcba98765432100"
    created_paths = []

    class _StopAfterMakedirs(Exception):
        pass

    def _record_makedirs(path, *args, **kwargs):
        created_paths.append(path)
        raise _StopAfterMakedirs()

    generator_class = getattr(importlib.import_module(module_name), class_name)
    monkeypatch.setattr(sys, "argv", ["/evalbench/eval_server.py"])
    monkeypatch.setattr(os, "makedirs", _record_makedirs)

    def _run():
        rpc_id_var.set(caller_sid)
        with pytest.raises(_StopAfterMakedirs):
            generator_class({"session_id": victim_sid})

    contextvars.Context().run(_run)
    assert created_paths
    assert created_paths[0] == os.path.join(
        "/tmp_sessions", caller_sid, "fake_home"
    )
    assert victim_sid not in created_paths[0]


async def _start_server():
    from eval_service import EvalServicer, SessionManagerInterceptor
    from evalproto import eval_service_pb2_grpc

    server = grpc.aio.server(
        interceptors=[SessionManagerInterceptor("SessionManagerInterceptor")]
    )
    eval_service_pb2_grpc.add_EvalServiceServicer_to_server(
        EvalServicer(), server)
    port = server.add_insecure_port("127.0.0.1:0")
    await server.start()
    channel = grpc.aio.insecure_channel(f"127.0.0.1:{port}")
    return server, channel, eval_service_pb2_grpc.EvalServiceStub(channel)


class TestGrpcRejectsBadInput(unittest.IsolatedAsyncioTestCase):

    async def asyncSetUp(self):
        self.server, self.channel, self.stub = await _start_server()

    async def asyncTearDown(self):
        await self.channel.close()
        await self.server.stop(grace=0)

    async def test_rejects_missing_or_invalid_client_rpc_id(self):
        from evalproto import eval_request_pb2

        for metadata in [None, [("client-rpc-id", "../etc")]]:
            with self.subTest(metadata=metadata):
                with self.assertRaises(grpc.aio.AioRpcError) as e:
                    await self.stub.Ping(
                        eval_request_pb2.PingRequest(), metadata=metadata)
                self.assertEqual(
                    e.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)

    async def test_rejects_invalid_client_rpc_id_if_rpc_id_var_is_set(self):
        # The check must not depend on the rpc_id_var value that the RPC
        # inherits. RPC tasks copy the context at server start, so this
        # test starts its own server after it sets rpc_id_var.
        from evalproto import eval_request_pb2
        from util.context import rpc_id_var

        rpc_id_var.set("preset")
        server, channel, stub = await _start_server()
        try:
            with self.assertRaises(grpc.aio.AioRpcError) as e:
                await stub.Ping(
                    eval_request_pb2.PingRequest(),
                    metadata=[("client-rpc-id", "../etc")])
            self.assertEqual(
                e.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        finally:
            await channel.close()
            await server.stop(grace=0)

    async def test_eval_config_rejects_bad_address(self):
        from evalproto import eval_config_pb2
        from util import get_SessionManager

        request = eval_config_pb2.EvalConfigRequest(
            yaml_config=yaml.dump({"experiment_name": "x"}).encode("utf-8"),
            resources=[
                eval_config_pb2.Google3Resources(address="../../x", content=b"x")
            ],
        )
        try:
            with self.assertRaises(grpc.aio.AioRpcError) as e:
                await self.stub.EvalConfig(
                    request,
                    metadata=[("client-rpc-id", "traversaltest_0123456789abcdef")],
                )
            self.assertEqual(
                e.exception.code(), grpc.StatusCode.INVALID_ARGUMENT)
        finally:
            get_SessionManager().delete_session(
                "traversaltest_0123456789abcdef"
            )
