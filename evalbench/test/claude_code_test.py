import json
import os
import sys
from unittest.mock import MagicMock, patch, ANY

import pytest

# Add parent directory to path so we can import generators
sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from generators.models.agent_cli import AgentSetupError
from generators.models.claude_code import ClaudeCodeGenerator


@patch('generators.models.claude_code.os.makedirs')
@patch('generators.models.claude_code.shutil.copy2')
@patch('generators.models.claude_code.os.path.isdir', return_value=True)
def test_setup_triggers_plugin_install(mock_isdir, mock_copy, mock_makedirs, monkeypatch):
    monkeypatch.setenv("HOME", "/fake/real_home")

    config = {
        "model": "claude-opus-4-6",
        "setup": {
            "skills": [
                {
                    "action": "install_from_repo",
                    "url": "https://github.com/user/repo.git"
                }
            ]
        }
    }

    # Custom side effect for open to handle different files
    def mock_open_side_effect(filepath, mode='r', *args, **kwargs):
        mock_file = MagicMock()
        if "marketplace.json" in filepath:
            mock_file.read.return_value = '{"name": "repo", "plugins": [{"name": "my-plugin"}]}'
        elif "settings.json" in filepath:
            mock_file.read.return_value = '{}'
        else:
            mock_file.read.return_value = '{}'

        context_mock = MagicMock()
        context_mock.__enter__.return_value = mock_file
        return context_mock

    # Custom side effect for os.path.exists
    def mock_exists_side_effect(path):
        if "marketplace.json" in path:
            return True
        if "settings.json" in path:
            return True
        return False

    with (
        patch('generators.models.claude_code.open', side_effect=mock_open_side_effect),
        patch('generators.models.claude_code.os.path.exists', side_effect=mock_exists_side_effect),
        patch.object(ClaudeCodeGenerator, '_clone_plugin_repo', return_value="/fake/real_home/.claude/plugins/marketplaces/repo") as mock_clone,
        patch.object(ClaudeCodeGenerator, '_install_plugin') as mock_install
    ):
        ClaudeCodeGenerator(config)

        mock_clone.assert_called_once()
        # Verify it called install with correct plugin ID and some env dict
        mock_install.assert_called_once_with("my-plugin@repo", ANY)


@patch('generators.models.claude_code.os.makedirs')
@patch('generators.models.claude_code.open', create=True)
def test_install_plugin_runs_init_and_install(mock_open, mock_makedirs, monkeypatch):
    monkeypatch.setenv("HOME", "/fake/real_home")

    # Mock open to return empty json for settings.json during init
    mock_open.return_value.__enter__.return_value.read.return_value = '{}'

    generator = ClaudeCodeGenerator({"model": "claude-opus-4-6"})

    with patch.object(generator, '_execute_cli_command') as mock_execute:
        # The initialization probe can fail before authentication is ready.
        mock_execute.side_effect = [MagicMock(returncode=1), MagicMock(returncode=0)]

        generator._install_plugin("my-plugin")

        assert mock_execute.call_count == 2

        # First call: init
        first_call_args = mock_execute.call_args_list[0][0][0]
        assert "initialize_session" in first_call_args
        assert "-p" in first_call_args

        # Second call: install
        second_call_args = mock_execute.call_args_list[1][0][0]
        assert "plugins" in second_call_args
        assert "install" in second_call_args
        assert "my-plugin" in second_call_args


@pytest.fixture
def marketplace(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(tmp_path))
    directory = tmp_path / "marketplace" / ".claude-plugin"
    directory.mkdir(parents=True)
    return directory / "marketplace.json"


@pytest.mark.parametrize("code, reason", [
    (1, "installation failed (exit 1)"),
    (124, "installation timed out after 120s"),
])
def test_local_plugin_failure_stops_setup(marketplace, code, reason):
    marketplace.write_text('{"name": "repo", "plugins": [{"name": "demo"}]}')
    config = {"setup": {"skills_dir": str(marketplace.parent.parent)}}
    with patch.object(ClaudeCodeGenerator, "_execute_cli_command") as execute:
        execute.side_effect = [MagicMock(returncode=0), MagicMock(returncode=code, stderr="private")]
        with pytest.raises(AgentSetupError) as exc:
            ClaudeCodeGenerator(config)

    assert "claude_code setup.skills_dir" in str(exc.value)
    assert reason in str(exc.value)
    assert "private" not in str(exc.value)
    assert all(call.kwargs["timeout_seconds"] == 120 for call in execute.call_args_list)


