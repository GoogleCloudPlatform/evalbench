"""Tests for the gcloud and npm credential setup of the CLI generators."""

import errno
import json
import os
import stat
import subprocess
import sys
import types
from unittest.mock import patch

import pytest

import generators.models.claude_code as claude_mod
from util.context import rpc_id_var
from generators.models.agent_cli import (
    AgentCliGenerator,
    write_owner_only_file,
)
from generators.models.codex_cli import CodexCliGenerator
from generators.models.gemini_cli import GeminiCliGenerator

ADC_NAME = "application_default_credentials.json"
SERVER_ARGV = ["/evalbench/evalbench/eval_server.py"]


def _homes(tmp_path, with_adc=True):
    """Returns (real_home, fake_home). The fake home is a session sandbox."""
    real_gcloud = tmp_path / "real_home" / ".config" / "gcloud"
    real_gcloud.mkdir(parents=True)
    if with_adc:
        (real_gcloud / ADC_NAME).write_text('{"refresh_token": "host-token"}')
    fake_home = tmp_path / "sessions" / "s1" / "fake_home"
    fake_home.mkdir(parents=True)
    return str(tmp_path / "real_home"), str(fake_home)


def _setup(env, real_home, fake_home):
    # The method does not read self.
    AgentCliGenerator._setup_gcloud_credentials(
        None, env, real_home, fake_home)


def _gcloud_dir(home):
    return os.path.join(home, ".config", "gcloud")


def test_local_run_copies_adc_into_the_sandbox(tmp_path, monkeypatch):
    """A local run uses the login of the developer."""
    monkeypatch.setattr(sys, "argv", ["pytest"])
    real_home, fake_home = _homes(tmp_path)
    env = {}

    _setup(env, real_home, fake_home)

    assert os.path.exists(os.path.join(_gcloud_dir(fake_home), ADC_NAME))
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == os.path.join(
        _gcloud_dir(real_home), ADC_NAME)
    assert env["CLOUDSDK_CONFIG"] == _gcloud_dir(real_home)


def test_eval_server_keeps_credentials_off_the_session_volume(
    tmp_path, monkeypatch
):
    """On the eval server no credential file is copied into the sandbox, and
    gcloud does not use the gcloud config of the server."""
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    real_home, fake_home = _homes(tmp_path)
    env = {}

    _setup(env, real_home, fake_home)

    assert os.listdir(fake_home) == []
    assert env["CLOUDSDK_CONFIG"] == _gcloud_dir(fake_home)
    # The CLI reads the ADC file in place.
    assert env["GOOGLE_APPLICATION_CREDENTIALS"] == os.path.join(
        _gcloud_dir(real_home), ADC_NAME)


def test_eval_server_without_adc_file_sets_no_credential_path(
    tmp_path, monkeypatch
):
    """Without an ADC file, the CLI and gcloud use the metadata server."""
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    real_home, fake_home = _homes(tmp_path, with_adc=False)
    env = {}

    _setup(env, real_home, fake_home)

    assert "GOOGLE_APPLICATION_CREDENTIALS" not in env
    assert env["CLOUDSDK_CONFIG"] == _gcloud_dir(fake_home)
    assert os.listdir(fake_home) == []


def test_eval_server_keeps_a_configured_cloudsdk_config(tmp_path, monkeypatch):
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    real_home, fake_home = _homes(tmp_path)
    env = {"CLOUDSDK_CONFIG": "/configured/gcloud"}

    _setup(env, real_home, fake_home)

    assert env["CLOUDSDK_CONFIG"] == "/configured/gcloud"


def _run_npm_auth(tmp_path, token="npm-token-123"):
    """Runs GeminiCliGenerator._setup_npm_auth with a stubbed gcloud."""
    fake_home = tmp_path / "fake_home"
    real_home = tmp_path / "real_home"
    fake_home.mkdir(exist_ok=True)
    real_home.mkdir(exist_ok=True)
    generator = types.SimpleNamespace(
        fake_home=str(fake_home), real_home=str(real_home))
    gcloud = subprocess.CompletedProcess([], 0, stdout=token + "\n", stderr="")
    with patch(
        "generators.models.gemini_cli.subprocess.run", return_value=gcloud
    ):
        GeminiCliGenerator._setup_npm_auth(generator)
    return fake_home / ".npmrc"


