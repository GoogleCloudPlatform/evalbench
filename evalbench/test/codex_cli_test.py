import json
import os
import shutil
import sys
from unittest.mock import MagicMock, patch
import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from generators.models.agent_cli import AgentSetupError
from generators.models.codex_cli import CodexCliGenerator
from util import context
from util.safepath import SessionConfinementContextError, SessionPathConfinementError


@patch('generators.models.codex_cli.subprocess.Popen')
def test_execute_cli_command_passes_cwd(mock_popen, monkeypatch):
    monkeypatch.setenv("HOME", "/fake/real_home")

    with (
        patch('generators.models.codex_cli.os.makedirs'),
        patch('generators.models.codex_cli.open', create=True),
    ):
        generator = CodexCliGenerator({"model": "gpt-4"})

    mock_proc = MagicMock()
    mock_proc.stdout = []
    mock_proc.stderr = []
    mock_proc.returncode = 0
    mock_popen.return_value = mock_proc

    cli_cmd = generator.create_command("codex", "do something", cwd="/some/custom/cwd")
    assert cli_cmd.cwd == "/some/custom/cwd"

    generator.safe_generate(cli_cmd)

    mock_popen.assert_called_once()
    kwargs = mock_popen.call_args.kwargs
    assert kwargs.get("cwd") == "/some/custom/cwd"


@patch('generators.models.codex_cli.subprocess.Popen')
def test_execute_cli_command_default_cwd(mock_popen, monkeypatch):
    monkeypatch.setenv("HOME", "/fake/real_home")

    with (
        patch('generators.models.codex_cli.os.makedirs'),
        patch('generators.models.codex_cli.open', create=True),
    ):
        generator = CodexCliGenerator({"model": "gpt-4"})

    mock_proc = MagicMock()
    mock_proc.stdout = []
    mock_proc.stderr = []
    mock_proc.returncode = 0
    mock_popen.return_value = mock_proc

    cli_cmd = generator.create_command("codex", "do something")
    assert cli_cmd.cwd is None

    generator.safe_generate(cli_cmd)

    mock_popen.assert_called_once()
    kwargs = mock_popen.call_args.kwargs
    assert kwargs.get("cwd") == generator.fake_home


@pytest.fixture
def codex_sandbox(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    return tmp_path


@pytest.mark.parametrize("key, cli, prefix", [
    ("skills", "codex", ["codex"]),
    ("mcp_servers", "@openai/codex@latest", ["npm", "exec", "--yes", "@openai/codex@latest", "--"]),
])
def test_plugin_without_skills_uses_merged_env(codex_sandbox, monkeypatch, key, cli, prefix):
    monkeypatch.setenv("PARENT_VAR", "parent_value")
    repo = codex_sandbox / "repo"
    repo.mkdir()
    plugin = {
        "action": "install_from_repo", "url": "https://example.org/repo.git",
        "plugin": "my-plugin", "marketplace_name": "local", "config": {"region": "us"},
    }
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(repo)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
    ):
        generator = CodexCliGenerator({
            "codex_cli_version": cli, "env": {"GENERATOR_VAR": "gen_value"}, "setup": {key: [plugin]},
        })

    run.assert_called_once()
    cmd, operation, passed_env = run.call_args.args
    assert cmd == prefix + ["plugin", "add", "my-plugin@local"]
    assert operation == "Plugin installation"
    assert run.call_args.kwargs["cwd"] == generator.fake_home
    assert passed_env["PARENT_VAR"] == "parent_value"
    assert passed_env["GENERATOR_VAR"] == "gen_value"
    assert passed_env["HOME"] == generator.fake_home
    assert generator.enabled_plugins == {"my-plugin@local": {"region": "us"}}


@pytest.mark.parametrize("skills", [{"action": "install_from_repo"}, {}, "plugin", None])
def test_non_list_skills_stop_setup(codex_sandbox, skills):
    with pytest.raises(AgentSetupError, match="codex_cli setup.skills: Expected a list"):
        CodexCliGenerator({"setup": {"skills": skills}})


