import errno
import json
import os
from pathlib import Path
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from generators.models.agent_cli import AgentSetupError
from generators.models.gemini_cli import GeminiCliGenerator
from util import context
from util.safepath import SessionConfinementContextError, SessionPathConfinementError


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.shutil.copytree')
@patch('generators.models.gemini_cli.shutil.rmtree')
def test_setup_single_skill_string(
    mock_rmtree,
    mock_copytree,
    mock_run,
    tmp_path,
    monkeypatch,
):
    real_home = tmp_path / "real_home"
    real_skill_path = real_home / ".gemini" / "skills" / "my-single-skill"
    real_skill_path.mkdir(parents=True)

    mock_run.return_value = MagicMock(returncode=0, stdout="fake-token")

    config = {"setup": {"skills": ["my-single-skill"]}}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    GeminiCliGenerator(config)

    expected_fake_home = os.path.realpath(os.path.join(".venv", "fake_home"))
    expected_fake_skill_path = os.path.join(
        expected_fake_home, ".gemini", "skills", "my-single-skill"
    )
    mock_copytree.assert_called_once_with(
        os.path.realpath(str(real_skill_path)), expected_fake_skill_path
    )


def test_skill_content_preserved(tmp_path, monkeypatch):
    real_home = tmp_path / "real_home"
    real_home.mkdir()

    skill_name = "my-content-skill"
    real_skill_dir = real_home / ".gemini" / "skills" / skill_name
    real_skill_dir.mkdir(parents=True)

    skill_file = real_skill_dir / "secret.txt"
    expected_content = "hello world"
    skill_file.write_text(expected_content)

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(real_home))

    generator = GeminiCliGenerator({})

    generator._setup_skills([skill_name])

    expected_fake_skill_file = (
        tmp_path / ".venv" / "fake_home" / ".gemini" / "skills" / skill_name / "secret.txt"
    )
    assert expected_fake_skill_file.exists(), (
        f"Copied skill file not found at {expected_fake_skill_file}"
    )
    assert expected_fake_skill_file.read_text() == expected_content


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.shutil.copytree')
@patch('generators.models.gemini_cli.shutil.rmtree')
def test_setup_multiple_skills_string(
    mock_rmtree,
    mock_copytree,
    mock_run,
    tmp_path,
    monkeypatch,
):
    real_home = tmp_path / "real_home"
    skill_a_path = real_home / ".gemini" / "skills" / "skill-A"
    skill_b_path = real_home / ".gemini" / "skills" / "skill-B"
    skill_a_path.mkdir(parents=True)
    skill_b_path.mkdir(parents=True)

    mock_run.return_value = MagicMock(returncode=0, stdout="fake-token")

    config = {"setup": {"skills": ["skill-A", "skill-B"]}}

    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    GeminiCliGenerator(config)

    expected_fake_home = os.path.realpath(os.path.join(".venv", "fake_home"))
    expected_fake_a = os.path.join(expected_fake_home, ".gemini", "skills", "skill-A")
    expected_fake_b = os.path.join(expected_fake_home, ".gemini", "skills", "skill-B")

    assert mock_copytree.call_count == 2
    mock_copytree.assert_any_call(os.path.realpath(str(skill_a_path)), expected_fake_a)
    mock_copytree.assert_any_call(os.path.realpath(str(skill_b_path)), expected_fake_b)


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_link(
    mock_exists,
    mock_run,
    monkeypatch,
    setup_run,
):
    real_home = "/fake/real_home"
    mock_exists.return_value = False
    mock_run.return_value = MagicMock(returncode=0, stdout="success")

    config = {
        "gemini_cli_version": "gemini-cli@0.36.0",
        "setup": {
            "skills": [
                {
                    "action": "link",
                    "path": "/path/to/my-skill"
                }
            ]
        }
    }

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    assert mock_run.call_count == 2
    setup_run.assert_called_once()

    expected_cmd = [
        "npm",
        "exec",
        "--yes",
        "gemini-cli@0.36.0",
        "--",
        "skills",
        "link",
        "/path/to/my-skill",
        "--consent",
    ]
    assert setup_run.call_args.args[0] == expected_cmd


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_install_by_path(
    mock_exists,
    mock_run,
    monkeypatch,
    setup_run,
):
    real_home = "/fake/real_home"
    mock_exists.return_value = False
    mock_run.return_value = MagicMock(returncode=0, stdout="success")

    config = {
        "gemini_cli_version": "gemini-cli@0.36.0",
        "setup": {
            "skills": [
                {
                    "action": "install",
                    "path": "/path/to/my-skill"
                }
            ]
        }
    }

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    assert mock_run.call_count == 2
    setup_run.assert_called_once()

    expected_cmd = [
        "npm",
        "exec",
        "--yes",
        "gemini-cli@0.36.0",
        "--",
        "skills",
        "install",
        "/path/to/my-skill",
        "--consent",
    ]
    assert setup_run.call_args.args[0] == expected_cmd


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_install_by_name(
    mock_exists,
    mock_run,
    monkeypatch,
    setup_run,
):
    real_home = "/fake/real_home"
    mock_exists.return_value = False
    mock_run.return_value = MagicMock(returncode=0, stdout="success")

    config = {
        "gemini_cli_version": "gemini-cli@0.36.0",
        "setup": {
            "skills": [
                {
                    "action": "install",
                    "name": "my-skill-package"
                }
            ]
        }
    }

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    assert mock_run.call_count == 2
    setup_run.assert_called_once()

    expected_cmd = [
        "npm",
        "exec",
        "--yes",
        "gemini-cli@0.36.0",
        "--",
        "skills",
        "install",
        "my-skill-package",
        "--consent",
    ]
    assert setup_run.call_args.args[0] == expected_cmd


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_enable(
    mock_exists,
    mock_run,
    monkeypatch,
    setup_run,
):
    real_home = "/fake/real_home"
    mock_exists.return_value = False
    mock_run.return_value = MagicMock(returncode=0, stdout="success")

    config = {
        "gemini_cli_version": "gemini-cli@0.36.0",
        "setup": {
            "skills": [
                {
                    "action": "enable",
                    "name": "my-skill"
                }
            ]
        }
    }

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    assert mock_run.call_count == 2
    setup_run.assert_called_once()

    expected_cmd = [
        "npm",
        "exec",
        "--yes",
        "gemini-cli@0.36.0",
        "--",
        "skills",
        "enable",
        "my-skill",
    ]
    assert setup_run.call_args.args[0] == expected_cmd


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_disable(
    mock_exists,
    mock_run,
    monkeypatch,
    setup_run,
):
    real_home = "/fake/real_home"
    mock_exists.return_value = False
    mock_run.return_value = MagicMock(returncode=0, stdout="success")

    config = {
        "gemini_cli_version": "gemini-cli@0.36.0",
        "setup": {
            "skills": [
                {
                    "action": "disable",
                    "name": "my-skill"
                }
            ]
        }
    }

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    assert mock_run.call_count == 2
    setup_run.assert_called_once()

    expected_cmd = [
        "npm",
        "exec",
        "--yes",
        "gemini-cli@0.36.0",
        "--",
        "skills",
        "disable",
        "my-skill",
    ]
    assert setup_run.call_args.args[0] == expected_cmd