def _mode(path):
    return stat.S_IMODE(os.lstat(path).st_mode)


def test_npmrc_with_the_access_token_is_owner_only(tmp_path):
    npmrc = _run_npm_auth(tmp_path)

    assert "npm-token-123" in npmrc.read_text()
    assert _mode(npmrc) == 0o600


def test_existing_npmrc_mode_is_tightened(tmp_path):
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    npmrc = fake_home / ".npmrc"
    npmrc.write_text("registry=https://registry.npmjs.org/\n")
    os.chmod(npmrc, 0o644)

    _run_npm_auth(tmp_path)

    assert "registry=https://registry.npmjs.org/" in npmrc.read_text()
    assert _mode(npmrc) == 0o600


def test_npmrc_symlink_is_replaced_and_not_followed(tmp_path):
    """A symlink in the fake home must not make the harness write the token
    into another file."""
    host_file = tmp_path / "host_file"
    host_file.write_text("host content\n")
    fake_home = tmp_path / "fake_home"
    fake_home.mkdir()
    os.symlink(host_file, fake_home / ".npmrc")

    npmrc = _run_npm_auth(tmp_path)

    assert host_file.read_text() == "host content\n"
    assert not os.path.islink(npmrc)
    assert "host content" not in npmrc.read_text()
    assert "npm-token-123" in npmrc.read_text()


def test_is_shared_sandbox_checks_basename_and_empty_argv(monkeypatch):
    monkeypatch.setattr(sys, "argv", ["/evalbench/evalbench/eval_server.py"])
    assert AgentCliGenerator._is_shared_sandbox() is True

    monkeypatch.setattr(sys, "argv", ["eval_server.py"])
    assert AgentCliGenerator._is_shared_sandbox() is True

    monkeypatch.setattr(sys, "argv", [])
    assert AgentCliGenerator._is_shared_sandbox() is False

    monkeypatch.setattr(sys, "argv", ["/tmp/not_eval_server.py"])
    assert AgentCliGenerator._is_shared_sandbox() is False

    monkeypatch.setattr(sys, "argv", ["/evalbench/container/case_runner.py"])
    assert AgentCliGenerator._is_shared_sandbox() is False


def test_write_owner_only_file_creates_and_tightens_mode(tmp_path):
    base = tmp_path / "sandbox"
    base.mkdir()
    target = base / ".claude" / "mcp_servers.json"

    old_umask = os.umask(0o022)
    try:
        write_owner_only_file(str(target), '{"a": 1}', base_dir=str(base))
        assert target.read_text() == '{"a": 1}'
        assert _mode(target) == 0o600

        os.chmod(target, 0o644)
        write_owner_only_file(str(target), '{"a": 2}', base_dir=str(base))
        assert target.read_text() == '{"a": 2}'
        assert _mode(target) == 0o600
    finally:
        os.umask(old_umask)