@pytest.mark.parametrize("invalid", [
    {"plugin": ""}, {"plugin": None}, {"plugin": "--help"}, {"plugin_name": False},
    {"config": []}, {"config": False}, {"config": None}, {"config": "private"},
    {"plugin": "other@repo"}, {"marketplace_name": ""}, {"marketplace_name": None},
    {"marketplace_name": "bad\x00name"}, {"marketplace_name": "bad@name"},
    {"skills": []}, {"skills": [""]}, {"skills": [False]}, {"skill_names": None},
    {"skill_names": "first"}, {"skill": False}, {"name": " "}, {"skills": [], "skill": "first"},
    {"skill": "first", "name": "second"}, {"skills": ["first"], "skill_names": ["second"]},
    {"skill": "first", "skills": ["first", "second"]}, {"plugin": "first", "plugin_name": "second"},
])
def test_invalid_plugin_config_stops_before_clone(codex_sandbox, invalid):
    plugin = {"action": "install_from_repo", "url": "https://example.org/repo.git", **invalid}
    with (
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
        pytest.raises(AgentSetupError, match=r"setup.skills\[0\]") as exc,
    ):
        CodexCliGenerator({"setup": {"skills": [plugin]}})
    assert run.call_count == 0
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("config", [{"plugin_name": ""}, {"plugin": "--help"}, {"plugin": None}, {"plugin": "invalid@name"}])
def test_register_rejects_invalid_explicit_plugin_names(codex_sandbox, config):
    generator = CodexCliGenerator({})
    with patch.object(generator, "_run_setup_command") as run:
        with pytest.raises(AgentSetupError, match="Invalid Codex plugin name"):
            generator._register_codex_plugin(str(codex_sandbox), config)
    run.assert_not_called()
    assert not generator._marketplace_plugins


def test_plugin_name_from_manifest(codex_sandbox):
    manifest = codex_sandbox / "repo" / ".codex-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text('{"name":"declared"}')
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(manifest.parent.parent)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
    ):
        CodexCliGenerator({"setup": {"skills": [{"action": "install_from_repo", "url": "https://example.org/repo"}]}})
    assert run.call_args.args[0][-1] == "declared@evalbench-local-marketplace"


@pytest.mark.parametrize("kind", ["invalid", "symlink", "oversized"])
def test_bad_plugin_manifest_stops_before_install(codex_sandbox, monkeypatch, kind):
    manifest = codex_sandbox / "repo" / ".codex-plugin" / "plugin.json"
    manifest.parent.mkdir(parents=True)
    if kind == "symlink":
        outside = codex_sandbox / "outside.json"
        outside.write_text('{"name":"outside"}')
        manifest.symlink_to(outside)
    elif kind == "oversized":
        monkeypatch.setattr("generators.models.codex_cli.MAX_SETUP_FILE_BYTES", 8)
        manifest.write_text('{"name":"large"}')
    else:
        manifest.write_text("{")
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(manifest.parent.parent)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
        pytest.raises(AgentSetupError, match=r"setup.skills\[0\].*plugin.json") as exc,
    ):
        CodexCliGenerator({"setup": {"skills": [{"action": "install_from_repo", "url": "https://example.org/repo"}]}})
    assert str(codex_sandbox) not in str(exc.value)
    run.assert_not_called()


def test_second_marketplace_stops_before_second_clone(codex_sandbox):
    first = {"action": "install_from_repo", "url": "https://example.org/repo", "marketplace_name": "first"}
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(codex_sandbox)) as clone,
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
        pytest.raises(AgentSetupError, match=r"setup.skills\[0\].*marketplace"),
    ):
        CodexCliGenerator({"setup": {"mcp_servers": [first], "skills": [dict(first, marketplace_name="second")]}})
    clone.assert_called_once()
    run.assert_called_once()