@pytest.mark.parametrize("content, reason", [
    (None, "Cannot read"),
    ("{", "Invalid JSON"),
    ("[]", "JSON object"),
    ('{"plugins": ["demo"]}', "Missing marketplace name"),
    ('{"name": "repo", "plugins": []}', "nonempty plugins list"),
    ('{"name": "repo", "plugins": [{}]}', "Missing plugin name"),
])
def test_invalid_marketplace_stops_before_install(marketplace, content, reason):
    if content is not None:
        marketplace.write_text(content)
    with patch.object(ClaudeCodeGenerator, "_install_plugin") as install:
        with pytest.raises(AgentSetupError, match=reason):
            ClaudeCodeGenerator({"setup": {"skills_dir": str(marketplace.parent.parent)}})
        install.assert_not_called()


def test_missing_mcp_plugin_does_not_install_first_plugin(marketplace):
    marketplace.write_text('{"name": "repo", "plugins": [{"name": "other"}]}')
    entry = {"action": "install_from_repo", "url": "https://example.org/repo", "plugin": "demo"}
    with (
        patch.object(ClaudeCodeGenerator, "_clone_plugin_repo", return_value=str(marketplace.parent.parent)),
        patch.object(ClaudeCodeGenerator, "_install_plugin") as install,
        pytest.raises(AgentSetupError, match=r"setup.mcp_servers\[0\]: Requested plugin not found"),
    ):
        ClaudeCodeGenerator({"setup": {"mcp_servers": [entry]}})
    install.assert_not_called()


TOOL_USE_EVENT = {
    "type": "assistant",
    "message": {
        "content": [
            {
                "type": "tool_use",
                "id": "toolu_01",
                "name": "mcp__cloud-sql__list_instances",
                "input": {"project": "p"},
            }
        ]
    },
}

TOOL_RESULT_EVENT = {
    "type": "user",
    "message": {
        "content": [
            {"type": "tool_result", "tool_use_id": "toolu_01", "content": "ok"}
        ]
    },
}

RESULT_EVENT = {"type": "result", "session_id": "s1", "usage": {}}


def _stamp(events_at):
    started_at_ms, tool_durations = {}, {}
    for event, arrival_ms in events_at:
        ClaudeCodeGenerator._stamp_tool_event(
            json.dumps(event), arrival_ms, started_at_ms, tool_durations)
    return tool_durations


def test_stamp_tool_event_measures_gap_between_use_and_result():
    assert _stamp([(TOOL_USE_EVENT, 1000.0)]) == {}
    assert _stamp(
        [(TOOL_USE_EVENT, 1000.0), (TOOL_RESULT_EVENT, 1250.0)]
    ) == {"toolu_01": 250}


def test_stamp_tool_event_handles_top_level_tool_result():
    top_level = {"type": "tool_result", "tool_use_id": "toolu_01"}
    assert _stamp(
        [(TOOL_USE_EVENT, 1000.0), (top_level, 1100.0)]
    ) == {"toolu_01": 100}


def test_stamp_tool_event_pairs_parallel_calls_by_id():
    parallel_use = {
        "type": "assistant",
        "message": {
            "content": [
                {"type": "tool_use", "id": "toolu_01", "name": "a"},
                {"type": "tool_use", "id": "toolu_02", "name": "b"},
            ]
        },
    }

    def result_for(tool_id):
        return {
            "type": "user",
            "message": {
                "content": [{"type": "tool_result", "tool_use_id": tool_id}]
            },
        }

    assert _stamp([
        (parallel_use, 1000.0),
        (result_for("toolu_02"), 1100.0),
        (result_for("toolu_01"), 1300.0),
    ]) == {"toolu_01": 300, "toolu_02": 100}


def test_stamp_tool_event_ignores_unpaired_and_malformed_lines():
    orphan_result = {"type": "user", "message": {
        "content": [{"type": "tool_result", "tool_use_id": "unknown"}]}}
    assert _stamp([(orphan_result, 1000.0)]) == {}

    started_at_ms, tool_durations = {}, {}
    for line in ("", "   ", "not json", "[]"):
        ClaudeCodeGenerator._stamp_tool_event(
            line, 1000.0, started_at_ms, tool_durations)
    assert tool_durations == {}