def test_write_owner_only_file_rejects_symlinks_hardlinks_fifo_and_traversal(
    tmp_path,
):
    base = tmp_path / "sandbox"
    base.mkdir()
    victim = tmp_path / "victim.txt"
    victim.write_text("original")

    # Symlink target (existing and dangling).
    link_target = base / "link.json"
    os.symlink(victim, link_target)
    with pytest.raises(OSError):
        write_owner_only_file(str(link_target), "secret", base_dir=str(base))
    assert victim.read_text() == "original"

    dangling_victim = tmp_path / "dangling.txt"
    dangling_link = base / "dangling.json"
    os.symlink(dangling_victim, dangling_link)
    with pytest.raises(OSError):
        write_owner_only_file(str(dangling_link), "secret", base_dir=str(base))
    assert not dangling_victim.exists()

    # Symlink parent directory below base_dir.
    victim_dir = tmp_path / "victim_dir"
    victim_dir.mkdir()
    os.symlink(victim_dir, base / ".claude")
    with pytest.raises(OSError):
        write_owner_only_file(
            str(base / ".claude" / "mcp_servers.json"),
            "secret",
            base_dir=str(base),
        )
    assert list(victim_dir.iterdir()) == []

    # Symlink base_dir itself.
    symlink_base = tmp_path / "symlink_base"
    os.symlink(victim_dir, symlink_base)
    with pytest.raises(OSError):
        write_owner_only_file(
            str(symlink_base / "file.json"),
            "secret",
            base_dir=str(symlink_base),
        )
    assert list(victim_dir.iterdir()) == []

    # Hardlink target must be rejected without truncating the victim file.
    hardlink = base / "hardlink.json"
    os.link(victim, hardlink)
    with pytest.raises(OSError, match="hardlinked"):
        write_owner_only_file(str(hardlink), "secret", base_dir=str(base))
    assert victim.read_text() == "original"

    # FIFO without a reader fails immediately (ENXIO), never blocks.
    fifo_path = base / "fifo.json"
    os.mkfifo(fifo_path)
    with pytest.raises(OSError) as exc_info:
        write_owner_only_file(str(fifo_path), "secret", base_dir=str(base))
    assert exc_info.value.errno == errno.ENXIO

    # FIFO with an open reader fails non-regular check without writing data.
    reader_fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
    try:
        with pytest.raises(OSError, match="non-regular"):
            write_owner_only_file(str(fifo_path), "secret", base_dir=str(base))
        assert os.read(reader_fd, 64) == b""
    finally:
        os.close(reader_fd)

    # Parent-directory traversal and base_dir itself are rejected.
    with pytest.raises(ValueError, match="escapes"):
        write_owner_only_file(
            str(base / ".." / "victim.txt"), "secret", base_dir=str(base)
        )
    with pytest.raises(ValueError, match="escapes"):
        write_owner_only_file(str(base), "secret", base_dir=str(base))
    assert victim.read_text() == "original"


def _make_fake_gcloud(tmp_path, token="fake-gcloud-token"):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    gcloud = bin_dir / "gcloud"
    gcloud.write_text(f"#!/bin/sh\nprintf '{token}\\n'\n")
    gcloud.chmod(0o755)
    return bin_dir


def test_claude_eval_server_isolates_credentials_and_omits_static_bearer(
    tmp_path, monkeypatch
):
    bin_dir = _make_fake_gcloud(tmp_path, "host-bearer-secret")
    real_home = tmp_path / "real_home"
    (real_home / ".claude").mkdir(parents=True)
    (real_home / ".claude" / ".credentials.json").write_text(
        '{"claudeAiOauth": "host-oauth"}'
    )
    adc_src = tmp_path / "impersonated_adc.json"
    adc_src.write_text('{"refresh_token": "host-adc"}')

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    monkeypatch.setattr(
        claude_mod, "SESSIONS_ROOT", str(tmp_path / "tmp_sessions")
    )

    session_id = "claude_server_session_0123456789"
    token = rpc_id_var.set(session_id)
    old_umask = os.umask(0o022)
    try:
        gen = claude_mod.ClaudeCodeGenerator(
            {
                "use_vertex": True,
                "env": {"GOOGLE_APPLICATION_CREDENTIALS": str(adc_src)},
                "setup": {
                    "mcp_servers": {
                        "sql": {
                            "httpUrl": "https://sqladmin.googleapis.com/mcp",
                            "authProviderType": "google_credentials",
                            "headers": {"X-Goog-User-Project": "proj-1"},
                        }
                    }
                },
            }
        )
    finally:
        os.umask(old_umask)
        rpc_id_var.reset(token)

    fake_home = tmp_path / "tmp_sessions" / session_id / "fake_home"
    assert not (
        fake_home / ".config" / "gcloud" / ADC_NAME
    ).exists()
    assert not (fake_home / ".claude" / ".credentials.json").exists()
    assert gen.env["GOOGLE_APPLICATION_CREDENTIALS"] == str(adc_src)
    assert gen.env["CLOUDSDK_CONFIG"] == _gcloud_dir(str(fake_home))

    mcp_path = fake_home / ".claude" / "mcp_servers.json"
    assert _mode(mcp_path) == 0o600
    mcp_data = json.loads(mcp_path.read_text())
    sql_cfg = mcp_data["mcpServers"]["sql"]
    assert "Authorization" not in sql_cfg.get("headers", {})
    assert sql_cfg["headers"]["X-Goog-User-Project"] == "proj-1"
    assert "headersHelper" in sql_cfg
    assert "gcloud auth application-default print-access-token" in sql_cfg[
        "headersHelper"
    ]