@pytest.mark.parametrize("existing", [False, True])
def test_failed_registration_restores_marketplace(codex_sandbox, existing):
    generator = CodexCliGenerator({})
    manifest = codex_sandbox / ".venv/fake_home_codex/.agents/plugins/marketplace.json"
    repo = str(codex_sandbox)
    with patch.object(generator, "_run_setup_command") as run:
        if existing:
            generator._register_codex_plugin(repo, {"plugin": "first"})
            previous = manifest.read_bytes()
        run.side_effect = AgentSetupError("install failed")
        with pytest.raises(AgentSetupError):
            generator._register_codex_plugin(repo, {"plugin": "failed"})
        if existing:
            assert manifest.read_bytes() == previous
        else:
            assert not manifest.exists()
        run.side_effect = None
        generator._register_codex_plugin(repo, {"plugin": "next"})
    names = [p["name"] for p in json.loads(manifest.read_text())["plugins"]]
    assert names == (["first", "next"] if existing else ["next"])
    assert manifest.stat().st_mode & 0o777 == 0o600


def test_marketplace_only_contains_plugins_from_current_run(codex_sandbox):
    repo = codex_sandbox / "repo"
    repo.mkdir()
    entry = {"action": "install_from_repo", "url": "https://example.org/repo"}
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(repo)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
    ):
        old = dict(entry, marketplace_name="old", plugin="stale")
        CodexCliGenerator({"setup": {"skills": [old]}})
        current = [dict(entry, marketplace_name="new", plugin=name) for name in ("first", "second")]
        first = CodexCliGenerator({"setup": {"skills": current}})
        generator = CodexCliGenerator({"setup": {"skills": current}})

    assert first.fake_home == generator.fake_home
    assert first.enabled_plugins == generator.enabled_plugins
    path = os.path.join(generator.fake_home, ".agents", "plugins", "marketplace.json")
    with open(path, encoding="utf-8") as f:
        manifest = json.load(f)
    assert manifest["name"] == "new"
    assert [p["name"] for p in manifest["plugins"]] == ["first", "second"]
    assert run.call_args.args[0][-1] == "second@new"


@pytest.mark.parametrize("key, failure, call_count", [
    ("skills", "Plugin clone", 1),
    ("mcp_servers", "Plugin installation", 2),
])
def test_repo_failure_stops_setup(codex_sandbox, caplog, key, failure, call_count):
    def fake_run(cmd, operation, env, **kwargs):
        if operation == failure:
            raise AgentSetupError(f"{operation} failed (exit 2)")
        os.makedirs(cmd[-1])

    plugin = {"action": "install_from_repo", "url": "https://example.org/private.git"}
    with (
        patch.object(CodexCliGenerator, "_run_setup_command", side_effect=fake_run) as run,
        pytest.raises(AgentSetupError) as exc,
    ):
        CodexCliGenerator({"setup": {key: [plugin, plugin]}})

    assert f"codex_cli setup.{key}[0]" in str(exc.value)
    assert failure in str(exc.value)
    assert "private" not in str(exc.value) + caplog.text
    assert run.call_count == call_count


@pytest.mark.parametrize("setup, source", [
    ({"skills": ["private"]}, "setup.skills[0]"),
    ({"skills_dir": "private"}, "setup.skills_dir"),
    ({"skills_dir": ""}, "setup.skills_dir"),
    ({"skills": [{"action": "copy", "path": "."}]}, "setup.skills[0]"),
    ({"skills": [{"action": "install_from_repo"}]}, "setup.skills[0]"),
])
def test_missing_skill_source_stops_setup(codex_sandbox, setup, source):
    with pytest.raises(AgentSetupError) as exc:
        CodexCliGenerator({"setup": setup})
    assert source in str(exc.value)
    assert "private" not in str(exc.value)


def test_missing_absolute_skill_path_reports_entry(codex_sandbox):
    with pytest.raises(AgentSetupError, match=r"setup.skills\[0\].*directory not found"):
        CodexCliGenerator({"setup": {"skills": [str(codex_sandbox / "missing")]}})


def test_all_requested_skills_must_exist(codex_sandbox):
    skill = codex_sandbox / "skills" / "first"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("First")
    config = {"action": "copy", "path": ".", "skills": ["first", "private"]}
    with pytest.raises(AgentSetupError) as exc:
        CodexCliGenerator({"setup": {"skills": [config]}})
    assert "setup.skills[0]" in str(exc.value)
    assert "private" not in str(exc.value)