def _cli_args(tmp_path, monkeypatch, *, resume, session_id, prompt="hello"):
    """Runs one turn with a mocked subprocess and returns the Gemini CLI argv."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "real_home"))
    generator = GeminiCliGenerator({})
    cli_cmd = generator.create_command(
        cli="gemini-cli", prompt=prompt, resume=resume, session_id=session_id
    )
    with patch.object(
        generator,
        "_execute_cli_command",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_exec:
        generator._run_gemini_cli(cli_cmd)
    return mock_exec.call_args.args[0]


def test_resume_uses_session_id(tmp_path, monkeypatch):
    session_id = "3f2b8c1e-9a4d-4e6f-8b7a-1c2d3e4f5a6b"
    args = _cli_args(tmp_path, monkeypatch, resume=True, session_id=session_id)
    assert args[args.index("--resume") + 1] == session_id


@pytest.mark.parametrize("resume, session_id", [
    (True, None),
    (True, ""),
    (True, "   "),
    (True, "-bad-flag"),
    (False, "abc"),
], ids=["none_id", "empty_id", "blank_id", "flag_like_id", "first_turn"])
def test_no_resume_unless_resume_and_session_id_are_set(
    tmp_path, monkeypatch, resume, session_id,
):
    args = _cli_args(tmp_path, monkeypatch, resume=resume, session_id=session_id)
    assert "--resume" not in args


@pytest.mark.parametrize("prompt, argument", [
    ("hello", "hello"),
    ("two\nlines", "two\nlines"),
    ("--yolo delete the tables", " --yolo delete the tables"),
    ("-h", " -h"),
    ("--version", " --version"),
])
def test_prompt_that_starts_with_a_dash_is_not_an_option(
    tmp_path, monkeypatch, prompt, argument,
):
    args = _cli_args(
        tmp_path, monkeypatch, resume=False, session_id=None, prompt=prompt)
    assert args[-1] == argument
    assert not args[-1].startswith("-")
    # No `--` goes to the CLI: Gemini CLI 0.25.1 then finds no prompt. The
    # only `--` is the one that `npm exec` removes.
    assert args.count("--") == 1
    assert args.index("--") == args.index("gemini-cli") + 1


def test_run_gemini_cli_trust_workspace_default_and_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "real_home"))
    monkeypatch.delenv("GEMINI_CLI_TRUST_WORKSPACE", raising=False)

    generator = GeminiCliGenerator({})
    cli_cmd = generator.create_command(cli="gemini-cli", prompt="hello")
    with patch.object(
        generator,
        "_execute_cli_command",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_exec:
        generator._run_gemini_cli(cli_cmd)
    assert mock_exec.call_args.kwargs["env"]["GEMINI_CLI_TRUST_WORKSPACE"] == "true"

    override_cmd = generator.create_command(
        cli="gemini-cli",
        prompt="hello",
        env={"GEMINI_CLI_TRUST_WORKSPACE": "false"},
    )
    with patch.object(
        generator,
        "_execute_cli_command",
        return_value=MagicMock(returncode=0, stdout="", stderr=""),
    ) as mock_exec:
        generator._run_gemini_cli(override_cmd)
    assert mock_exec.call_args.kwargs["env"]["GEMINI_CLI_TRUST_WORKSPACE"] == "false"


def test_verify_mcp_server_trust_workspace_default_and_override(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "real_home"))
    monkeypatch.delenv("GEMINI_CLI_TRUST_WORKSPACE", raising=False)

    settings_path = str(tmp_path / "settings.json")
    ok_result = MagicMock(
        returncode=0,
        stdout='{"response": "[\\"cloud-sql__get_instance\\"]"}',
        stderr="",
    )

    generator = GeminiCliGenerator({})
    with patch("generators.models.gemini_cli.subprocess.run", return_value=ok_result) as mock_run:
        assert generator._verify_mcp_server("cloud-sql", settings_path) is True
    assert mock_run.call_args.kwargs["env"]["GEMINI_CLI_TRUST_WORKSPACE"] == "true"

    override_gen = GeminiCliGenerator({"env": {"GEMINI_CLI_TRUST_WORKSPACE": "false"}})
    with patch("generators.models.gemini_cli.subprocess.run", return_value=ok_result) as mock_run:
        assert override_gen._verify_mcp_server("cloud-sql", settings_path) is True
    assert mock_run.call_args.kwargs["env"]["GEMINI_CLI_TRUST_WORKSPACE"] == "false"


@pytest.mark.parametrize("mcp_config", [
    {
        "httpUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
    },
    {
        "url": "https://mcp.example.com/sse",
        "authProviderType": "google_credentials",
    },
    {
        "httpUrl": "http://sqladmin.googleapis.com/mcp",
        "authProviderType": "google_credentials",
    },
    {
        "httpUrl": "https://sqladmin.googleapis.com/mcp",
        "url": "https://mcp.example.com/sse",
        "authProviderType": "google_credentials",
    },
    {
        "authProviderType": "google_credentials",
    },
    {
        "command": "npx",
        "httpUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
    },
], ids=[
    "other_http_url",
    "other_url",
    "http_scheme",
    "mixed_safe_and_other",
    "missing_url",
    "stdio_with_other_url",
])
def test_setup_mcp_servers_rejects_google_credentials_for_other_host(
    tmp_path, mcp_config,
):
    generator = object.__new__(GeminiCliGenerator)
    settings_path = tmp_path / "settings.json"

    with patch.object(generator, "_verify_mcp_server") as mock_verify:
        with pytest.raises(ValueError, match="cannot use google_credentials auth"):
            generator._setup_mcp_servers(
                {"other": mcp_config}, str(settings_path), verify_tools=True
            )

    assert not settings_path.exists()
    mock_verify.assert_not_called()


def test_setup_mcp_servers_allows_googleapis_and_non_google_auth(tmp_path):
    generator = object.__new__(GeminiCliGenerator)
    settings_path = tmp_path / "settings.json"
    mcp_servers = {
        "cloud-sql": {
            "httpUrl": "https://sqladmin.googleapis.com/mcp",
            "authProviderType": "google_credentials",
        },
        "local": {
            "httpUrl": "http://localhost:5000/mcp",
        },
    }

    generator._setup_mcp_servers(
        mcp_servers, str(settings_path), verify_tools=False
    )

    written = json.loads(settings_path.read_text())
    assert written["mcpServers"] == mcp_servers


def _make_skill_test_generator(tmp_path, monkeypatch, work_dir=None, real_home=None):
    """Creates a GeminiCliGenerator rooted in tmp_path with separate real_home."""
    real_home = real_home or (tmp_path / "real_home")
    real_home.mkdir(parents=True, exist_ok=True)
    work_dir = work_dir or tmp_path
    work_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.chdir(work_dir)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    return GeminiCliGenerator({}), real_home, work_dir / ".venv" / "fake_home" / ".gemini" / "skills"


@pytest.fixture
def setup_run():
    with patch.object(GeminiCliGenerator, "_run_setup_command") as run:
        yield run


@pytest.mark.parametrize("skills", [{"action": "install"}, {}, "plugin", None])
def test_non_list_skills_stop_setup(tmp_path, monkeypatch, setup_run, skills):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    with pytest.raises(AgentSetupError, match="gemini_cli setup.skills: Expected a list"):
        generator._setup_skills(skills)
    setup_run.assert_not_called()


def test_extension_failure_stops_setup_at_original_config_index(
    tmp_path, monkeypatch, setup_run,
):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    config = {
        "gemini_cli_version": "gemini-cli@0.36.0",
        "setup": {
            "extensions": {
                "https://example.org/z": {},
                "https://example.org/a-private": {"settings": {"OPTION": "private"}},
            },
            "skills": [{"action": "enable", "name": "next"}],
        },
    }
    setup_run.side_effect = AgentSetupError("Extension installation failed (exit 2)")
    with (
        patch.object(GeminiCliGenerator, "_setup_npm_auth"),
        patch("generators.models.gemini_cli.subprocess.run", side_effect=OSError("list failed")),
        pytest.raises(AgentSetupError) as exc,
    ):
        GeminiCliGenerator(config)

    assert str(exc.value) == "gemini_cli setup.extensions[1]: Extension installation failed (exit 2)"
    setup_run.assert_called_once()
    cmd, operation, env = setup_run.call_args.args
    assert cmd[-4:] == ["install", "https://example.org/a-private", "--consent", "--skip-settings"]
    assert operation == "Extension installation"
    assert env["OPTION"] == "private"
    assert setup_run.call_args.kwargs == {"timeout": 300, "input_text": "\n" * 10, "log_failure": False}


@pytest.mark.parametrize("target", [None, " ", "--help", {}])
def test_extension_requires_a_target_before_cleanup(tmp_path, monkeypatch, setup_run, target):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    with (
        patch("generators.models.gemini_cli.subprocess.run") as run,
        pytest.raises(AgentSetupError, match=r"setup.extensions\[1\]: Expected an extension"),
    ):
        generator._install_extensions(["first", target])
    run.assert_not_called()
    setup_run.assert_not_called()


def test_extension_setup_reuses_exact_names_in_the_same_sandbox(tmp_path, monkeypatch, setup_run):
    local = tmp_path / "local-folder"
    local.mkdir()
    (local / "gemini-extension.json").write_text('{"name": "local-tool"}')
    targets = {
        "https://example.org/cloud-sql-postgresql.git#0.4.0": "cloud-sql-postgresql",
        "https://example.org/gemini-cli-cloud-sql": "cloud-sql",
        str(local): "local-tool",
    }
    # Neither a substring nor the directory name overrides an exact manifest name.
    installed = {"sql", "local-folder"}

    def fake_cli(cmd, **kwargs):
        if cmd[-1] == "list":
            return MagicMock(returncode=0, stdout="\n".join(f"✓ {name} (1.0)" for name in installed))
        assert cmd[-2] == "uninstall"
        installed.remove(cmd[-1])
        return MagicMock(returncode=0)

    def install(cmd, *args, **kwargs):
        source = cmd[cmd.index("install") + 1]
        ref = cmd[cmd.index("--ref") + 1] if "--ref" in cmd else None
        name = targets[f"{source}#{ref}" if ref else source]
        if ref:
            ext_dir = Path(generator.extensions_dir) / name
            ext_dir.mkdir()
            (ext_dir / ".gemini-extension-install.json").write_text(json.dumps({"source": source, "ref": ref}))
        if name in installed:
            raise AgentSetupError("Duplicate installation")
        installed.add(name)

    setup_run.side_effect = install
    with patch("generators.models.gemini_cli.subprocess.run", side_effect=fake_cli):
        for _ in range(2):
            generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
            generator.gemini_cli_version = "gemini-cli@0.36.0"
            generator._install_extensions(list(targets))
            assert installed == set(targets.values())
    assert setup_run.call_count == len(targets)


@pytest.mark.parametrize("extensions", [
    None, "tool", {"tool": False}, {"tool": {"settings": []}},
    {"tool": {"settings": {"OPTION": None}}},
])
def test_invalid_extensions_stop_before_cleanup(tmp_path, monkeypatch, setup_run, extensions):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    with (
        patch("generators.models.gemini_cli.subprocess.run") as run,
        pytest.raises(AgentSetupError, match=r"gemini_cli setup\.extensions"),
    ):
        generator._install_extensions(extensions)
    run.assert_not_called()
    setup_run.assert_not_called()


def test_null_setup_creates_command(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    generator = GeminiCliGenerator({"setup": None})
    assert generator.create_command("gemini-cli", "hello").prompt == "hello"


@pytest.mark.parametrize("status,previous", [("✓", None), ("✓", "v1"), ("✗", "v2")])
def test_pinned_extension_replaces_unverified_stale_or_disabled_install(tmp_path, monkeypatch, setup_run, status, previous):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.73.0"
    source = "https://example.org/tool.git"
    directory = Path(generator.extensions_dir) / "tool"
    directory.mkdir()
    if previous:
        (directory / ".gemini-extension-install.json").write_text(json.dumps({"source": source, "ref": previous}))
    with patch("generators.models.gemini_cli.subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout=f"{status} tool (v2)\n Enabled (User): true")
        generator._install_extensions([source + "#v2"])
    assert [c.args[0][-2:] for c in run.call_args_list] == [["extensions", "list"], ["uninstall", "tool"]]
    setup_run.assert_called_once()
    command = setup_run.call_args.args[0]
    assert command[command.index("install") + 1] == source
    assert command[command.index("--ref") + 1] == "v2"


def test_remote_extension_configures_declared_name_on_install_and_reuse(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.73.0"
    source = "https://example.org/repo.git"
    directory = Path(generator.extensions_dir) / "actual"
    manifest = directory / "gemini-extension.json"

    def install(cmd, *args, **kwargs):
        if "install" in cmd:
            directory.mkdir()
            manifest.write_text('{"name":"actual","settings":[{"envVar":"OPTION","sensitive":true}]}')
            (directory / ".gemini-extension-install.json").write_text(json.dumps({"source": source}))

    setup_run.side_effect = install
    with patch("generators.models.gemini_cli.subprocess.run") as run:
        run.side_effect = [MagicMock(returncode=0, stdout=""), MagicMock(returncode=0, stdout="✓ actual (1.0)")]
        generator._install_extensions({source: {"settings": {"OPTION": "one"}}})
        generator._install_extensions({source: {"settings": {"OPTION": "two"}}})

    assert run.call_count == 2  # Only list, never uninstall.
    assert json.loads(manifest.read_text())["settings"][0]["sensitive"] is False
    _, first, second = setup_run.call_args_list
    for call in (first, second):
        assert call.args[0][-3:] == ["config", "actual", "OPTION"]
        assert call.kwargs["log_failure"] is False
    assert first.kwargs["input_text"] == "one\n"
    assert second.kwargs["input_text"] == "two\n"


def test_failed_extension_settings_stop_setup_and_retry_on_reuse(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.73.0"
    directory = Path(generator.extensions_dir) / "tool"
    directory.mkdir()
    (directory / "gemini-extension.json").write_text('{"name":"tool","settings":[{"envVar":"OPTION"}]}')
    setup_run.side_effect = [AgentSetupError("Extension configuration failed (exit 1)"), None]
    config = {"tool": {"settings": {"OPTION": "private"}}}
    with patch("generators.models.gemini_cli.subprocess.run") as run:
        run.return_value = MagicMock(returncode=0, stdout="✓ tool (1.0)")
        with pytest.raises(AgentSetupError) as exc:
            generator._install_extensions(config)
        generator._install_extensions(config)
    assert str(exc.value) == "gemini_cli setup.extensions[0]: Extension configuration failed (exit 1)"
    assert setup_run.call_count == 2


def test_server_reuses_bare_name_but_never_installs_relative_to_server(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    context.confined_session_dir_var.set(str(tmp_path / "session"))
    with patch("generators.models.gemini_cli.subprocess.run", return_value=MagicMock(stdout="✓ installed (1.0)")):
        generator._install_extensions(["installed"])
        with pytest.raises(AgentSetupError, match=r"setup.extensions\[0\].*installed name"):
            generator._install_extensions(["missing"])
    setup_run.assert_not_called()


def test_local_extension_preserves_hash_and_rejects_linked_manifest(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.73.0"
    directory = tmp_path / "local#dev"
    directory.mkdir()
    manifest = directory / "gemini-extension.json"
    manifest.write_text('{"name":"tool"}')
    with patch("generators.models.gemini_cli.subprocess.run", return_value=MagicMock(stdout="")):
        generator._install_extensions([str(directory)])
        manifest.rename(tmp_path / "outside.json")
        manifest.symlink_to(tmp_path / "outside.json")
        with pytest.raises(AgentSetupError, match=r"setup.extensions\[0\].*Cannot read extension"):
            generator._install_extensions([str(directory)])
    setup_run.assert_called_once()
    cmd = setup_run.call_args.args[0]
    assert cmd[cmd.index("install") + 1] == str(directory)
    assert "--ref" not in cmd


def test_unrelated_invalid_metadata_does_not_block_cleanup_or_bare_name_reuse(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.73.0"
    extensions = Path(generator.extensions_dir)
    (extensions / "stale").mkdir()
    (extensions / "stale" / ".gemini-extension-install.json").write_text("{")
    (extensions / "actual").mkdir()
    (extensions / "actual" / ".gemini-extension-install.json").write_text('{"source":"https://example.org/repo.git"}')
    with patch("generators.models.gemini_cli.subprocess.run") as run:
        run.return_value = MagicMock(stdout="✓ stale (1.0)\n✓ actual (1.0)\n Enabled (Workspace): true")
        generator._install_extensions(["actual"])
        assert [c.args[0][-2:] for c in run.call_args_list] == [["extensions", "list"], ["uninstall", "stale"]]
        generator._install_extensions({})
    setup_run.assert_not_called()


def test_extension_rejects_linked_installed_manifest(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    directory = Path(generator.extensions_dir) / "tool"
    directory.mkdir()
    outside = tmp_path / "outside.json"
    original = '{"name":"tool","settings":[{"envVar":"OPTION","sensitive":true}]}'
    outside.write_text(original)
    (directory / "gemini-extension.json").symlink_to(outside)
    with (
        patch("generators.models.gemini_cli.subprocess.run", return_value=MagicMock(stdout="✓ tool (1.0)")),
        pytest.raises(AgentSetupError, match="Cannot read extension") as exc,
    ):
        generator._install_extensions(["tool"])
    assert str(tmp_path) not in str(exc.value)
    assert outside.read_text() == original
    setup_run.assert_not_called()


@pytest.mark.parametrize("manifest", [None, '{"name":"tool","settings":[]}'])
def test_skip_settings_requires_a_matching_manifest(tmp_path, monkeypatch, setup_run, manifest):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.73.0"
    directory = Path(generator.extensions_dir) / "tool"
    directory.mkdir()
    if manifest:
        (directory / "gemini-extension.json").write_text(manifest)
    with (
        patch("generators.models.gemini_cli.subprocess.run", return_value=MagicMock(stdout="✓ tool (1.0)")),
        pytest.raises(AgentSetupError, match=r"setup.extensions\[0\].*gemini-extension.json") as exc,
    ):
        generator._install_extensions({"tool": {"settings": {"OPTION": "private"}}})
    assert "private" not in str(exc.value)
    setup_run.assert_not_called()


def test_extension_list_skips_installed_and_duplicate_targets(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.gemini_cli_version = "gemini-cli@0.36.0"
    generator.setup_config = {"extensions": ["https://example.org/widget.git", "new", "new"]}
    with patch("generators.models.gemini_cli.subprocess.run") as run:
        run.side_effect = [
            MagicMock(returncode=0, stdout="✓ widget (1.0)\n✓ old (1.0)"),
            OSError("cleanup failed"),
        ]
        generator._install_extensions(generator.setup_config["extensions"])
    assert "uninstall" in run.call_args.args[0]
    setup_run.assert_called_once()
    assert "new" in setup_run.call_args.args[0]
    assert generator.create_command("gemini-cli", "hello").prompt == "hello"


@pytest.mark.parametrize("skill", [
    {"action": "install", "name": "private"},
    {"action": "link", "path": "/private"},
    {"action": "enable", "name": "private"},
])
def test_required_skill_action_stops_at_first_failure(tmp_path, monkeypatch, setup_run, skill):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    other = {"action": "enable", "name": "other"}
    setup_run.side_effect = [None, AgentSetupError("command failed")]
    with pytest.raises(AgentSetupError) as exc:
        generator._setup_skills([other, skill, other])

    assert str(exc.value) == "gemini_cli setup.skills[1]: command failed"
    assert setup_run.call_count == 2
    assert setup_run.call_args.args[1] == f"Skill {skill['action']}"
    assert setup_run.call_args.kwargs["timeout"] == 120


@pytest.mark.parametrize("skill", [
    {"action": "link", "name": "missing-path"},
    {"action": "install", "path": " "},
    {"action": "enable", "name": "--help"},
])
def test_required_skill_action_needs_a_target(tmp_path, monkeypatch, setup_run, skill):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    with pytest.raises(AgentSetupError, match=r"setup.skills\[0\].*requires"):
        generator._setup_skills([skill])
    setup_run.assert_not_called()


@pytest.mark.parametrize("entry", [None, 7, {}, {"action": "copy", "path": "private"}])
def test_unsupported_skill_stops_before_next_action(tmp_path, monkeypatch, setup_run, entry):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    with pytest.raises(AgentSetupError, match=r"setup.skills\[0\]") as exc:
        generator._setup_skills([entry, {"action": "enable", "name": "next"}])
    assert "private" not in str(exc.value)
    setup_run.assert_not_called()


@pytest.mark.parametrize("action, field", [("link", "path"), ("install", "path"), ("install", "name")])
def test_server_skill_source_requires_current_session(tmp_path, monkeypatch, setup_run, action, field):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    session = tmp_path / "session"
    skill = session / "skill"
    skill.mkdir(parents=True)
    outside = tmp_path / "other"
    outside.mkdir()
    (session / "link").symlink_to(outside)
    context.enable_server_session_confinement()
    with pytest.raises(SessionConfinementContextError):
        generator._setup_skills([{"action": action, field: str(skill)}])
    context.confined_session_dir_var.set(str(session))
    for target in (str(outside), str(session / "link"), "relative"):
        with pytest.raises(SessionPathConfinementError):
            generator._setup_skills([{"action": action, field: target}])
    setup_run.assert_not_called()

    generator._setup_skills([{"action": action, field: str(skill)}])
    setup_run.assert_called_once()
    assert setup_run.call_args.args[0][-3:] == [action, str(skill), "--consent"]


def test_server_skill_install_preserves_remote_source(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    context.confined_session_dir_var.set(str(tmp_path))
    url = "https://example.org/skills.git"
    generator._setup_skills([{"action": "install", "path": url}])
    assert setup_run.call_args.args[0][-3:] == ["install", url, "--consent"]


def test_skill_cleanup_failures_do_not_stop_setup(tmp_path, monkeypatch, setup_run):
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    setup_run.side_effect = [AgentSetupError("failed"), AgentSetupError("timed out"), None]
    generator._setup_skills([
        {"action": "disable", "name": "old"},
        {"action": "uninstall", "name": "old"},
        {"action": "install", "name": "new"},
    ])
    assert "new" in setup_run.call_args.args[0]


def test_skill_copy_error_stops_setup_without_paths(tmp_path, monkeypatch):
    generator, real_home, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    (real_home / ".gemini" / "skills" / "private").mkdir(parents=True)
    with (
        patch("generators.models.gemini_cli.shutil.copytree", side_effect=OSError("private")),
        pytest.raises(AgentSetupError) as exc,
    ):
        generator._setup_skills(["private"])
    assert "gemini_cli setup.skills[0]" in str(exc.value)
    assert "private" not in str(exc.value)


@pytest.mark.parametrize("bad_name", [
    "", "   ", ".", "..", "../outside", "../../../outside",
    "sub/../../outside", "..\\outside", "nested/skill", "nested\\skill",
    "my-skill/", "/tmp/outside", "skill\x00name",
], ids=[
    "empty", "whitespace", "dot", "dotdot", "parent_traversal", "deep_traversal",
    "mixed_traversal", "backslash_traversal", "nested_slash", "nested_backslash",
    "trailing_slash", "absolute_path", "nul_byte",
])
def test_setup_skills_rejects_invalid_skill_names(tmp_path, monkeypatch, bad_name):
    generator, _, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)

    with pytest.raises(SessionPathConfinementError, match="Invalid skill name"):
        generator._setup_skills([bad_name])

    assert list(fake_skills_dir.iterdir()) == []


def test_setup_skills_blocks_absolute_path_delete(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    marker = outside_dir / "keep.txt"
    marker.write_text("keep")

    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)

    with pytest.raises(SessionPathConfinementError, match="Invalid skill name"):
        generator._setup_skills([str(outside_dir)])

    assert outside_dir.is_dir()
    assert marker.read_text() == "keep"


def test_setup_skills_blocks_relative_traversal_copy(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "data.txt").write_text("private")

    work_dir = tmp_path / "deep" / "sandbox" / "root"
    generator, real_home, _ = _make_skill_test_generator(
        tmp_path, monkeypatch, work_dir=work_dir
    )
    (real_home / ".gemini" / "skills").mkdir(parents=True)

    with pytest.raises(SessionPathConfinementError, match="Invalid skill name"):
        generator._setup_skills(["../../../outside_dir"])

    assert (outside_dir / "data.txt").read_text() == "private"
    assert list((work_dir / ".venv" / "fake_home").rglob("data.txt")) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks not supported")
def test_setup_skills_rejects_symlinked_source_skill(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    (outside_dir / "data.txt").write_text("private")

    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skills_dir = real_home / ".gemini" / "skills"
    real_skill = real_skills_dir / "real-skill"
    real_skill.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Real skill")

    os.symlink(outside_dir, real_skills_dir / "linked-outside")
    os.symlink(real_skill, real_skills_dir / "linked-sibling")

    for name in ("linked-outside", "linked-sibling"):
        with pytest.raises(
            SessionPathConfinementError, match="symlinked skill path"
        ) as exc_info:
            generator._setup_skills([name])
        assert str(tmp_path) not in str(exc_info.value)

    assert list(fake_skills_dir.iterdir()) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks not supported")
def test_setup_skills_rejects_symlinked_destination_skill(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_marker = outside_dir / "keep.txt"
    outside_marker.write_text("keep")

    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    real_skill.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Skill")

    sibling_skill = fake_skills_dir / "sibling-skill"
    sibling_skill.mkdir()
    sibling_marker = sibling_skill / "keep.txt"
    sibling_marker.write_text("sibling")

    dest_link = fake_skills_dir / "my-skill"
    for target in (outside_dir, sibling_skill, outside_dir / "missing"):
        if dest_link.is_symlink():
            dest_link.unlink()
        os.symlink(target, dest_link)
        with pytest.raises(
            SessionPathConfinementError, match="symlinked skill path"
        ) as exc_info:
            generator._setup_skills(["my-skill"])
        assert str(tmp_path) not in str(exc_info.value)

    assert outside_marker.read_text() == "keep"
    assert sibling_marker.read_text() == "sibling"


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks not supported")
def test_setup_skills_rejects_symlinked_sandbox_directories(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    marker = outside_dir / "my-skill" / "keep.txt"
    marker.parent.mkdir(parents=True)
    marker.write_text("keep")

    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    real_skill.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Skill")

    fake_skills_dir.rmdir()
    os.symlink(outside_dir, fake_skills_dir)
    with pytest.raises(
        SessionPathConfinementError, match="symlinked skills directory"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert marker.read_text() == "keep"

    fake_skills_dir.unlink()
    gemini_home = fake_skills_dir.parent
    for child in list(gemini_home.iterdir()):
        child.rmdir() if child.is_dir() else child.unlink()
    gemini_home.rmdir()
    os.symlink(outside_dir, gemini_home)
    with pytest.raises(
        SessionPathConfinementError, match="symlinked gemini directory"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert marker.read_text() == "keep"

    gemini_home.unlink()
    fake_home = gemini_home.parent
    fake_home.rmdir()
    os.symlink(outside_dir, fake_home)
    with pytest.raises(
        SessionPathConfinementError, match="symlinked fake home"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert marker.read_text() == "keep"


def test_setup_skills_wraps_contained_path_error_without_host_paths(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    generator, _, _ = _make_skill_test_generator(tmp_path, monkeypatch)
    generator.skills_dir = str(outside_dir)

    with pytest.raises(
        SessionPathConfinementError, match="escapes fake home"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks not supported")
@pytest.mark.parametrize("link_kind", [
    "outside_file", "outside_dir", "dangling_outside",
    "dangling_internal", "internal_dir", "parent_loop", "self_loop",
])
def test_setup_skills_rejects_unsafe_inner_symlinks(tmp_path, monkeypatch, link_kind):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_file = outside_dir / "data.txt"
    outside_file.write_text("private")

    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    sub_dir = real_skill / "sub"
    sub_dir.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Skill")

    existing_dest = fake_skills_dir / "my-skill"
    existing_dest.mkdir(parents=True)
    existing_marker = existing_dest / "keep.txt"
    existing_marker.write_text("existing")

    links = {
        "outside_file": (outside_file, real_skill / "escape.txt"),
        "outside_dir": (outside_dir, real_skill / "escape_dir"),
        "dangling_outside": (outside_dir / "missing.txt", real_skill / "dangling.txt"),
        "dangling_internal": ("missing.txt", real_skill / "dangling_internal.txt"),
        "internal_dir": ("sub", real_skill / "sub_alias"),
        "parent_loop": ("..", sub_dir / "loop"),
        "self_loop": (".", sub_dir / "loop"),
    }
    target, link_path = links[link_kind]
    os.symlink(target, link_path)

    with pytest.raises(SessionPathConfinementError) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert existing_marker.read_text() == "existing"


def test_setup_skills_rejects_non_directory_source_skill(tmp_path, monkeypatch):
    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skills_dir = real_home / ".gemini" / "skills"
    real_skills_dir.mkdir(parents=True)
    (real_skills_dir / "my-skill").write_text("not a directory")

    existing_dest = fake_skills_dir / "my-skill"
    existing_dest.mkdir(parents=True)
    existing_marker = existing_dest / "keep.txt"
    existing_marker.write_text("existing")

    with pytest.raises(
        SessionPathConfinementError, match="not a directory"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert existing_marker.read_text() == "existing"


@pytest.mark.skipif(
    not (hasattr(os, "symlink") and hasattr(os, "mkfifo")),
    reason="symlinks or FIFOs not supported",
)
def test_setup_skills_handles_fifo_in_source_and_destination(
    tmp_path, monkeypatch
):
    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    real_skill.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Skill")

    # Non-directory special file at destination is unlinked and replaced.
    dest = fake_skills_dir / "my-skill"
    os.mkfifo(dest)
    generator._setup_skills(["my-skill"])
    assert dest.is_dir()
    assert (dest / "SKILL.md").read_text() == "# Skill"

    # Symlink to a FIFO in a subdirectory hits the symlink target check first
    # (top-down walk visits the root symlink before the child FIFO).
    sub = real_skill / "sub"
    sub.mkdir()
    os.mkfifo(sub / "pipe")
    pipe_link = real_skill / "pipe_link"
    os.symlink("sub/pipe", pipe_link)
    with pytest.raises(
        SessionPathConfinementError, match="non-file symlink target"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert (dest / "SKILL.md").read_text() == "# Skill"

    # Removing the symlink leaves the direct FIFO, which is rejected as unsupported.
    pipe_link.unlink()
    with pytest.raises(
        SessionPathConfinementError, match="unsupported entry"
    ) as exc_info:
        generator._setup_skills(["my-skill"])
    assert str(tmp_path) not in str(exc_info.value)
    assert (dest / "SKILL.md").read_text() == "# Skill"

    # Top-level FIFO as source skill is rejected as non-directory.
    fifo_skill = real_home / ".gemini" / "skills" / "fifo-skill"
    os.mkfifo(fifo_skill)
    with pytest.raises(
        SessionPathConfinementError, match="not a directory"
    ) as exc_info:
        generator._setup_skills(["fifo-skill"])
    assert str(tmp_path) not in str(exc_info.value)


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="symlinks not supported")
def test_setup_skills_allows_internal_file_symlink_and_replaces_existing_dir(
    tmp_path, monkeypatch
):
    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    bin_dir = real_skill / "scripts" / "bin"
    bin_dir.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Skill")
    (real_skill / "scripts" / "run.sh").write_text("echo ok")
    os.symlink("../run.sh", bin_dir / "run")

    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    outside_marker = outside_dir / "keep.txt"
    outside_marker.write_text("keep")

    existing_dest = fake_skills_dir / "my-skill"
    existing_dest.mkdir(parents=True)
    (existing_dest / "stale.txt").write_text("stale")
    os.symlink(outside_dir, existing_dest / "inner_link")

    generator._setup_skills(["my-skill"])

    assert outside_marker.read_text() == "keep"
    assert not (existing_dest / "stale.txt").exists()
    assert (existing_dest / "SKILL.md").read_text() == "# Skill"
    assert (existing_dest / "scripts" / "bin" / "run").read_text() == "echo ok"


def test_setup_skills_replaces_file_skips_same_path_and_fails_on_missing(
    tmp_path, monkeypatch
):
    generator, real_home, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    real_skill.mkdir(parents=True)
    (real_skill / "SKILL.md").write_text("# Skill")

    dest = fake_skills_dir / "my-skill"
    dest.write_text("not a directory")
    with pytest.raises(AgentSetupError, match=r"setup.skills\[1\]: Requested skill not found"):
        generator._setup_skills(["my-skill", "nonexistent-skill"])
    assert dest.is_dir()
    assert (dest / "SKILL.md").read_text() == "# Skill"

    fake_home = tmp_path / ".venv" / "fake_home"
    same_home_gen, _, _ = _make_skill_test_generator(
        tmp_path, monkeypatch, real_home=fake_home
    )
    same_home_gen._setup_skills(["my-skill"])
    assert (dest / "SKILL.md").read_text() == "# Skill"


def test_init_rejects_unsafe_string_skill_before_touching_host(tmp_path, monkeypatch):
    outside_dir = tmp_path / "outside_dir"
    outside_dir.mkdir()
    marker = outside_dir / "keep.txt"
    marker.write_text("keep")

    real_home = tmp_path / "real_home"
    real_home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)

    with patch(
        "generators.models.gemini_cli.subprocess.run",
        return_value=MagicMock(returncode=0, stdout="fake-token"),
    ):
        with pytest.raises(SessionPathConfinementError, match="Invalid skill name"):
            GeminiCliGenerator({"setup": {"skills": [str(outside_dir)]}})

    assert outside_dir.is_dir()
    assert marker.read_text() == "keep"


def test_setup_skills_rejects_overlong_skill_name_without_host_path(
    tmp_path, monkeypatch
):
    generator, _, fake_skills_dir = _make_skill_test_generator(tmp_path, monkeypatch)
    long_name = "a" * 300

    with pytest.raises(
        SessionPathConfinementError, match="exceeds maximum length"
    ) as exc_info:
        generator._setup_skills([long_name])

    msg = str(exc_info.value)
    assert str(tmp_path) not in msg
    assert long_name not in msg
    assert list(fake_skills_dir.iterdir()) == []


def test_setup_skills_wraps_lstat_oserror_on_skill_root_without_host_path(
    tmp_path, monkeypatch
):
    generator, real_home, fake_skills_dir = _make_skill_test_generator(
        tmp_path, monkeypatch
    )
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    real_skill.mkdir(parents=True)
    dest = fake_skills_dir / "my-skill"
    dest.mkdir(parents=True)
    (dest / "SKILL.md").write_text("# Keep")

    real_skill_resolved = os.path.realpath(str(real_skill))
    orig_lstat = os.lstat

    def _failing_lstat(path, *args, **kwargs):
        if os.fspath(path) == real_skill_resolved:
            raise OSError(errno.ENAMETOOLONG, "File name too long", str(real_skill))
        return orig_lstat(path, *args, **kwargs)

    with patch("generators.models.gemini_cli.os.lstat", side_effect=_failing_lstat):
        with pytest.raises(
            SessionPathConfinementError, match="Unable to inspect skill path"
        ) as exc_info:
            generator._setup_skills(["my-skill"])

    assert str(tmp_path) not in str(exc_info.value)
    assert (dest / "SKILL.md").read_text() == "# Keep"


def test_setup_skills_fails_on_unreadable_subdir_or_entry_before_deleting_dest(
    tmp_path, monkeypatch
):
    generator, real_home, fake_skills_dir = _make_skill_test_generator(
        tmp_path, monkeypatch
    )
    real_skill = real_home / ".gemini" / "skills" / "my-skill"
    sub = real_skill / "restricted"
    sub.mkdir(parents=True)
    entry = real_skill / "SKILL.md"
    entry.write_text("# New")

    dest = fake_skills_dir / "my-skill"
    dest.mkdir(parents=True)
    (dest / "SKILL.md").write_text("# Keep")

    sub_resolved = os.path.realpath(str(sub))
    orig_scandir = os.scandir

    def _failing_scandir(path=".", *args, **kwargs):
        if os.fspath(path) == sub_resolved:
            raise PermissionError(errno.EACCES, "Permission denied", str(sub))
        return orig_scandir(path, *args, **kwargs)

    with patch("os.scandir", side_effect=_failing_scandir):
        with pytest.raises(
            SessionPathConfinementError, match="Unable to inspect skill directory"
        ) as exc_info:
            generator._setup_skills(["my-skill"])

    assert str(tmp_path) not in str(exc_info.value)
    assert (dest / "SKILL.md").read_text() == "# Keep"

    entry_resolved = os.path.realpath(str(entry))
    orig_lstat = os.lstat

    def _failing_entry_lstat(path, *args, **kwargs):
        if os.fspath(path) == entry_resolved:
            raise PermissionError(errno.EACCES, "Permission denied", str(entry))
        return orig_lstat(path, *args, **kwargs)

    with patch("generators.models.gemini_cli.os.lstat", side_effect=_failing_entry_lstat):
        with pytest.raises(
            SessionPathConfinementError, match="Unable to inspect skill entry"
        ) as exc_info:
            generator._setup_skills(["my-skill"])

    assert str(tmp_path) not in str(exc_info.value)
    assert "SKILL.md" in str(exc_info.value)
    assert (dest / "SKILL.md").read_text() == "# Keep"