def test_claude_eval_server_sets_cloudsdk_config_when_use_vertex_is_false(
    tmp_path, monkeypatch
):
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    monkeypatch.setattr(
        claude_mod, "SESSIONS_ROOT", str(tmp_path / "tmp_sessions")
    )

    session_id = "claude_api_session_0123456789abc"
    token = rpc_id_var.set(session_id)
    try:
        gen = claude_mod.ClaudeCodeGenerator(
            {
                "use_vertex": False,
                "env": {"ANTHROPIC_API_KEY": "sk-ant-test"},
            }
        )
    finally:
        rpc_id_var.reset(token)

    fake_home = tmp_path / "tmp_sessions" / session_id / "fake_home"
    assert gen.use_vertex is False
    assert gen.env["CLOUDSDK_CONFIG"] == _gcloud_dir(str(fake_home))


def test_claude_fetch_gcloud_access_token_server_mode_validates_scopes_first(
    monkeypatch,
):
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    gen = object.__new__(claude_mod.ClaudeCodeGenerator)
    gen.env = {}

    with pytest.raises(ValueError, match="Invalid or unsafe OAuth scope"):
        gen._fetch_gcloud_access_token(scopes=["$(whoami)"])

    with patch("generators.models.claude_code.subprocess.run") as mock_run:
        token = gen._fetch_gcloud_access_token(
            scopes=["https://www.googleapis.com/auth/cloud-platform"]
        )
        assert token == ""
        mock_run.assert_not_called()


def test_claude_local_mode_copies_owner_only_and_tightens_reused_files(
    tmp_path, monkeypatch
):
    bin_dir = _make_fake_gcloud(tmp_path, "local-bearer-token")
    real_home = tmp_path / "real_home"
    (real_home / ".claude").mkdir(parents=True)
    (real_home / ".claude" / ".credentials.json").write_text(
        '{"claudeAiOauth": "local-oauth"}'
    )
    adc_src = tmp_path / "local_adc.json"
    adc_src.write_text('{"refresh_token": "local-adc"}')

    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ.get('PATH', '')}")
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    monkeypatch.setattr(sys, "argv", ["pytest"])
    monkeypatch.chdir(tmp_path)

    cfg = {
        "use_vertex": True,
        "env": {"GOOGLE_APPLICATION_CREDENTIALS": str(adc_src)},
        "setup": {
            "mcp_servers": {
                "sql": {
                    "httpUrl": "https://sqladmin.googleapis.com/mcp",
                    "authProviderType": "google_credentials",
                }
            }
        },
    }

    old_umask = os.umask(0o022)
    try:
        gen1 = claude_mod.ClaudeCodeGenerator(cfg)
        fake_home = tmp_path / ".venv" / "fake_home_claude"
        adc_dst = fake_home / ".config" / "gcloud" / ADC_NAME
        creds_dst = fake_home / ".claude" / ".credentials.json"
        mcp_dst = fake_home / ".claude" / "mcp_servers.json"

        assert gen1.env["GOOGLE_APPLICATION_CREDENTIALS"] == str(adc_dst)
        assert _mode(adc_dst) == 0o600
        assert _mode(creds_dst) == 0o600
        assert _mode(mcp_dst) == 0o600
        mcp_data = json.loads(mcp_dst.read_text())
        assert (
            mcp_data["mcpServers"]["sql"]["headers"]["Authorization"]
            == "Bearer local-bearer-token"
        )

        # Widen permissions in a reused sandbox and confirm next run tightens.
        os.chmod(adc_dst, 0o644)
        os.chmod(creds_dst, 0o644)
        os.chmod(mcp_dst, 0o644)

        claude_mod.ClaudeCodeGenerator(
            {
                "use_vertex": True,
                "env": {"GOOGLE_APPLICATION_CREDENTIALS": str(adc_src)},
                "setup": cfg["setup"],
            }
        )
        assert _mode(adc_dst) == 0o600
        assert _mode(creds_dst) == 0o600
        assert _mode(mcp_dst) == 0o600
    finally:
        os.umask(old_umask)


