import json
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from generators.models.gemini_cli import GeminiCliGenerator


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
@patch('generators.models.gemini_cli.shutil.copytree')
@patch('generators.models.gemini_cli.shutil.rmtree')
def test_setup_single_skill_string(
    mock_rmtree,
    mock_copytree,
    mock_exists,
    mock_run,
    monkeypatch,
):
    real_home = "/fake/real_home"
    real_skill_path = os.path.join(real_home, ".gemini", "skills", "my-single-skill")

    mock_exists.side_effect = lambda path: path == real_skill_path
    mock_run.return_value = MagicMock(returncode=0, stdout="fake-token")

    config = {"setup": {"skills": ["my-single-skill"]}}

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    expected_fake_home = os.path.abspath(os.path.join(".venv", "fake_home"))
    expected_fake_skill_path = os.path.join(
        expected_fake_home, ".gemini", "skills", "my-single-skill"
    )
    mock_copytree.assert_called_once_with(real_skill_path, expected_fake_skill_path)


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
@patch('generators.models.gemini_cli.os.path.exists')
@patch('generators.models.gemini_cli.shutil.copytree')
@patch('generators.models.gemini_cli.shutil.rmtree')
def test_setup_multiple_skills_string(
    mock_rmtree,
    mock_copytree,
    mock_exists,
    mock_run,
    monkeypatch,
):
    real_home = "/fake/real_home"
    skill_a_path = os.path.join(real_home, ".gemini", "skills", "skill-A")
    skill_b_path = os.path.join(real_home, ".gemini", "skills", "skill-B")

    mock_exists.side_effect = lambda path: path in (skill_a_path, skill_b_path)
    mock_run.return_value = MagicMock(returncode=0, stdout="fake-token")

    config = {"setup": {"skills": ["skill-A", "skill-B"]}}

    monkeypatch.setenv("HOME", real_home)
    with (
        patch('generators.models.gemini_cli.os.makedirs'),
        patch('generators.models.gemini_cli.open', create=True),
    ):
        GeminiCliGenerator(config)

    expected_fake_home = os.path.abspath(os.path.join(".venv", "fake_home"))
    expected_fake_a = os.path.join(expected_fake_home, ".gemini", "skills", "skill-A")
    expected_fake_b = os.path.join(expected_fake_home, ".gemini", "skills", "skill-B")

    assert mock_copytree.call_count == 2
    mock_copytree.assert_any_call(skill_a_path, expected_fake_a)
    mock_copytree.assert_any_call(skill_b_path, expected_fake_b)


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_link(
    mock_exists,
    mock_run,
    monkeypatch,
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

    assert mock_run.call_count == 3
    calls = [call[0][0] for call in mock_run.call_args_list]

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
    assert expected_cmd in calls


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_install_by_path(
    mock_exists,
    mock_run,
    monkeypatch,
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

    assert mock_run.call_count == 3
    calls = [call[0][0] for call in mock_run.call_args_list]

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
    assert expected_cmd in calls


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_install_by_name(
    mock_exists,
    mock_run,
    monkeypatch,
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

    assert mock_run.call_count == 3
    calls = [call[0][0] for call in mock_run.call_args_list]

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
    assert expected_cmd in calls


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_enable(
    mock_exists,
    mock_run,
    monkeypatch,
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

    assert mock_run.call_count == 3
    calls = [call[0][0] for call in mock_run.call_args_list]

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
    assert expected_cmd in calls


@patch('generators.models.gemini_cli.subprocess.run')
@patch('generators.models.gemini_cli.os.path.exists')
def test_setup_skill_dict_disable(
    mock_exists,
    mock_run,
    monkeypatch,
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

    assert mock_run.call_count == 3
    calls = [call[0][0] for call in mock_run.call_args_list]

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
    assert expected_cmd in calls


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