def test_plugin_uses_repository_name_and_copies_selected_skill(codex_sandbox):
    repo = codex_sandbox / "repo"
    for name in ("first", "second"):
        skill = repo / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(name)
    plugin = {"action": "install_from_repo", "url": "https://example.org/repo.git", "skill": "second", "skills": ["second"]}
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(repo)),
        patch.object(CodexCliGenerator, "_run_setup_command"),
    ):
        generator = CodexCliGenerator({"setup": {"skills": [plugin]}})
    assert generator.enabled_plugins == {"repo@evalbench-local-marketplace": {}}
    assert os.listdir(generator.skills_dir) == ["second"]


@pytest.mark.parametrize("stale", [None, "file", "dangling-link", "link-to-source"])
def test_skill_setup_replaces_stale_target_and_preserves_same_source(codex_sandbox, stale):
    skill = codex_sandbox / "first"
    skill.mkdir()
    (skill / "SKILL.md").write_text("First")
    dest = codex_sandbox / ".venv" / "fake_home_codex" / ".codex" / "skills" / "first"
    dest.parent.mkdir(parents=True)
    if stale == "file":
        dest.write_text("stale")
    elif stale:
        dest.symlink_to(skill if stale == "link-to-source" else codex_sandbox / "missing")

    CodexCliGenerator({"setup": {"skills_dir": str(skill)}})
    assert not dest.is_symlink()
    assert (skill / "SKILL.md").read_text() == "First"
    CodexCliGenerator({"setup": {"skills_dir": str(dest)}})
    assert (dest / "SKILL.md").read_text() == "First"


@pytest.mark.parametrize("link", ["skills", "skills/first", "skills/first/SKILL.md"])
def test_plugin_rejects_symlinks_outside_skills_before_copy(codex_sandbox, link):
    outside = codex_sandbox / "outside"
    skill = outside / "skills" / "first"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("First")
    repo = codex_sandbox / "repo"
    (repo / link).parent.mkdir(parents=True)
    (repo / link).symlink_to(outside / link)
    dest = codex_sandbox / ".venv" / "fake_home_codex" / ".codex" / "skills" / "first"
    dest.mkdir(parents=True)
    (dest / "SKILL.md").write_text("Previous")
    plugin = {"action": "install_from_repo", "url": "https://example.org/repo.git"}
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(repo)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
        pytest.raises(SessionPathConfinementError),
    ):
        CodexCliGenerator({"setup": {"skills": [plugin]}})
    assert (dest / "SKILL.md").read_text() == "Previous"
    run.assert_not_called()


def test_validate_all_skills_before_plugin_install_or_copy(codex_sandbox):
    repo = codex_sandbox / "repo"
    for name in ("first", "second"):
        skill = repo / "skills" / name
        skill.mkdir(parents=True)
        (skill / "SKILL.md").write_text(name)
    (skill / "broken").symlink_to("missing")
    entry = {"action": "install_from_repo", "url": "https://example.org/repo"}
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(repo)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
        patch.object(shutil, "copytree") as copy,
        pytest.raises(SessionPathConfinementError),
    ):
        CodexCliGenerator({"setup": {"skills": [entry]}})
    run.assert_not_called()
    copy.assert_not_called()


@pytest.mark.parametrize("directory", [".", ".codex", ".codex/skills"])
def test_rejects_symlinked_sandbox_before_mkdir(codex_sandbox, directory):
    path = codex_sandbox / ".venv/fake_home_codex" / directory
    path.parent.mkdir(parents=True)
    outside = codex_sandbox / "outside"
    outside.mkdir()
    path.symlink_to(outside, target_is_directory=True)
    with pytest.raises(SessionPathConfinementError):
        CodexCliGenerator({})
    assert not list(outside.iterdir())


@pytest.mark.parametrize("target", [".agents", ".agents/plugins/marketplace.json"])
def test_marketplace_write_rejects_symlink(codex_sandbox, target):
    path = codex_sandbox / ".venv/fake_home_codex" / target
    path.parent.mkdir(parents=True)
    outside = codex_sandbox / "outside"
    if target == ".agents":
        outside.mkdir()
    else:
        outside.write_text("keep")
    path.symlink_to(outside)
    with (
        patch.object(CodexCliGenerator, "_clone_plugin_repo", return_value=str(codex_sandbox)),
        patch.object(CodexCliGenerator, "_run_setup_command") as run,
        pytest.raises(AgentSetupError, match=r"setup.skills\[0\]"),
    ):
        CodexCliGenerator({"setup": {"skills": [{"action": "install_from_repo", "url": "https://example.org/repo"}]}})
    run.assert_not_called()
    if outside.is_dir():
        assert not list(outside.iterdir())
    else:
        assert outside.read_text() == "keep"