def test_claude_mcp_servers_rejects_symlink_target(tmp_path, monkeypatch):
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.setattr(sys, "argv", SERVER_ARGV)
    monkeypatch.setattr(
        claude_mod, "SESSIONS_ROOT", str(tmp_path / "tmp_sessions")
    )

    session_id = "claude_symlink_session_012345678"
    s1_claude = (
        tmp_path / "tmp_sessions" / session_id / "fake_home" / ".claude"
    )
    s1_claude.mkdir(parents=True)
    victim = tmp_path / "victim_mcp.txt"
    victim.write_text("untouched")
    os.symlink(victim, s1_claude / "mcp_servers.json")

    token = rpc_id_var.set(session_id)
    try:
        with pytest.raises(OSError):
            claude_mod.ClaudeCodeGenerator(
                {
                    "use_vertex": True,
                    "setup": {
                        "mcp_servers": {
                            "sql": {
                                "httpUrl": "https://sqladmin.googleapis.com/mcp",
                                "authProviderType": "google_credentials",
                            }
                        }
                    },
                }
            )
    finally:
        rpc_id_var.reset(token)
    assert victim.read_text() == "untouched"


def test_codex_auth_json_owner_only_and_rejects_symlink_and_hardlink(tmp_path):
    fake_home = tmp_path / "fake_home"
    codex_dir = fake_home / ".codex"
    codex_dir.mkdir(parents=True)
    gen = types.SimpleNamespace(
        fake_home=str(fake_home), codex_config_dir=str(codex_dir)
    )

    old_umask = os.umask(0o022)
    try:
        CodexCliGenerator._write_codex_auth_json(gen, "sk-test-1")
        auth_path = codex_dir / "auth.json"
        assert _mode(auth_path) == 0o600
        assert json.loads(auth_path.read_text())["OPENAI_API_KEY"] == "sk-test-1"

        os.chmod(auth_path, 0o644)
        CodexCliGenerator._write_codex_auth_json(gen, "sk-test-2")
        assert _mode(auth_path) == 0o600
        assert json.loads(auth_path.read_text())["OPENAI_API_KEY"] == "sk-test-2"
    finally:
        os.umask(old_umask)

    victim = tmp_path / "victim_codex.txt"
    victim.write_text("untouched")
    auth_path.unlink()
    os.symlink(victim, auth_path)
    with pytest.raises(OSError):
        CodexCliGenerator._write_codex_auth_json(gen, "sk-secret")
    assert victim.read_text() == "untouched"

    auth_path.unlink()
    os.link(victim, auth_path)
    with pytest.raises(OSError, match="hardlinked"):
        CodexCliGenerator._write_codex_auth_json(gen, "sk-secret")
    assert victim.read_text() == "untouched"


def test_codex_uses_is_shared_sandbox(tmp_path, monkeypatch):
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(sys, "argv", ["/tmp/not_eval_server.py"])

    gen = CodexCliGenerator({"model": "gpt-4"})
    assert gen.fake_home == str(tmp_path / ".venv" / "fake_home_codex")