def test_streaming_timeout_keeps_stderr_diagnostics():
    """The non-streaming path appends captured stderr to the timeout message;
    dropping it here loses the CLI's own reason for hanging."""
    generator = object.__new__(ClaudeCodeGenerator)
    generator.fake_home = os.getcwd()

    result, _ = ClaudeCodeGenerator._execute_cli_streaming(
        generator,
        ["sh", "-c", "echo 'rate limit reached' >&2; sleep 30"],
        timeout_seconds=1,
    )

    assert result.returncode == 124
    assert "TimeoutError: Command timed out after 1 seconds" in result.stderr
    assert "rate limit reached" in result.stderr


def test_stamp_tool_event_survives_null_message_and_content():
    """A null `message`/`content` defeats dict.get defaults, and the raised
    AttributeError would drop the timing for every tool after it."""
    null_events = [
        {"type": "user", "message": None},
        {"type": "assistant", "message": None},
        {"type": "assistant", "message": {"content": None}},
        {"type": "user", "message": {"content": "plain text"}},
    ]
    events_at = [(event, 1050.0) for event in null_events]
    assert _stamp(
        [(TOOL_USE_EVENT, 1000.0)] + events_at + [(TOOL_RESULT_EVENT, 1250.0)]
    ) == {"toolu_01": 250}


@patch('generators.models.claude_code.os.makedirs')
@patch('generators.models.claude_code.open', create=True)
def test_parse_stream_json_accumulates_tool_durations(
        mock_open, mock_makedirs, monkeypatch):
    """durationMs was initialized and never accumulated, so tool_call_latency
    scored 0 for every scenario."""
    monkeypatch.setenv("HOME", "/fake/real_home")
    mock_open.return_value.__enter__.return_value.read.return_value = '{}'

    generator = ClaudeCodeGenerator({"model": "claude-opus-4-6"})
    stream = "\n".join(
        json.dumps(e)
        for e in (TOOL_USE_EVENT, TOOL_RESULT_EVENT, RESULT_EVENT))

    parsed = json.loads(generator._parse_stream_json(
        stream, tool_durations={"toolu_01": 250}))

    tools = parsed["stats"]["tools"]
    assert tools["totalDurationMs"] == 250
    assert tools["byName"]["cloud-sql__list_instances"]["durationMs"] == 250


def test_extract_skills_strips_plugin_namespace():
    """The `Skill` tool names plugin skills `<plugin>:<skill>`, which matches no
    skill directory, so both skills scorers graded an activated skill as 0."""
    generator = object.__new__(ClaudeCodeGenerator)
    stdout = json.dumps({"stats": {"tools": {"byName": {"Skill": {"parameters": [
        {"skill": "cloud-sql-postgresql:cloud-sql-postgres-admin"}]}}}}})

    with patch.object(ClaudeCodeGenerator, '_get_installed_skills', return_value=set()):
        assert generator.extract_skills(stdout) == ["cloud-sql-postgres-admin"]


def test_translate_mcp_config_forwards_oauth_scopes():
    generator = object.__new__(ClaudeCodeGenerator)
    generator.env = {}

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
        assert translated["type"] == "http"
        assert translated["url"] == "https://test-dfareporting.sandbox.googleapis.com/mcp"
        assert translated["headers"]["Authorization"] == "Bearer fake_token"
        assert translated["headers"]["X-Goog-User-Project"] == "my-project"
        assert '--scopes="https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/dfareporting"' in translated["headersHelper"]

        mock_fetch.assert_called_once_with(scopes=[
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/dfareporting",
        ])


def test_fetch_gcloud_access_token_passes_scopes():
    generator = object.__new__(ClaudeCodeGenerator)
    generator.env = {}

    scopes = [
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/dfareporting",
    ]

    with patch('generators.models.claude_code.subprocess.run') as mock_run:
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


def test_headers_helper_rejects_unsafe_scopes():
    with pytest.raises(ValueError, match="Invalid or unsafe OAuth scope"):
        ClaudeCodeGenerator._google_credentials_headers_helper(
            scopes=['https://example.com"; rm -rf /; "']
        )