@pytest.mark.parametrize("section, entry", [
    ("skills", None), ("skills", {}), ("skills", {"action": "install_repo"}),
    ("mcp_servers", "invalid"), ("mcp_servers", {"action": "install_repo"}),
])
def test_unsupported_setup_entry_stops_before_install(codex_sandbox, section, entry):
    valid = {"action": "install_from_repo", "url": "https://example.org/repo.git"}
    with (
        patch.object(CodexCliGenerator, "_install_plugin_from_repo") as install,
        pytest.raises(AgentSetupError, match=rf"setup\.{section}\[0\]"),
    ):
        CodexCliGenerator({"setup": {section: [entry, valid]}})
    install.assert_not_called()


@pytest.mark.parametrize("name", ["alias", "alias/", "group/skill", "group/../skill"])
def test_home_skill_fallback_rejects_links_and_nested_names(codex_sandbox, name):
    root = codex_sandbox / ".codex" / "skills"
    for path in (root / "skill", root / "group" / "skill"):
        path.mkdir(parents=True)
        (path / "SKILL.md").write_text("skill")
    (root / "alias").symlink_to(root / "skill")
    with pytest.raises(SessionPathConfinementError):
        CodexCliGenerator({"setup": {"skills": [name]}})
    assert not (codex_sandbox / ".venv/fake_home_codex/.codex/skills/skill").exists()


def test_home_skill_fallback_copies_named_directory(codex_sandbox):
    skill = codex_sandbox / ".codex" / "skills" / "wanted"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("wanted")
    gen = CodexCliGenerator({"setup": {"skills": ["wanted"]}})
    with open(os.path.join(gen.skills_dir, "wanted", "SKILL.md"), encoding="utf-8") as f:
        assert f.read() == "wanted"


def test_home_skill_fallback_stays_under_skills(codex_sandbox):
    home = codex_sandbox / "home"
    (home / ".codex/skills").mkdir(parents=True)
    (home / ".codex/other").mkdir()
    (home / ".codex/other/SKILL.md").write_text("other")
    with patch.dict(os.environ, {"HOME": str(home)}), pytest.raises(SessionPathConfinementError):
        CodexCliGenerator({"setup": {"skills": ["../other"]}})


def test_server_local_skills_require_current_session(codex_sandbox):
    session = codex_sandbox / "session"
    skill = session / "first"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text("First")
    context.enable_server_session_confinement()
    with pytest.raises(SessionConfinementContextError):
        CodexCliGenerator({"setup": {"skills_dir": str(skill)}})
    context.confined_session_dir_var.set(str(session))
    with pytest.raises(SessionPathConfinementError):
        CodexCliGenerator({"setup": {"skills": [str(codex_sandbox)]}})
    generator = CodexCliGenerator({"setup": {"skills": [{"action": "copy", "path": str(skill)}]}})
    assert os.listdir(generator.skills_dir) == ["first"]


def test_repository_skill_excludes_git_and_bytecode(codex_sandbox):
    skill = codex_sandbox / "first"
    skill.mkdir()
    (skill / "SKILL.md").write_text("First")
    for name in (".git", "__pycache__"):
        (skill / name).mkdir()
        (skill / name / "broken").symlink_to("missing")
    generator = CodexCliGenerator({"setup": {"skills_dir": str(skill)}})
    assert os.listdir(os.path.join(generator.skills_dir, "first")) == ["SKILL.md"]


def test_skill_copy_failure_stops_setup(codex_sandbox):
    skill = codex_sandbox / "first"
    skill.mkdir()
    (skill / "SKILL.md").write_text("First")
    with patch.object(shutil, "copytree", side_effect=OSError("private")), pytest.raises(AgentSetupError) as exc:
        CodexCliGenerator({"setup": {"skills_dir": str(skill)}})
    assert "setup.skills_dir" in str(exc.value)
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("message", [
    "MCP tool call requires approval, but approval policy is never",
    "MCP tool call cancelled: interactive approval is unavailable in exec mode",
], ids=["never", "on-request"])
def test_mcp_approval_failure_omits_raw_error_text(tmp_path, monkeypatch, message):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    generator = CodexCliGenerator({"model": "test-model"})
    event = {
        "type": "item.completed",
        "item": {
            "id": "item_1", "type": "mcp_tool_call", "status": "failed",
            "server": "cloud-sql", "tool": "list_instances",
            "error": {"message": f"{message}. Private detail."},
        },
    }
    parsed = generator._parse_stream_json(json.dumps(event))
    result = json.loads(parsed)
    call, = result["tool_calls"]
    assert call["tool_name"] == "cloud-sql__list_instances"
    assert call["status"] == "error"
    assert call["error_code"] == "approval_required"
    assert result["stats"]["tools"]["totalSuccess"] == 0
    assert result["stats"]["tools"]["totalFail"] == 1
    assert "Private detail" not in parsed


def test_non_executable_codex_is_a_startup_error(tmp_path):
    cli = tmp_path / "codex"
    cli.write_text("not executable")
    cli.chmod(0o600)
    generator = object.__new__(CodexCliGenerator)
    result, _ = generator._execute_cli_command([str(cli)], cwd=str(tmp_path))
    assert result.returncode == 126
    assert generator.model_api_error(result)


def test_streaming_timeout_keeps_stderr_diagnostics():
    """A timeout discarded the drained stderr, losing the CLI's own reason for
    hanging just when it is needed."""
    generator = object.__new__(CodexCliGenerator)
    generator.fake_home = os.getcwd()

    result, _ = CodexCliGenerator._execute_cli_command(
        generator,
        # `exec` so the kill lands on sleep itself; a forked child would hold
        # the stderr pipe open and stall the reader thread's join.
        ["sh", "-c", "echo 'rate limit reached' >&2; exec sleep 30"],
        timeout_seconds=1,
    )

    assert result.returncode == 124
    assert "TimeoutError: Command timed out after 1 seconds" in result.stderr
    assert "rate limit reached" in result.stderr