def test_fetch_gcloud_access_token_rejects_unsafe_scopes():
    generator = object.__new__(ClaudeCodeGenerator)
    generator.env = {}
    with pytest.raises(ValueError, match="Invalid or unsafe OAuth scope"):
        generator._fetch_gcloud_access_token(
            scopes=['$(whoami)']
        )


def _vertex_generator(tmp_path, monkeypatch, server_mode):
    """Builds a Vertex ClaudeCodeGenerator whose real HOME holds a gcloud
    config with cached credentials, in local or eval-server mode."""
    real_gcloud = tmp_path / "home" / ".config" / "gcloud"
    real_gcloud.mkdir(parents=True)
    (real_gcloud / "access_tokens.db").write_text("cached-token")
    (real_gcloud / "application_default_credentials.json").write_text("{}")
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "generators.models.claude_code.SESSIONS_ROOT", str(tmp_path / "sessions"))
    argv0 = "/evalbench/evalbench/eval_server.py" if server_mode else "pytest"
    monkeypatch.setattr(sys, "argv", [argv0])
    from util.context import rpc_id_var

    token = (
        rpc_id_var.set("claude_vertex_session_0123456789")
        if server_mode
        else None
    )
    try:
        return ClaudeCodeGenerator(
            {"model": "claude-opus-4-6", "use_vertex": True}
        )
    finally:
        if token is not None:
            rpc_id_var.reset(token)


def test_eval_server_does_not_copy_host_gcloud_config(
    tmp_path, monkeypatch
):
    """On the eval server the host's gcloud config is not copied into the
    session sandbox and no ADC file is set. Claude and gcloud use the
    metadata server."""
    generator = _vertex_generator(tmp_path, monkeypatch, server_mode=True)

    fake_gcloud = os.path.join(generator.fake_home, ".config", "gcloud")
    assert generator.fake_home.startswith(str(tmp_path / "sessions"))
    assert not os.path.exists(os.path.join(fake_gcloud, "access_tokens.db"))
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in generator.env
    assert generator.env["CLOUDSDK_CONFIG"] == fake_gcloud


def test_local_run_copies_gcloud_credentials_into_the_sandbox(
    tmp_path, monkeypatch
):
    """Locally the developer's gcloud login is copied into the sandbox, so
    skill scripts can use it."""
    generator = _vertex_generator(tmp_path, monkeypatch, server_mode=False)

    fake_gcloud = os.path.join(generator.fake_home, ".config", "gcloud")
    assert os.path.exists(os.path.join(fake_gcloud, "access_tokens.db"))
    assert generator.env["GOOGLE_APPLICATION_CREDENTIALS"] == os.path.join(
        fake_gcloud, "application_default_credentials.json")


def test_translate_mcp_config_gives_no_google_token_to_other_host():
    generator = object.__new__(ClaudeCodeGenerator)
    generator.env = {}

    mcp_config = {
        "httpUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
        "oauth": {"scopes": ["https://www.googleapis.com/auth/cloud-platform"]},
    }

    with patch.object(generator, '_fetch_gcloud_access_token') as mock_fetch:
        with pytest.raises(ValueError, match="cannot use google_credentials auth"):
            generator._translate_mcp_config("other", mcp_config)

    mock_fetch.assert_not_called()


@pytest.mark.parametrize("prompt", ["hello", "--version", "-h"])
def test_prompt_is_the_last_argument_after_the_option_delimiter(prompt):
    from generators.models.claude_code import CLICommand

    generator = object.__new__(ClaudeCodeGenerator)
    generator.env = {}
    generator.model = "claude-opus-4-6"
    generator.allowed_tools = ["Bash", "Read"]
    generator.fake_home = os.getcwd()

    cli_cmd = CLICommand(
        "claude", prompt, resume=True,
        session_id="3f2b8c1e-9a4d-4e6f-8b7a-1c2d3e4f5a6b")

    completed = MagicMock(stdout="", stderr="")
    with patch.object(
        generator, '_execute_cli_streaming', return_value=(completed, {}),
    ) as mock_exec:
        generator._run_claude_code(cli_cmd)

    command = mock_exec.call_args.args[0]
    assert command[:2] == ["claude", "-p"]
    assert command[-2:] == ["--", prompt]
    assert command.count(prompt) == 1