def test_write_config_toml_escapes_plugin_id(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", "/fake/real_home")

    with (
        patch('generators.models.codex_cli.os.makedirs'),
        patch('generators.models.codex_cli.open', create=True),
    ):
        generator = CodexCliGenerator({"model": "gpt-4"})

    generator.enabled_plugins = {
        "dak@evalbench-local-marketplace": {"opt1": "val1"},
        "clean_plugin": {}
    }

    config_file = tmp_path / "config.toml"
    generator.config_path = str(config_file)

    generator._write_config_toml()

    content = config_file.read_text()
    assert '[plugins."dak@evalbench-local-marketplace"]' in content
    assert '[plugins.clean_plugin]' in content


def test_translate_mcp_config_forwards_oauth_scopes():
    generator = object.__new__(CodexCliGenerator)
    generator.env = {}
    generator._gcloud_mcp_scopes = []

    mcp_config = {
        "httpUrl": "https://test-dfareporting.sandbox.googleapis.com/mcp",
        "authProviderType": "google_credentials",
        "oauth": {
            "scopes": [
                "https://www.googleapis.com/auth/cloud-platform",
                "https://www.googleapis.com/auth/dfareporting",
            ]
        },
        "headers": {
            "X-Goog-User-Project": "my-project"
        }
    }

    with patch.object(generator, '_fetch_gcloud_access_token', return_value="fake_token") as mock_fetch:
        translated = generator._translate_mcp_config("dfareporting", mcp_config)

        assert "oauth" not in translated
        assert "authProviderType" not in translated
        assert translated["url"] == "https://test-dfareporting.sandbox.googleapis.com/mcp"
        assert translated["bearer_token_env_var"] == "EVALBENCH_GCLOUD_MCP_TOKEN"
        assert generator.env["EVALBENCH_GCLOUD_MCP_TOKEN"] == "fake_token"
        assert translated["http_headers"]["X-Goog-User-Project"] == "my-project"
        assert generator._gcloud_mcp_scopes == [
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/dfareporting",
        ]

        mock_fetch.assert_called_once_with(scopes=[
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/dfareporting",
        ])


def test_fetch_gcloud_access_token_passes_scopes():
    generator = object.__new__(CodexCliGenerator)
    generator.env = {}

    scopes = [
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/dfareporting",
    ]

    with patch('generators.models.codex_cli.subprocess.run') as mock_run:
        mock_proc = MagicMock()
        mock_proc.stdout = "scoped_token_xyz\n"
        mock_run.return_value = mock_proc

        token = generator._fetch_gcloud_access_token(scopes=scopes)

        assert token == "scoped_token_xyz"
        first_call_cmd = mock_run.call_args_list[0][0][0]
        assert first_call_cmd == [
            "gcloud", "auth", "application-default", "print-access-token",
            "--scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/dfareporting",
        ]


def test_run_codex_cli_refreshes_token_with_recorded_scopes():
    generator = object.__new__(CodexCliGenerator)
    generator.env = {}
    generator._needs_gcloud_mcp_token = True
    generator._gcloud_mcp_scopes = [
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/dfareporting",
    ]
    generator.json_flag = "--json"
    generator.sandbox_mode = "danger-full-access"
    generator.approval_mode = "never"
    generator.model = None
    generator.profile = None

    cli_cmd = MagicMock()
    cli_cmd.cli = "codex"
    cli_cmd.resume = False
    cli_cmd.session_id = None
    cli_cmd.prompt = "test prompt"
    cli_cmd.env = {}
    cli_cmd.cwd = None

    mock_completed = MagicMock()
    mock_completed.stdout = ""
    mock_completed.stderr = ""

    with (
        patch.object(generator, '_fetch_gcloud_access_token', return_value="refreshed_token") as mock_fetch,
        patch.object(generator, '_execute_cli_command', return_value=(mock_completed, {})),
    ):
        generator._run_codex_cli(cli_cmd)
        mock_fetch.assert_called_once_with(scopes=generator._gcloud_mcp_scopes)


def test_fetch_gcloud_access_token_rejects_unsafe_scopes():
    generator = object.__new__(CodexCliGenerator)
    generator.env = {}
    with pytest.raises(ValueError, match="Invalid or unsafe OAuth scope"):
        generator._fetch_gcloud_access_token(
            scopes=['$(whoami)']
        )


def test_translate_mcp_config_gives_no_google_token_to_other_host():
    generator = object.__new__(CodexCliGenerator)
    generator.env = {}
    generator._gcloud_mcp_scopes = []

    mcp_config = {
        "httpUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
        "oauth": {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
    }

    with patch.object(generator, '_fetch_gcloud_access_token') as mock_fetch:
        with pytest.raises(ValueError, match="cannot use google_credentials auth"):
            generator._translate_mcp_config("other", mcp_config)

    mock_fetch.assert_not_called()
    assert "EVALBENCH_GCLOUD_MCP_TOKEN" not in generator.env


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("prompt", ["test prompt", "--dangerously-bypass-approvals-and-sandbox", "-h"])
def test_prompt_is_the_last_argument_after_the_option_delimiter(resume, prompt):
    generator = object.__new__(CodexCliGenerator)
    generator.env = {}
    generator.json_flag = "--json"
    generator.sandbox_mode = "workspace-write"
    generator.approval_mode = "never"
    generator.model = "gpt-5"
    generator.profile = None

    cli_cmd = MagicMock()
    cli_cmd.cli = "codex"
    cli_cmd.resume = resume
    cli_cmd.session_id = "0197a0a0-0000-7000-8000-000000000000"
    cli_cmd.prompt = prompt
    cli_cmd.env = {}
    cli_cmd.cwd = None

    completed = MagicMock(stdout="", stderr="")
    with patch.object(
        generator, '_execute_cli_command', return_value=(completed, {}),
    ) as mock_exec:
        generator._run_codex_cli(cli_cmd)

    command = mock_exec.call_args.args[0]
    assert command[-2:] == ["--", prompt]
    assert command.count(prompt) == 1
