import gc
import json
import logging
import os
import shutil
import stat
import subprocess
import sys
import threading
from unittest.mock import MagicMock, patch

import pytest

sys.path.append(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from generators.models import agy_cli
from generators.models.agy_cli import AgyCliGenerator, CLICommand


APP_DATA_SUBPATH = os.path.join(".gemini", "antigravity-cli")

# Sample agy UI model label used throughout the tests.
_MODEL_LABEL = "Gemini 3.1 Pro (High)"


@pytest.fixture
def sandbox(tmp_path, monkeypatch):
    """Isolates HOME under a throwaway dir so the generator builds its sandbox
    there instead of touching the real machine. Returns the host (real) home
    path for tests that need to pre-seed host-side files.

    Seeds a host ADC file so auth resolves to a file and not to the metadata
    server. Tests that exercise credential resolution drop it with
    _remove_adc.
    """
    real_home = tmp_path / "real_home"
    real_home.mkdir()
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("HOME", str(real_home))
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)
    _seed_adc(real_home)
    return real_home


@pytest.fixture(autouse=True)
def skip_agy_install(request):
    """The generator installs the agy binary into the session sandbox during
    __init__. That hits the network, so stub it to a no-op for every test --
    the binary path (self.agy_bin) is still set by _init_paths. Tests that
    exercise the real installer opt out with @pytest.mark.real_agy_install."""
    if request.node.get_closest_marker("real_agy_install"):
        yield
        return
    with patch.object(
        AgyCliGenerator, "_ensure_agy_installed", lambda self: None
    ):
        yield


@pytest.fixture(autouse=True)
def reset_updated_agy_bins():
    """Clears the per-process record of updated agy binaries, so that no
    test depends on another test's update."""
    agy_cli._UPDATED_AGY_BINS.clear()
    yield
    agy_cli._UPDATED_AGY_BINS.clear()


_REAL_RESOLVE_AGY_VERSION = AgyCliGenerator._resolve_agy_version


@pytest.fixture(autouse=True)
def skip_agy_probe(request):
    """The generator runs ``agy --version`` and an ``agy -p`` startup probe
    during __init__. Stub both for every test. Tests that exercise the probe
    opt out with @pytest.mark.real_agy_probe. Version tests call
    _REAL_RESOLVE_AGY_VERSION directly."""
    with patch.object(
        AgyCliGenerator, "_resolve_agy_version", lambda self: "agy"
    ):
        if request.node.get_closest_marker("real_agy_probe"):
            yield
            return
        with patch.object(
            AgyCliGenerator, "_verify_runtime", lambda self, servers: None
        ):
            yield


@pytest.fixture
def mock_run():
    """Patches the generator's ``subprocess.run`` with a success-by-default
    mock. Tests needing custom behavior set ``side_effect``."""
    with patch("generators.models.agy_cli.subprocess.run") as m:
        m.return_value = MagicMock(returncode=0, stdout="", stderr="")
        yield m


def _install_calls(mock_run):
    """Returns the ``agy plugin install`` subprocess calls captured. The
    executable (argv[0]) is the per-session sandbox binary path, so match on
    the ``plugin install`` subcommand rather than a fixed command name."""
    return [
        c for c in mock_run.call_args_list
        if c.args and list(c.args[0][1:3]) == ["plugin", "install"]
    ]


def test_setup_skills_string_runs_plugin_install(mock_run, sandbox):
    """String entries are passed straight to ``agy plugin install``."""
    generator = AgyCliGenerator({"setup": {"skills": ["plugin-A", "plugin-B"]}})

    calls = _install_calls(mock_run)
    assert len(calls) == 2
    assert list(calls[0].args[0]) == [
        generator.agy_bin, "plugin", "install", "plugin-A",
    ]
    assert list(calls[1].args[0]) == [
        generator.agy_bin, "plugin", "install", "plugin-B",
    ]


def test_install_from_repo_local_path_installs_directly(
    mock_run, sandbox, tmp_path,
):
    """A local plugin directory is installed in place -- no git clone."""
    local_dir = str(tmp_path / "my-plugin")
    generator = AgyCliGenerator({})
    generator._setup_skills(
        [{"action": "install_from_repo", "path": local_dir}]
    )

    git_calls = [
        c for c in mock_run.call_args_list
        if c.args and list(c.args[0][:2]) == ["git", "clone"]
    ]
    assert git_calls == []
    calls = _install_calls(mock_run)
    assert len(calls) == 1
    assert list(calls[0].args[0]) == [
        generator.agy_bin, "plugin", "install", local_dir,
    ]


def test_install_from_repo_git_url_clones_then_installs(mock_run, sandbox):
    """A git URL is cloned first, then the clone dir is plugin-installed."""
    repo_url = "https://github.com/example/agy-skill-pack.git"
    generator = AgyCliGenerator({})
    generator._setup_skills(
        [{"action": "install_from_repo", "url": repo_url}]
    )

    git_calls = [
        c for c in mock_run.call_args_list
        if c.args and list(c.args[0][:2]) == ["git", "clone"]
    ]
    assert len(git_calls) == 1
    clone_target = git_calls[0].args[0][-1]
    expected_clone = os.path.join(
        generator.app_data_dir, ".skill_clones", "agy-skill-pack"
    )
    assert clone_target == expected_clone

    calls = _install_calls(mock_run)
    assert len(calls) == 1
    assert list(calls[0].args[0]) == [
        generator.agy_bin, "plugin", "install", expected_clone,
    ]


def test_clone_skill_repo_clears_stale_dir_before_clone(mock_run, sandbox):
    """An existing directory at the clone target is removed prior to cloning."""
    generator = AgyCliGenerator({})
    workdir = os.path.join(generator.app_data_dir, ".skill_clones")
    os.makedirs(workdir, exist_ok=True)

    url = "https://github.com/example/agy-skill-pack.git"
    stale = os.path.join(workdir, "agy-skill-pack")
    os.makedirs(stale)

    result = generator._clone_skill_repo(url, workdir, generator._merged_env())

    # git is mocked, so nothing recreates the dir -- its absence is proof the
    # pre-clone rmtree ran.
    assert not os.path.exists(stale)
    assert result == stale
    git_calls = [
        c for c in mock_run.call_args_list
        if c.args and list(c.args[0][:2]) == ["git", "clone"]
    ]
    assert len(git_calls) == 1


def test_clone_skill_repo_timeout_returns_none(mock_run, sandbox, caplog):
    """A clone that exceeds the timeout returns None (skipping the skill)
    rather than propagating TimeoutExpired, and logs an error."""
    generator = AgyCliGenerator({})
    workdir = os.path.join(generator.app_data_dir, ".skill_clones")
    os.makedirs(workdir, exist_ok=True)

    url = "https://github.com/example/agy-skill-pack.git"
    mock_run.side_effect = subprocess.TimeoutExpired(cmd="git clone", timeout=120)

    with caplog.at_level(logging.ERROR):
        result = generator._clone_skill_repo(url, workdir, generator._merged_env())

    assert result is None
    assert any("timed out" in r.getMessage() for r in caplog.records)


def test_unsupported_skill_action_is_logged_not_executed(
    mock_run, sandbox, caplog,
):
    """Legacy dict actions (link/enable/disable/uninstall) are not
    supported -- only string targets and install_from_repo are. Make sure
    they don't trigger subprocess calls and that a warning is emitted."""
    generator = AgyCliGenerator({})
    with caplog.at_level(logging.WARNING):
        generator._setup_skills([
            {"action": "link", "path": "/path/to/my-skill"},
            {"action": "enable", "name": "my-skill"},
        ])

    assert mock_run.call_count == 0
    assert any("Unsupported skill action" in r.message for r in caplog.records)


def _local_agy_bin():
    """The per-session agy binary path for a local (non-eval_server) run,
    resolved against cwd. The `sandbox` fixture chdirs into the per-test tmp
    dir; keep in sync with AgyCliGenerator._init_paths."""
    return os.path.join(
        os.path.abspath(os.path.join(".venv", "fake_home_agy")),
        ".local", "bin", "agy",
    )


def _seed_agy_bin():
    """Writes an executable at the local sandbox's agy path."""
    agy_bin = _local_agy_bin()
    os.makedirs(os.path.dirname(agy_bin), exist_ok=True)
    with open(agy_bin, "w") as f:
        f.write("#!/bin/sh\n")
    os.chmod(agy_bin, 0o755)
    return agy_bin


@pytest.mark.real_agy_install
def test_ensure_agy_installed_updates_existing_binary(mock_run, sandbox):
    """An existing binary is updated, not reinstalled."""
    agy_bin = _seed_agy_bin()

    AgyCliGenerator({})

    cmds = [list(c.args[0]) for c in mock_run.call_args_list]
    assert cmds == [[agy_bin, "update"]]


@pytest.mark.real_agy_install
def test_existing_binary_is_updated_before_the_version_is_read(
    mock_run, sandbox,
):
    """The version is read after the update."""
    _seed_agy_bin()
    order = []

    def fake_run(cmd, *args, **kwargs):
        order.append(cmd[1])
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with patch.object(AgyCliGenerator, "_resolve_agy_version",
                      lambda self: order.append("--version") or "agy"):
        AgyCliGenerator({})

    assert order == ["update", "--version"]


@pytest.mark.real_agy_install
def test_existing_binary_is_updated_once_per_process(mock_run, sandbox):
    """A generator built again in the same process skips the update."""
    _seed_agy_bin()

    AgyCliGenerator({})
    AgyCliGenerator({})

    cmds = [list(c.args[0]) for c in mock_run.call_args_list]
    assert [cmd[1] for cmd in cmds] == ["update"]


@pytest.mark.real_agy_install
@pytest.mark.parametrize("failure", [
    MagicMock(returncode=1, stdout="", stderr="network down"),
    subprocess.TimeoutExpired(cmd="agy update", timeout=120),
    PermissionError(13, "Permission denied"),
], ids=["nonzero_exit", "timeout", "oserror"])
def test_failed_update_keeps_the_current_binary(
    mock_run, sandbox, caplog, failure,
):
    """A failed update is logged, not raised."""
    _seed_agy_bin()
    if isinstance(failure, Exception):
        mock_run.side_effect = failure
    else:
        mock_run.return_value = failure

    with caplog.at_level(logging.WARNING):
        AgyCliGenerator({})

    assert any("keeping the current binary" in r.getMessage()
               for r in caplog.records)


def test_auto_update_is_disabled_by_default(sandbox):
    """agy must not replace its binary while the eval runs."""
    generator = AgyCliGenerator({})

    assert generator._merged_env()["AGY_CLI_DISABLE_AUTO_UPDATE"] == "true"


def test_model_config_can_enable_auto_update(sandbox):
    generator = AgyCliGenerator(
        {"env": {"AGY_CLI_DISABLE_AUTO_UPDATE": "false"}})

    assert generator._merged_env()["AGY_CLI_DISABLE_AUTO_UPDATE"] == "false"


@pytest.mark.real_agy_install
def test_ensure_agy_installed_downloads_then_runs_installer(mock_run, sandbox):
    """Cold sandbox: fetch the installer with curl, then run it with bash and
    an explicit --dir pointing at the session bin dir."""
    agy_bin = _local_agy_bin()

    def fake_run(cmd, *args, **kwargs):
        # The installer materializes the binary; simulate on the bash step.
        if cmd and cmd[0] == "bash":
            os.makedirs(os.path.dirname(agy_bin), exist_ok=True)
            with open(agy_bin, "w") as f:
                f.write("#!/bin/sh\n")
            os.chmod(agy_bin, 0o755)
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    gen = AgyCliGenerator({})

    cmds = [list(c.args[0]) for c in mock_run.call_args_list]
    assert cmds[0][0] == "curl"
    assert cmds[0][-1] == "https://antigravity.google/cli/install.sh"
    assert cmds[1][0] == "bash"
    assert cmds[1][cmds[1].index("--dir") + 1] == gen.bin_dir
    assert gen.agy_bin == agy_bin
    # A fresh install is not updated.
    assert len(cmds) == 2


@pytest.mark.real_agy_install
def test_ensure_agy_installed_raises_on_installer_failure(mock_run, sandbox):
    """A non-zero installer exit is fatal and surfaces the step + stderr."""
    mock_run.return_value = MagicMock(
        returncode=1, stdout="", stderr="network down"
    )
    with pytest.raises(RuntimeError, match="download agy installer"):
        AgyCliGenerator({})


@pytest.mark.real_agy_install
def test_ensure_agy_installed_raises_when_binary_absent_after_install(
    mock_run, sandbox,
):
    """The installer reporting success but leaving no executable is fatal --
    otherwise the failure would surface cryptically at first invocation."""
    mock_run.return_value = MagicMock(returncode=0, stdout="", stderr="")
    with pytest.raises(RuntimeError, match="no executable"):
        AgyCliGenerator({})


def test_run_command_argv_shape(mock_run, sandbox):
    """``_run_agy_cli`` must build ``agy -p <prompt>
    --dangerously-skip-permissions --output-format stream-json``.

    With no scenario ``work_dir``, the cwd fallback ``fake_home`` is still
    registered via ``--add-dir`` so agent writes land there instead of
    ``<appDataDir>/scratch`` -- parity with the other CLI harnesses."""
    generator = AgyCliGenerator({})
    cmd = CLICommand(cli="agy", prompt="hello world")
    generator._run_agy_cli(cmd)

    sent_argv = mock_run.call_args[0][0]
    assert sent_argv == [
        generator.agy_bin, "-p", "hello world",
        "--dangerously-skip-permissions", "--output-format", "stream-json",
        "--log-file", generator.cli_log_path,
        "--add-dir", generator.fake_home,
    ]
    assert mock_run.call_args.kwargs["cwd"] == generator.fake_home


def test_run_command_argv_resumes_by_conversation_id(mock_run, sandbox):
    """A resumed turn targets its own conversation. ``--continue`` would pick
    the most recent conversation in the sandbox, which can be another
    scenario's."""
    generator = AgyCliGenerator({})
    cmd = generator.create_command(
        cli="agy", prompt="next turn", resume=True, session_id="conv-123",
    )
    assert cmd.session_id == "conv-123"
    generator._run_agy_cli(cmd)

    sent_argv = mock_run.call_args[0][0]
    assert sent_argv == [
        generator.agy_bin, "-p", "next turn",
        "--dangerously-skip-permissions", "--output-format", "stream-json",
        "--log-file", generator.cli_log_path,
        "--add-dir", generator.fake_home, "--conversation", "conv-123",
    ]


def test_resume_without_session_id_starts_new_conversation(mock_run, sandbox):
    """Without a session ID (turn 1 emitted none), resume starts a new
    conversation. ``--continue`` can attach to another scenario's
    conversation."""
    generator = AgyCliGenerator({})
    cmd = CLICommand(cli="agy", prompt="next turn", resume=True)
    generator._run_agy_cli(cmd)

    sent_argv = mock_run.call_args[0][0]
    assert sent_argv == [
        generator.agy_bin, "-p", "next turn",
        "--dangerously-skip-permissions", "--output-format", "stream-json",
        "--log-file", generator.cli_log_path,
        "--add-dir", generator.fake_home,
    ]


def test_first_turn_ignores_session_id(mock_run, sandbox):
    """A session ID without ``resume`` adds no resume flag."""
    generator = AgyCliGenerator({})
    cmd = CLICommand(cli="agy", prompt="hello", session_id="conv-123")
    generator._run_agy_cli(cmd)

    sent_argv = mock_run.call_args[0][0]
    assert "--conversation" not in sent_argv
    assert "--continue" not in sent_argv


def test_run_command_argv_passes_work_dir_as_add_dir(mock_run, sandbox):
    """A scenario ``work_dir`` must reach agy as ``--add-dir``, not just as the
    subprocess cwd: without a registered workspace agy runs its shell and write
    tools in ``<appDataDir>/scratch``, so agent writes miss ``work_dir``. It
    also takes precedence over the ``fake_home`` fallback."""
    generator = AgyCliGenerator({})
    cmd = generator.create_command(
        cli="agy", prompt="hello world", cwd="/tmp/workspace"
    )
    assert cmd.cwd == "/tmp/workspace"
    generator._run_agy_cli(cmd)

    sent_argv = mock_run.call_args[0][0]
    assert sent_argv == [
        generator.agy_bin, "-p", "hello world",
        "--dangerously-skip-permissions", "--output-format", "stream-json",
        "--log-file", generator.cli_log_path, "--add-dir", "/tmp/workspace",
    ]
    assert mock_run.call_args.kwargs["cwd"] == "/tmp/workspace"


def test_init_raises_on_non_string_timeout(sandbox):
    """The generator should raise TypeError if timeout is not a string."""
    with pytest.raises(TypeError, match="timeout must be a string"):
        AgyCliGenerator({"timeout": 20})


def test_init_raises_on_invalid_timeout_format(sandbox):
    """The generator should raise ValueError if timeout format is invalid."""
    invalid_timeouts = ["20", "20 minutes", "20d", "abc", "m", "20m10"]
    for timeout in invalid_timeouts:
        with pytest.raises(ValueError, match="Invalid timeout format"):
            AgyCliGenerator({"timeout": timeout})


def test_init_accepts_valid_timeout_formats(sandbox):
    """The generator should accept valid timeout formats without raising."""
    valid_timeouts = ["20m", "300s", "1h30m", "1h", "10s"]
    for timeout in valid_timeouts:
        gen = AgyCliGenerator({"timeout": timeout})
        assert gen.timeout == timeout


def test_run_command_argv_shape_with_timeout(mock_run, sandbox):
    generator = AgyCliGenerator({"timeout": "20m"})
    cmd = CLICommand(cli="agy", prompt="hello world")
    generator._run_agy_cli(cmd)

    sent_argv = mock_run.call_args[0][0]
    assert sent_argv == [
        generator.agy_bin, "-p", "hello world",
        "--dangerously-skip-permissions", "--output-format", "stream-json",
        "--log-file", generator.cli_log_path, "--print-timeout", "20m",
        "--add-dir", generator.fake_home,
    ]


def test_run_agy_cli_parses_stream_on_nonzero_exit(mock_run, sandbox):
    """A timed-out/errored run exits non-zero but still emits a full stream
    ending in an ERROR result -- its usage tokens and tool calls must be kept,
    not dropped as raw JSONL that parse_response chokes on."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    stream = _stream(
        _init_event("conv-timeout"),
        *_tool_events(1, "call_mcp_tool", _MCP_PARAMS),
        _result_event(
            conversation_id="conv-timeout", status="ERROR", response="",
            usage={"input_tokens": 100, "output_tokens": 20,
                   "thinking_tokens": 5, "total_tokens": 125},
        ),
    )
    mock_run.return_value = MagicMock(
        returncode=1, stdout=stream, stderr="",
    )

    result = generator._run_agy_cli(CLICommand(cli="agy", prompt="hi"))

    envelope = generator.parse_response(result.stdout)
    assert envelope["session_id"] == "conv-timeout"
    tokens = envelope["stats"]["models"][_MODEL_LABEL]["tokens"]
    assert tokens["total"] == 125
    assert generator.extract_tools(result.stdout) == ["cloud-sql__list_instances"]


def _stream(*events) -> str:
    """Serializes stream-json events to the newline-delimited stdout agy emits
    under ``--output-format stream-json``."""
    return "\n".join(json.dumps(e) for e in events)


def _init_event(conversation_id="conv-1"):
    return {"event": "init", "conversation_id": conversation_id, "init": {}}


def _tool_events(step_index, name, parameters, state="DONE",
                 duration_seconds=0.1):
    """An ACTIVE dispatch event followed by its DONE/ERROR terminal event,
    sharing ``step_index`` -- the shape agy emits for one tool call."""
    active = {
        "event": "step_update",
        "step_update": {
            "step_index": step_index, "state": "ACTIVE", "step_type": "tool",
            "tool_name": name,
            "tool_info": {"name": name, "parameters": parameters},
        },
    }
    terminal_info = {"name": name, "parameters": parameters}
    if state == "DONE":
        terminal_info["output"] = "ok"
    else:
        terminal_info["error"] = {"type": "TOOL_ERROR", "message": "boom"}
    terminal = {
        "event": "step_update",
        "step_update": {
            "step_index": step_index, "state": state, "step_type": "tool",
            "tool_name": name, "duration_seconds": duration_seconds,
            "tool_info": terminal_info,
        },
    }
    return [active, terminal]


def _result_event(conversation_id="conv-1", status="SUCCESS", response="done",
                  duration_seconds=1.0, usage=None):
    return {
        "event": "result",
        "result": {
            "conversation_id": conversation_id, "status": status,
            "response": response, "duration_seconds": duration_seconds,
            "num_turns": 1, "usage": usage or {},
        },
    }


# The MCP wrapper shape agy emits in stream-json. Unlike the transcript, the
# args arrive already parsed (ServerName/ToolName are plain strings, Arguments
# is a dict), not JSON-quoted.
_MCP_PARAMS = {
    "Arguments": {"project": "example-project"},
    "ServerName": "cloud-sql",
    "ToolName": "list_instances",
}


def test_parse_stream_json_extracts_tools_and_response(sandbox):
    generator = AgyCliGenerator({})

    stdout = _stream(
        _init_event(),
        *_tool_events(1, "list_dir", {"DirectoryPath": "/tmp"}),
        _result_event(response="I listed two files for you."),
    )

    envelope_json = generator._parse_stream_json(stdout)
    envelope = json.loads(envelope_json)

    assert envelope["session_id"] == "conv-1"
    assert envelope["response"] == "I listed two files for you."
    list_dir = envelope["stats"]["tools"]["byName"]["list_dir"]
    assert list_dir["count"] == 1
    assert list_dir["success"] == 1
    assert envelope["stats"]["tools"]["totalCalls"] == 1
    assert envelope["stats"]["tools"]["totalSuccess"] == 1

    assert generator.extract_tools(envelope_json) == ["list_dir"]


def test_parse_stream_json_skips_non_object_lines(sandbox):
    """A stray scalar/array line parses as valid JSON but is not an event;
    it must be skipped so it can't break parsing of the real events around it."""
    generator = AgyCliGenerator({})
    stdout = "\n".join([
        json.dumps(_init_event()),
        '"a warning string"',
        "[]",
        "42",
        *[json.dumps(e)
          for e in _tool_events(1, "list_dir", {"DirectoryPath": "/tmp"})],
        json.dumps(_result_event(response="done")),
    ])

    envelope = json.loads(generator._parse_stream_json(stdout))

    assert envelope["session_id"] == "conv-1"
    assert envelope["response"] == "done"
    assert envelope["stats"]["tools"]["byName"]["list_dir"]["success"] == 1


def test_parse_stream_json_skips_non_dict_nested_payloads(sandbox):
    """An event can be a dict while its ``result``/``step_update`` payload is a
    non-dict (e.g. ``{"event":"result","result":[]}``). Those payloads reach a
    ``.get()`` call, so they must be type-checked -- otherwise parsing the whole
    stream aborts and drops the valid usage/tool events around them."""
    generator = AgyCliGenerator({})
    stdout = _stream(
        _init_event(),
        {"event": "step_update", "step_update": "a warning"},
        *_tool_events(1, "list_dir", {"DirectoryPath": "/tmp"}),
        {"event": "result", "result": []},
        _result_event(response="done"),
    )

    envelope = json.loads(generator._parse_stream_json(stdout))

    assert envelope["session_id"] == "conv-1"
    assert envelope["response"] == "done"
    assert envelope["stats"]["tools"]["byName"]["list_dir"]["success"] == 1


def test_parse_stream_json_no_events_returns_fallback(sandbox):
    generator = AgyCliGenerator({})
    envelope = json.loads(
        generator._parse_stream_json("", fallback_response="raw stdout text")
    )
    assert envelope["response"] == "raw stdout text"
    assert envelope["session_id"] == ""


def test_parse_stream_json_missing_result_uses_fallback_response(sandbox):
    """A truncated stream with tool events but no ``result`` event still
    surfaces tool stats and falls back to the raw response."""
    generator = AgyCliGenerator({})
    stdout = _stream(
        _init_event("conv-x"),
        *_tool_events(1, "view_file", {"AbsolutePath": "/x"}),
    )
    envelope = json.loads(
        generator._parse_stream_json(stdout, fallback_response="partial")
    )
    assert envelope["session_id"] == "conv-x"
    assert envelope["response"] == "partial"
    assert envelope["stats"]["tools"]["byName"]["view_file"]["success"] == 1


def test_parse_stream_json_tokens_from_usage(mock_run, sandbox):
    """Real token counts flow from the result event's ``usage`` block into the
    models bucket (input mirrors prompt, output mirrors candidates)."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    stdout = _stream(
        _init_event(),
        _result_event(usage={
            "input_tokens": 100, "output_tokens": 20,
            "thinking_tokens": 5, "total_tokens": 125,
        }),
    )
    envelope = json.loads(generator._parse_stream_json(stdout))
    tokens = envelope["stats"]["models"][_MODEL_LABEL]["tokens"]
    assert tokens == {
        "input": 100, "prompt": 100, "candidates": 20,
        "total": 125, "cached": 0, "thoughts": 5, "tool": 0,
    }


def test_parse_stream_json_success_status_reports_no_error(mock_run, sandbox):
    """A SUCCESS result keeps totalErrors at 0 in both api and roles.main."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    stdout = _stream(_init_event(), _result_event(status="SUCCESS"))
    model = json.loads(
        generator._parse_stream_json(stdout)
    )["stats"]["models"][_MODEL_LABEL]
    assert model["api"]["totalErrors"] == 0
    assert model["roles"]["main"]["totalErrors"] == 0


def test_parse_stream_json_error_status_reports_error(mock_run, sandbox):
    """A non-SUCCESS result (e.g. a timed-out/failed run) counts as one model
    error in both api and roles.main, while stats are still retained."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    stdout = _stream(_init_event(), _result_event(status="ERROR"))
    model = json.loads(
        generator._parse_stream_json(stdout)
    )["stats"]["models"][_MODEL_LABEL]
    assert model["api"]["totalErrors"] == 1
    assert model["roles"]["main"]["totalErrors"] == 1


def test_parse_stream_json_missing_status_reports_no_error(mock_run, sandbox):
    """A partial stream with no result status is not misreported as a failure."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    stdout = _stream(
        _init_event(),
        *_tool_events(1, "view_file", {"AbsolutePath": "/x"}),
    )
    model = json.loads(
        generator._parse_stream_json(stdout)
    )["stats"]["models"][_MODEL_LABEL]
    assert model["api"]["totalErrors"] == 0
    assert model["roles"]["main"]["totalErrors"] == 0


def test_parse_stream_json_mcp_call_is_canonicalized_and_succeeds(sandbox):
    """A ``call_mcp_tool`` wrapper whose terminal state is DONE is
    canonicalized to ``<server>__<tool>``, its args are unwrapped, and it
    counts as a success."""
    generator = AgyCliGenerator({})
    stdout = _stream(
        _init_event(),
        *_tool_events(1, "call_mcp_tool", _MCP_PARAMS, state="DONE"),
        _result_event(),
    )

    envelope = json.loads(generator._parse_stream_json(stdout))
    by_name = envelope["stats"]["tools"]["byName"]

    assert "cloud-sql__list_instances" in by_name
    assert "call_mcp_tool" not in by_name
    slot = by_name["cloud-sql__list_instances"]
    assert slot["count"] == 1
    assert slot["success"] == 1
    assert slot["fail"] == 0
    assert slot["parameters"] == [{"project": "example-project"}]


def test_parse_stream_json_mcp_call_error_is_failed(sandbox):
    """A ``call_mcp_tool`` whose terminal state is ERROR is not credited as a
    success -- the state is authoritative, no result-type heuristic needed."""
    generator = AgyCliGenerator({})
    stdout = _stream(
        _init_event(),
        *_tool_events(1, "call_mcp_tool", _MCP_PARAMS, state="ERROR"),
        _result_event(status="ERROR", response=""),
    )

    envelope = json.loads(generator._parse_stream_json(stdout))
    slot = envelope["stats"]["tools"]["byName"]["cloud-sql__list_instances"]
    assert slot["count"] == 1
    assert slot["success"] == 0
    assert slot["fail"] == 1
    assert envelope["stats"]["tools"]["totalSuccess"] == 0


def test_parse_stream_json_tool_without_terminal_is_failed(sandbox):
    """A tool that only ever reaches ACTIVE (no DONE/ERROR) counts as a
    failure, not a neutral entry."""
    generator = AgyCliGenerator({})
    active_only = {
        "event": "step_update",
        "step_update": {
            "step_index": 1, "state": "ACTIVE", "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"name": "run_command",
                          "parameters": {"CommandLine": "ls"}},
        },
    }
    stdout = _stream(_init_event(), active_only, _result_event())

    envelope = json.loads(generator._parse_stream_json(stdout))
    slot = envelope["stats"]["tools"]["byName"]["run_command"]
    assert slot["count"] == 1
    assert slot["success"] == 0
    assert slot["fail"] == 1


def test_parse_stream_json_multiple_tools_aggregate(sandbox):
    """Native and MCP calls each pair to their own terminal state by
    step_index, and durations/totals aggregate."""
    generator = AgyCliGenerator({})
    stdout = _stream(
        _init_event(),
        *_tool_events(1, "view_file", {"AbsolutePath": "/x"},
                      state="DONE", duration_seconds=0.2),
        *_tool_events(2, "call_mcp_tool", _MCP_PARAMS,
                      state="DONE", duration_seconds=0.5),
        _result_event(),
    )

    envelope = json.loads(generator._parse_stream_json(stdout))
    tools = envelope["stats"]["tools"]
    assert tools["byName"]["view_file"]["success"] == 1
    assert tools["byName"]["cloud-sql__list_instances"]["success"] == 1
    assert tools["totalCalls"] == 2
    assert tools["totalSuccess"] == 2
    assert tools["totalDurationMs"] == 700


def _install_skills(generator, plugin, *names):
    """Lays out what a plugin install leaves in the sandbox."""
    root = os.path.join(generator.config_dir, "plugins", plugin, "skills")
    for name in names:
        skill_dir = os.path.join(root, name)
        os.makedirs(skill_dir, exist_ok=True)
        with open(os.path.join(skill_dir, "SKILL.md"), "w") as f:
            f.write("---\nname: %s\n---\n" % name)
    return root


def test_extract_skills_counts_skill_md_read_and_script_run(sandbox):
    """agy activates a skill by reading its SKILL.md, and later turns re-run
    its scripts without reading it again. Both count."""
    generator = AgyCliGenerator({})
    root = _install_skills(generator, "cloud-sql-postgresql",
                           "postgres-admin", "postgres-data")
    script = os.path.join(root, "postgres-data", "scripts", "list_tables.js")

    stdout = generator._parse_stream_json(_stream(
        _init_event(),
        *_tool_events(1, "view_file", {
            "AbsolutePath": os.path.join(root, "postgres-admin", "SKILL.md"),
        }),
        *_tool_events(2, "run_command", {
            "CommandLine": "node %s '{}'" % script,
        }),
        _result_event(),
    ))

    assert sorted(generator.extract_skills(stdout)) == [
        "postgres-admin", "postgres-data",
    ]


def test_extract_skills_ignores_non_skill_paths(sandbox):
    """An uninstalled skill, and a listing of the skills root, are not
    activations."""
    generator = AgyCliGenerator({})
    root = _install_skills(generator, "cloud-sql-postgresql", "postgres-admin")

    stdout = generator._parse_stream_json(_stream(
        _init_event(),
        *_tool_events(1, "view_file",
                      {"AbsolutePath": "/repo/skills/some-dir/README.md"}),
        *_tool_events(2, "list_dir", {"DirectoryPath": root}),
        _result_event(),
    ))

    assert generator.extract_skills(stdout) == []


def _write_probe_log(app_data_dir, log_name, content):
    log_dir = os.path.join(app_data_dir, "log")
    os.makedirs(log_dir, exist_ok=True)
    path = os.path.join(log_dir, log_name)
    with open(path, "w") as f:
        f.write(content)
    return path


def _write_mcp_schemas(app_data_dir, server, tools):
    """Simulate agy's attach-time tool-schema cache:
    ``<appDataDir>/mcp/<server>/<tool>.json`` (one file per discovered tool).
    """
    server_dir = os.path.join(app_data_dir, "mcp", server)
    os.makedirs(server_dir, exist_ok=True)
    for tool in tools:
        with open(os.path.join(server_dir, f"{tool}.json"), "w") as f:
            f.write('{"name": "%s"}' % tool)
    return server_dir


def _write_mcp_raw_file(app_data_dir, server, filename, content):
    """Write an arbitrary file into ``<appDataDir>/mcp/<server>/`` to
    simulate a sidecar/junk file alongside (or instead of) real tool schemas.
    """
    server_dir = os.path.join(app_data_dir, "mcp", server)
    os.makedirs(server_dir, exist_ok=True)
    path = os.path.join(server_dir, filename)
    with open(path, "w") as f:
        f.write(content)
    return path


def _local_app_data_dir():
    # Mirrors AgyCliGenerator's local-run sandbox (.venv/fake_home_agy,
    # resolved against cwd). The MCP probe fires inside __init__ -- before a
    # generator instance exists -- so verify-MCP tests can't read the path off
    # the generator and recompute it here. Lands inside the per-test tmp dir
    # only because the `sandbox` fixture chdirs there; keep in sync with
    # AgyCliGenerator.fake_home.
    return os.path.join(
        os.path.abspath(os.path.join(".venv", "fake_home_agy")),
        APP_DATA_SUBPATH,
    )


@pytest.mark.real_agy_probe
def test_verify_runtime_raises_when_no_tools_attach(mock_run, sandbox):
    """A server that attaches zero tools (the silent failure mode caused
    by a wrong URL field) must raise RuntimeError so the eval doesn't
    degrade to gcloud shell-outs. The probe writes no schema files."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        # Probe runs but discovers no tools -> no schema dir written.
        _write_probe_log(_local_app_data_dir(), "cli-probe.log", "I startup\n")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="attached no tools"):
        AgyCliGenerator(config)


@pytest.mark.real_agy_probe
def test_verify_runtime_includes_fatal_markers_in_error(mock_run, sandbox):
    """When attach fails AND the probe log has a fatal marker, the marker
    is surfaced in the error for diagnosis."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        _write_probe_log(
            _local_app_data_dir(), "cli-probe.log",
            "W0527 09:47:04 server_oauth.go:99] "
            "Account ineligible: not eligible for Antigravity.\n",
        )
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="Account ineligible"):
        AgyCliGenerator(config)


@pytest.mark.real_agy_probe
def test_verify_runtime_includes_probe_output_in_error(mock_run, sandbox):
    """A probe that dies before writing a scannable log leaves its exit code
    and stderr as the only evidence, so both must reach the error."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        return MagicMock(
            returncode=7, stdout="", stderr="no CLI auth token source",
        )

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError) as excinfo:
        AgyCliGenerator(config)
    msg = str(excinfo.value)
    assert "Probe exit code: 7" in msg
    assert "no CLI auth token source" in msg
    assert "Probe STDOUT:\n  (empty)" in msg


@pytest.mark.real_agy_probe
def test_verify_runtime_raises_on_invalid_model(mock_run, sandbox):
    """agy populates the tool-schema cache before it resolves ``--model``, so
    an unrecognized model attaches tools normally and only then fails every
    turn with an empty response. Verification must reject it rather than let
    the run score a configuration error as poor model behaviour."""
    config = {
        "model": "gemini-9.9-nonexistent",
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        _write_mcp_schemas(
            _local_app_data_dir(), "cloud-sql", ["list_instances"],
        )
        _write_probe_log(
            _local_app_data_dir(), "cli-probe.log",
            'E0805 15:58:17 printmode.go:224] Print mode: invalid model '
            'selection (--model "gemini-9.9-nonexistent" --effort ""): model '
            'gemini-9.9-nonexistent is not recognized as a known model or '
            'custom model in settings\n',
        )
        return MagicMock(returncode=1, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="gemini-9.9-nonexistent"):
        AgyCliGenerator(config)


@pytest.mark.real_agy_probe
def test_verify_runtime_passes_when_tools_attach(mock_run, sandbox):
    """When the probe populates the tool-schema cache, setup completes."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        _write_mcp_schemas(
            _local_app_data_dir(), "cloud-sql",
            ["list_instances", "get_instance", "create_instance"],
        )
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    gen = AgyCliGenerator(config)

    assert gen.name == "agy_cli"


@pytest.mark.real_agy_probe
def test_verify_runtime_ignores_non_schema_json(mock_run, sandbox):
    """A ``*.json`` that isn't a tool schema (sidecar file, junk, or a
    non-object) must not be counted as a discovered tool -- otherwise a
    silent attach failure that happens to leave stray JSON behind would
    falsely pass verification."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        app = _local_app_data_dir()
        # A sidecar object without a name, a JSON array, and invalid JSON --
        # none of which is a tool schema.
        _write_mcp_raw_file(app, "cloud-sql", "metadata.json", '{"foo": 1}')
        _write_mcp_raw_file(app, "cloud-sql", "list.json", "[1, 2, 3]")
        _write_mcp_raw_file(app, "cloud-sql", "broken.json", "{not json")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="attached no tools"):
        AgyCliGenerator(config)


@pytest.mark.real_agy_probe
def test_verify_runtime_counts_only_valid_schemas(mock_run, sandbox):
    """A real tool schema sitting next to junk still passes, and only the
    valid schema is counted as a discovered tool."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        app = _local_app_data_dir()
        _write_mcp_schemas(app, "cloud-sql", ["list_instances"])
        _write_mcp_raw_file(app, "cloud-sql", "metadata.json", '{"foo": 1}')
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    gen = AgyCliGenerator(config)

    assert gen.name == "agy_cli"


@pytest.mark.real_agy_probe
def test_verify_runtime_clears_stale_schema_cache(mock_run, sandbox):
    """A stale schema dir from a previous run must not cause a false pass:
    if this run's probe writes nothing, verification must still fail."""
    # Pre-seed a stale cache before the generator runs.
    _write_mcp_schemas(_local_app_data_dir(), "cloud-sql", ["old_tool"])

    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        # Probe attaches nothing this run.
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="attached no tools"):
        AgyCliGenerator(config)


@pytest.mark.real_agy_probe
def test_verify_runtime_runs_for_skills_only_config(mock_run, sandbox):
    """With no MCP servers and no model, the probe still runs, so an auth
    failure surfaces at setup instead of on every turn."""
    AgyCliGenerator({"setup": {"skills": []}})

    probes = [
        c for c in mock_run.call_args_list
        if c.args and list(c.args[0][1:3]) == ["-p", "ping"]
    ]
    assert len(probes) == 1


def _invalid_model_probe(cmd, *args, **kwargs):
    _write_probe_log(
        _local_app_data_dir(), "cli-probe.log",
        'E0805 15:58:17 printmode.go:224] Print mode: invalid model '
        'selection (--model "gemini-9.9-nonexistent" --effort ""): model '
        'gemini-9.9-nonexistent is not recognized as a known model or '
        'custom model in settings\n',
    )
    return MagicMock(returncode=1, stdout="", stderr="")


@pytest.mark.real_agy_probe
def test_invalid_model_rejected_on_skills_only_config(mock_run, sandbox):
    """The model check must not ride on MCP configuration: a skills-only run
    hits the same empty-response failure and has no server to trigger it."""
    mock_run.side_effect = _invalid_model_probe
    with pytest.raises(RuntimeError, match="gemini-9.9-nonexistent"):
        AgyCliGenerator({
            "model": "gemini-9.9-nonexistent",
            "setup": {"skills": []},
        })


@pytest.mark.real_agy_probe
def test_invalid_model_rejected_without_setup_block(mock_run, sandbox):
    """A config with no ``setup:`` at all skips _setup_tools entirely, so the
    probe has to be driven from the model alone."""
    mock_run.side_effect = _invalid_model_probe
    with pytest.raises(RuntimeError, match="gemini-9.9-nonexistent"):
        AgyCliGenerator({"model": "gemini-9.9-nonexistent"})


@pytest.mark.real_agy_probe
def test_verify_runtime_unreadable_probe_log_does_not_mask_failure(
    mock_run, sandbox,
):
    """If the probe log can't be read during fatal-marker enrichment, the
    OSError is swallowed and the authoritative no-tools check still fires --
    an unreadable log must never turn a real attach failure into a pass."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {"serverUrl": "https://example.com/mcp"},
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        # Emit the probe "log" as a *directory* so the marker-scan open()
        # raises IsADirectoryError (an OSError). No schema files are written,
        # so the attach check must still fail.
        log_dir = os.path.join(_local_app_data_dir(), "log")
        os.makedirs(os.path.join(log_dir, "cli-probe.log"), exist_ok=True)
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="attached no tools"):
        AgyCliGenerator(config)


_ADC_FAILURE_LINE = (
    'W0926 17:14:14.796747 1 adc_auth.go:49] adcAuth: failed to get token '
    'from token source: oauth2: "invalid_grant" "Bad Request"'
)


@pytest.mark.real_agy_probe
def test_verify_runtime_raises_auth_error_with_adc_log_lines(
    mock_run, sandbox,
):
    """agy prints the same generic stderr line for every ADC failure. The
    error must carry the adcAuth log lines, which hold the cause, and list
    each line once."""
    def fake_run(cmd, *args, **kwargs):
        _write_probe_log(
            _local_app_data_dir(), "cli-probe.log",
            f"{_ADC_FAILURE_LINE}\n"
            f"{_ADC_FAILURE_LINE.replace('14.796747', '14.820747')}\n",
        )
        return MagicMock(
            returncode=1, stdout="",
            stderr="Error: authentication required. Run 'agy' to log in.",
        )

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError) as excinfo:
        AgyCliGenerator({"setup": {"skills": []}})
    msg = str(excinfo.value)
    assert "agy failed to authenticate with ADC" in msg
    assert "ADC in use:" in msg
    assert msg.count("invalid_grant") == 1


@pytest.mark.real_agy_probe
def test_verify_runtime_raises_auth_error_from_log_alone(mock_run, sandbox):
    """adcAuth failures with no success line fail the probe even if the
    stderr wording changes."""
    def fake_run(cmd, *args, **kwargs):
        _write_probe_log(
            _local_app_data_dir(), "cli-probe.log", f"{_ADC_FAILURE_LINE}\n",
        )
        return MagicMock(returncode=1, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="failed to authenticate"):
        AgyCliGenerator({})


@pytest.mark.real_agy_probe
def test_verify_runtime_passes_after_transient_auth_failure(mock_run, sandbox):
    """A failed token fetch followed by a successful one is not an auth
    failure."""
    def fake_run(cmd, *args, **kwargs):
        _write_probe_log(
            _local_app_data_dir(), "cli-probe.log",
            f"{_ADC_FAILURE_LINE}\n"
            "I0926 17:14:15 1 adc_auth.go:73] adcAuth: authenticated "
            "successfully with quota project p, token is non-empty: true\n",
        )
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    AgyCliGenerator({})


def test_resolve_agy_version_reports_binary_version(mock_run, sandbox):
    generator = AgyCliGenerator({})
    mock_run.return_value = MagicMock(returncode=0, stdout="1.2.3\n", stderr="")

    assert _REAL_RESOLVE_AGY_VERSION(generator) == "agy@1.2.3"
    assert list(mock_run.call_args.args[0]) == [generator.agy_bin, "--version"]


@pytest.mark.parametrize("result", [
    MagicMock(returncode=0, stdout="", stderr=""),
    MagicMock(returncode=1, stdout="1.2.3", stderr="boom"),
    FileNotFoundError("agy"),
])
def test_resolve_agy_version_falls_back_to_bare_name(
    mock_run, sandbox, result,
):
    generator = AgyCliGenerator({})
    if isinstance(result, Exception):
        mock_run.side_effect = result
    else:
        mock_run.return_value = result

    assert _REAL_RESOLVE_AGY_VERSION(generator) == "agy"


def test_translate_mcp_config_maps_httpurl_to_serverurl():
    """The gemini-style ``httpUrl`` alias is rewritten to agy's ``serverUrl``
    (left untranslated, agy ignores it and attaches a transportless server
    with zero tools)."""
    generator = object.__new__(AgyCliGenerator)
    generator.env = {}
    out = generator._translate_mcp_config("test", {"httpUrl": "https://x/mcp"})

    assert out == {"serverUrl": "https://x/mcp"}


def test_translate_mcp_config_does_not_clobber_existing_serverurl():
    """When ``serverUrl`` is already present, the canonical value wins and
    the ``httpUrl`` alias is not mapped over it."""
    generator = object.__new__(AgyCliGenerator)
    generator.env = {}
    out = generator._translate_mcp_config(
        "test",
        {"httpUrl": "https://alias/mcp", "serverUrl": "https://canonical/mcp"},
    )

    assert out["serverUrl"] == "https://canonical/mcp"


def test_translate_mcp_config_passes_native_fields_through_unchanged():
    """stdio fields and other native agy schema keys pass through verbatim --
    no Bearer-token injection or field rewriting when no custom oauth.scopes
    are configured."""
    generator = object.__new__(AgyCliGenerator)
    generator.env = {}
    cfg = {
        "command": "npx",
        "args": ["-y", "server"],
        "env": {"K": "V"},
        "authProviderType": "google_credentials",
        "oauth": {"clientId": "my-client"},
        "headers": {"X": "Y"},
    }

    assert generator._translate_mcp_config("test", dict(cfg)) == cfg


def _bare_generator():
    generator = object.__new__(AgyCliGenerator)
    generator.env = {}
    generator._scoped_mcp_servers = {}
    generator._scoped_token_cache = {}
    generator._mcp_config_stat = None
    generator._mcp_config_lock = threading.Lock()
    return generator


def test_translate_mcp_config_forwards_oauth_scopes():
    """Because agy ignores oauth.scopes and hardcodes the cloud-platform scope
    for google_credentials, _translate_mcp_config mints a scoped Bearer token
    via gcloud and injects it into headers.Authorization."""
    generator = _bare_generator()

    mcp_config = {
        "httpUrl": "https://colaboratory.googleapis.com/mcp",
        "authProviderType": "google_credentials",
        "oauth": {
            "scopes": [
                "https://www.googleapis.com/auth/cloud-platform",
                "https://www.googleapis.com/auth/colaboratory",
            ]
        },
        "headers": {
            "X-Goog-User-Project": "my-project"
        },
    }

    with patch.object(
        generator, "_fetch_gcloud_access_token", return_value="fake_scoped_token"
    ) as mock_fetch:
        translated = generator._translate_mcp_config("colab-mcp", mcp_config)

        assert "oauth" not in translated
        assert translated["authProviderType"] == "google_credentials"
        assert translated["serverUrl"] == "https://colaboratory.googleapis.com/mcp"
        assert translated["headers"]["Authorization"] == "Bearer fake_scoped_token"
        assert translated["headers"]["X-Goog-User-Project"] == "my-project"
        assert generator._scoped_mcp_servers["colab-mcp"] == [
            "https://www.googleapis.com/auth/cloud-platform",
            "https://www.googleapis.com/auth/colaboratory",
        ]

        mock_fetch.assert_called_once_with(
            scopes=[
                "https://www.googleapis.com/auth/cloud-platform",
                "https://www.googleapis.com/auth/colaboratory",
            ]
        )


def test_translate_mcp_config_skips_token_fetch_for_cloud_platform_only():
    """Servers requesting only cloud-platform use agy's native ADC without
    spawning gcloud."""
    generator = _bare_generator()

    mcp_config = {
        "httpUrl": "https://bigquery.googleapis.com/mcp",
        "authProviderType": "google_credentials",
        "oauth": {
            "scopes": [
                "https://www.googleapis.com/auth/cloud-platform",
            ]
        },
    }

    with patch.object(generator, "_fetch_gcloud_access_token") as mock_fetch:
        translated = generator._translate_mcp_config("bq-mcp", mcp_config)

        mock_fetch.assert_not_called()
        assert "oauth" not in translated
        assert "Authorization" not in translated.get("headers", {})
        assert generator._scoped_mcp_servers == {}


def test_translate_mcp_config_preserves_oauth_scopes_for_non_google_auth():
    """Non-google_credentials servers keep oauth.scopes intact for agy."""
    generator = _bare_generator()

    mcp_config = {
        "httpUrl": "https://example.com/mcp",
        "authProviderType": "dynamic_discovery",
        "oauth": {"scopes": ["read:issues"]},
    }

    with patch.object(generator, "_fetch_gcloud_access_token") as mock_fetch:
        translated = generator._translate_mcp_config("ext-mcp", mcp_config)

        mock_fetch.assert_not_called()
        assert translated["oauth"] == {"scopes": ["read:issues"]}
        assert "Authorization" not in translated.get("headers", {})
        assert generator._scoped_mcp_servers == {}


def test_fetch_gcloud_access_token_passes_scopes():
    generator = _bare_generator()

    scopes = [
        "https://www.googleapis.com/auth/cloud-platform",
        "https://www.googleapis.com/auth/colaboratory",
    ]

    with patch("generators.models.agy_cli.subprocess.run") as mock_run:
        mock_proc = MagicMock()
        mock_proc.stdout = "scoped_token_xyz\n"
        mock_run.return_value = mock_proc

        token = generator._fetch_gcloud_access_token(scopes=scopes)

        assert token == "scoped_token_xyz"
        mock_run.assert_called_once()
        first_call_cmd = mock_run.call_args_list[0][0][0]
        assert first_call_cmd == [
            "gcloud",
            "auth",
            "application-default",
            "print-access-token",
            "--scopes=https://www.googleapis.com/auth/cloud-platform,https://www.googleapis.com/auth/colaboratory",
        ]


def test_fetch_gcloud_access_token_honors_adc_env(monkeypatch):
    generator = _bare_generator()
    generator.env = {
        "GOOGLE_APPLICATION_CREDENTIALS": "/tmp_sessions/impersonated_adc.json",
    }

    monkeypatch.setattr(
        "generators.models.agy_cli.os.path.exists",
        lambda p: p == "/tmp_sessions/impersonated_adc.json",
    )

    with patch("generators.models.agy_cli.subprocess.run") as mock_run:
        mock_proc = MagicMock()
        mock_proc.stdout = "adc_scoped_token\n"
        mock_run.return_value = mock_proc

        token = generator._fetch_gcloud_access_token(
            scopes=["https://www.googleapis.com/auth/colaboratory"]
        )

        assert token == "adc_scoped_token"
        called_env = mock_run.call_args_list[0].kwargs["env"]
        assert (
            called_env["GOOGLE_APPLICATION_CREDENTIALS"]
            == "/tmp_sessions/impersonated_adc.json"
        )


def test_fetch_gcloud_access_token_no_unscoped_fallback_and_logs_stderr(caplog):
    generator = _bare_generator()

    err = subprocess.CalledProcessError(
        returncode=1,
        cmd=["gcloud"],
        stderr="ERROR: permission denied",
    )
    with patch("generators.models.agy_cli.subprocess.run", side_effect=err) as mock_run:
        with caplog.at_level(logging.WARNING):
            token = generator._fetch_gcloud_access_token(
                scopes=["https://www.googleapis.com/auth/colaboratory"]
            )

        assert token == ""
        mock_run.assert_called_once()
        assert "permission denied" in caplog.text


def test_fetch_gcloud_access_token_timeout_returns_empty_and_logs(caplog):
    generator = _bare_generator()

    err = subprocess.TimeoutExpired(
        cmd=["gcloud"],
        timeout=agy_cli._GCLOUD_TOKEN_TIMEOUT_S,
    )
    with patch("generators.models.agy_cli.subprocess.run", side_effect=err) as mock_run:
        with caplog.at_level(logging.WARNING):
            token = generator._fetch_gcloud_access_token(
                scopes=["https://www.googleapis.com/auth/colaboratory"]
            )

        assert token == ""
        mock_run.assert_called_once()
        assert mock_run.call_args.kwargs["stdin"] is subprocess.DEVNULL
        assert mock_run.call_args.kwargs["timeout"] == agy_cli._GCLOUD_TOKEN_TIMEOUT_S
        assert "timed out" in caplog.text


def test_run_agy_cli_refreshes_scoped_mcp_token(mock_run, sandbox):
    generator = AgyCliGenerator({})
    generator._scoped_mcp_servers = {
        "colab-mcp": ["https://www.googleapis.com/auth/colaboratory"]
    }
    initial_cfg = {
        "mcpServers": {
            "colab-mcp": {
                "serverUrl": "https://colaboratory.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "headers": {
                    "Authorization": "Bearer old_token",
                    "X-Goog-User-Project": "my-project",
                },
            }
        }
    }
    with open(generator.mcp_config_path, "w") as f:
        json.dump(initial_cfg, f)

    with patch.object(
        generator, "_fetch_gcloud_access_token", return_value="refreshed_token"
    ) as mock_fetch:
        generator._run_agy_cli(CLICommand(generator.agy_bin, "hi"))

        mock_fetch.assert_called_once_with(
            scopes=["https://www.googleapis.com/auth/colaboratory"]
        )

        # Second turn within refresh window reuses cached token without calling gcloud.
        generator._run_agy_cli(CLICommand(generator.agy_bin, "hi again"))
        mock_fetch.assert_called_once()

    with open(generator.mcp_config_path, "r") as f:
        updated_cfg = json.load(f)
    assert (
        updated_cfg["mcpServers"]["colab-mcp"]["headers"]["Authorization"]
        == "Bearer refreshed_token"
    )
    assert (
        updated_cfg["mcpServers"]["colab-mcp"]["headers"]["X-Goog-User-Project"]
        == "my-project"
    )


def test_refresh_scoped_mcp_tokens_re_mints_after_expiry_atomically(sandbox, monkeypatch):
    generator = AgyCliGenerator({})
    scopes = ["https://www.googleapis.com/auth/colaboratory"]
    generator._scoped_mcp_servers = {"colab-mcp": scopes}
    generator._scoped_token_cache = {tuple(scopes): ("stale_token", 100.0)}
    initial_cfg = {
        "mcpServers": {
            "colab-mcp": {
                "serverUrl": "https://colaboratory.googleapis.com/mcp",
                "authProviderType": "google_credentials",
                "headers": {"Authorization": "Bearer stale_token"},
            }
        }
    }
    with open(generator.mcp_config_path, "w") as f:
        json.dump(initial_cfg, f)

    monkeypatch.setattr(
        "generators.models.agy_cli.time.monotonic",
        lambda: 100.0 + agy_cli._SCOPED_TOKEN_REFRESH_INTERVAL_S + 1.0,
    )

    with patch.object(
        generator, "_fetch_gcloud_access_token", return_value="fresh_token"
    ) as mock_fetch, patch(
        "generators.models.agy_cli.os.replace", wraps=os.replace
    ) as mock_replace:
        generator._refresh_scoped_mcp_tokens()

        mock_fetch.assert_called_once_with(scopes=scopes)
        mock_replace.assert_called_once()
        assert mock_replace.call_args[0][1] == os.path.basename(
            generator.mcp_config_path
        )
        assert mock_replace.call_args.kwargs["src_dir_fd"] is not None
        assert (
            mock_replace.call_args.kwargs["src_dir_fd"]
            == mock_replace.call_args.kwargs["dst_dir_fd"]
        )

    with open(generator.mcp_config_path, "r") as f:
        updated_cfg = json.load(f)
    assert (
        updated_cfg["mcpServers"]["colab-mcp"]["headers"]["Authorization"]
        == "Bearer fresh_token"
    )


def test_refresh_scoped_mcp_tokens_reapplies_cached_token_after_file_revert(
    sandbox, monkeypatch
):
    """If mcp_config.json on disk is reverted (e.g. by TrialSnapshot.restore
    between trials) while the in-memory token cache is still fresh, the cached
    token is written back without invoking gcloud."""
    now = [100.0]
    monkeypatch.setattr(
        "generators.models.agy_cli.time.monotonic", lambda: now[0]
    )

    scopes = ["https://www.googleapis.com/auth/colaboratory"]
    mcp_servers = {
        "colab-mcp": {
            "httpUrl": "https://colaboratory.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {"scopes": scopes},
        }
    }

    with patch.object(
        AgyCliGenerator,
        "_fetch_gcloud_access_token",
        side_effect=["initial_token", "refreshed_token"],
    ) as mock_fetch:
        generator = AgyCliGenerator({"setup": {"mcp_servers": mcp_servers}})
        assert mock_fetch.call_count == 1

        # Save initial mcp_config.json (as TrialSnapshot.save() does).
        with open(generator.mcp_config_path, "r") as f:
            initial_snapshot = f.read()
        assert json.loads(initial_snapshot)["mcpServers"]["colab-mcp"][
            "headers"
        ]["Authorization"] == "Bearer initial_token"

        # Pass the 50-minute refresh threshold -> mints refreshed_token.
        now[0] = 100.0 + agy_cli._SCOPED_TOKEN_REFRESH_INTERVAL_S + 1.0
        generator._refresh_scoped_mcp_tokens()
        assert mock_fetch.call_count == 2
        with open(generator.mcp_config_path, "r") as f:
            assert (
                json.load(f)["mcpServers"]["colab-mcp"]["headers"][
                    "Authorization"
                ]
                == "Bearer refreshed_token"
            )

        # Simulate TrialSnapshot.restore() replacing mcp_config.json with the
        # expired initial snapshot while the refreshed token is still cached.
        now[0] += 600.0
        os.unlink(generator.mcp_config_path)
        with open(generator.mcp_config_path, "w") as f:
            f.write(initial_snapshot)

        with patch(
            "generators.models.agy_cli.os.replace", wraps=os.replace
        ) as mock_replace:
            generator._refresh_scoped_mcp_tokens()

            # Cached token was re-applied without calling gcloud again.
            assert mock_fetch.call_count == 2
            mock_replace.assert_called_once()

            # Subsequent call with unchanged file is a no-op.
            generator._refresh_scoped_mcp_tokens()
            assert mock_fetch.call_count == 2
            mock_replace.assert_called_once()

    with open(generator.mcp_config_path, "r") as f:
        updated_cfg = json.load(f)
    assert (
        updated_cfg["mcpServers"]["colab-mcp"]["headers"]["Authorization"]
        == "Bearer refreshed_token"
    )


def test_refresh_scoped_mcp_tokens_reapplies_cached_token_when_header_dropped(
    sandbox, monkeypatch
):
    """If the initial token fetch failed during __init__, succeeded on a later
    turn, and TrialSnapshot.restore() strips Authorization back out, the cached
    token is restored without calling gcloud again."""
    now = [100.0]
    monkeypatch.setattr(
        "generators.models.agy_cli.time.monotonic", lambda: now[0]
    )

    scopes = ["https://www.googleapis.com/auth/colaboratory"]
    mcp_servers = {
        "colab-mcp": {
            "httpUrl": "https://colaboratory.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {"scopes": scopes},
        }
    }

    with patch.object(
        AgyCliGenerator,
        "_fetch_gcloud_access_token",
        side_effect=["", "recovered_token"],
    ) as mock_fetch:
        generator = AgyCliGenerator({"setup": {"mcp_servers": mcp_servers}})
        with open(generator.mcp_config_path, "r") as f:
            initial_snapshot = f.read()
        assert "headers" not in json.loads(initial_snapshot)["mcpServers"]["colab-mcp"]

        # First turn fetches and caches recovered_token.
        generator._refresh_scoped_mcp_tokens()
        assert mock_fetch.call_count == 2

        # Snapshot restore removes Authorization header while cache is fresh.
        os.unlink(generator.mcp_config_path)
        with open(generator.mcp_config_path, "w") as f:
            f.write(initial_snapshot)

        generator._refresh_scoped_mcp_tokens()
        assert mock_fetch.call_count == 2

    with open(generator.mcp_config_path, "r") as f:
        updated_cfg = json.load(f)
    assert (
        updated_cfg["mcpServers"]["colab-mcp"]["headers"]["Authorization"]
        == "Bearer recovered_token"
    )


def test_setup_mcp_servers_writes_owner_only_mode(sandbox):
    """mcp_config.json holds live Bearer tokens and must be 0600 immediately
    after setup, even when overwriting a permissive pre-existing file."""
    generator = AgyCliGenerator({})
    with open(generator.mcp_config_path, "w") as f:
        json.dump({"mcpServers": {}}, f)
    os.chmod(generator.mcp_config_path, 0o644)

    scopes = ["https://www.googleapis.com/auth/colaboratory"]
    mcp_servers = {
        "colab-mcp": {
            "httpUrl": "https://colaboratory.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {"scopes": scopes},
        }
    }
    with patch.object(
        generator, "_fetch_gcloud_access_token", return_value="secret_token"
    ):
        generator._setup_mcp_servers(mcp_servers)

    mode = stat.S_IMODE(os.stat(generator.mcp_config_path).st_mode)
    assert mode == 0o600


@pytest.mark.parametrize("link_target", ["dot_gemini", "config_dir", "config_file"])
def test_setup_mcp_servers_rejects_symlinks(sandbox, tmp_path, link_target):
    """_setup_mcp_servers refuses to follow symlinks anywhere under fake_home."""
    generator = AgyCliGenerator({})
    outside_dir = tmp_path / "outside"
    outside_dir.mkdir()
    outside_file = outside_dir / "target.json"
    outside_file.write_text('{"sentinel": true}')

    dot_gemini = os.path.join(generator.fake_home, ".gemini")
    if link_target == "dot_gemini":
        shutil.rmtree(dot_gemini)
        os.symlink(str(outside_dir), dot_gemini)
    elif link_target == "config_dir":
        shutil.rmtree(generator.config_dir)
        os.symlink(str(outside_dir), generator.config_dir)
    else:
        os.symlink(str(outside_file), generator.mcp_config_path)

    with pytest.raises(OSError):
        generator._setup_mcp_servers(
            {"srv": {"httpUrl": "https://example.com/mcp"}}
        )

    assert outside_file.read_text() == '{"sentinel": true}'
    assert not (outside_dir / "mcp_config.json").exists()


def test_write_mcp_config_atomically_rejects_target_symlink(sandbox, tmp_path):
    """_write_mcp_config_atomically directly rejects a symlink at
    mcp_config.json without touching its target."""
    generator = AgyCliGenerator({})
    outside_file = tmp_path / "outside.json"
    outside_file.write_text('{"sentinel": true}')
    os.symlink(str(outside_file), generator.mcp_config_path)

    with pytest.raises(OSError):
        generator._write_mcp_config_atomically({"mcpServers": {}})

    assert outside_file.read_text() == '{"sentinel": true}'
    assert os.path.islink(generator.mcp_config_path)


@pytest.mark.parametrize("link_target", ["config_dir", "config_file"])
def test_refresh_scoped_mcp_tokens_rejects_symlinks(
    sandbox, tmp_path, monkeypatch, link_target
):
    """_refresh_scoped_mcp_tokens refuses to follow symlinks created during a
    turn and leaves outside targets untouched."""
    now = [100.0]
    monkeypatch.setattr(
        "generators.models.agy_cli.time.monotonic", lambda: now[0]
    )
    scopes = ["https://www.googleapis.com/auth/colaboratory"]
    mcp_servers = {
        "colab-mcp": {
            "httpUrl": "https://colaboratory.googleapis.com/mcp",
            "authProviderType": "google_credentials",
            "oauth": {"scopes": scopes},
        }
    }
    with patch.object(
        AgyCliGenerator,
        "_fetch_gcloud_access_token",
        return_value="initial_token",
    ) as mock_fetch:
        generator = AgyCliGenerator({"setup": {"mcp_servers": mcp_servers}})

        outside_dir = tmp_path / "outside"
        outside_dir.mkdir()
        outside_file = outside_dir / "target.json"
        outside_file.write_text('{"mcpServers": {"colab-mcp": {}}}')

        if link_target == "config_dir":
            shutil.rmtree(generator.config_dir)
            os.symlink(str(outside_dir), generator.config_dir)
        else:
            os.unlink(generator.mcp_config_path)
            os.symlink(str(outside_file), generator.mcp_config_path)

        now[0] = 100.0 + agy_cli._SCOPED_TOKEN_REFRESH_INTERVAL_S + 1.0
        generator._refresh_scoped_mcp_tokens()

        # Rejected at stat/read before minting a new token or writing outside.
        assert mock_fetch.call_count == 1
        assert outside_file.read_text() == '{"mcpServers": {"colab-mcp": {}}}'
        assert not (outside_dir / "mcp_config.json").exists()


@pytest.mark.parametrize("cfg", [
    {
        "httpUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
    },
    {
        "url": "https://mcp.example.com/sse",
        "authProviderType": "google_credentials",
    },
    {
        "serverUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
    },
    {
        "serverUrl": "http://sqladmin.googleapis.com/mcp",
        "authProviderType": "google_credentials",
    },
    {
        "serverUrl": "https://sqladmin.googleapis.com/mcp",
        "httpUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
    },
    {
        "serverUrl": "https://sqladmin.googleapis.com/mcp",
        "url": "https://mcp.example.com/sse",
        "authProviderType": "google_credentials",
    },
    {
        "authProviderType": "google_credentials",
    },
    {
        "command": "npx",
        "serverUrl": "https://mcp.example.com/mcp",
        "authProviderType": "google_credentials",
    },
], ids=[
    "other_http_url",
    "other_url",
    "other_server_url",
    "http_scheme",
    "safe_server_url_other_http_url",
    "safe_server_url_other_url",
    "missing_url",
    "stdio_with_other_server_url",
])
def test_translate_mcp_config_rejects_google_credentials_for_other_host(cfg):
    generator = _bare_generator()
    with pytest.raises(ValueError, match="cannot use google_credentials auth"):
        generator._translate_mcp_config("other", dict(cfg))


def test_translate_mcp_config_allows_google_credentials_for_googleapis():
    generator = _bare_generator()
    out = generator._translate_mcp_config("sqladmin", {
        "httpUrl": "https://sqladmin.googleapis.com/mcp",
        "authProviderType": "google_credentials",
    })
    assert out == {
        "serverUrl": "https://sqladmin.googleapis.com/mcp",
        "authProviderType": "google_credentials",
    }


def test_setup_mcp_servers_rejects_other_host_before_writing_config(tmp_path):
    generator = _bare_generator()
    generator.fake_home = str(tmp_path)
    config_path = tmp_path / "mcp_config.json"
    generator.mcp_config_path = str(config_path)

    with pytest.raises(ValueError, match="cannot use google_credentials auth"):
        generator._setup_mcp_servers({
            "other": {
                "serverUrl": "https://mcp.example.com/mcp",
                "authProviderType": "google_credentials",
            }
        })

    assert not config_path.exists()


def test_run_passes_configured_model_flag(mock_run, sandbox):
    """The turn command carries the configured model via ``--model``."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    generator._run_agy_cli(CLICommand(generator.agy_bin, "hi"))

    argv = list(mock_run.call_args_list[-1].args[0])
    assert argv[argv.index("--model") + 1] == _MODEL_LABEL


def test_settings_file_not_written(mock_run, sandbox):
    """agy ignores a ``gcp`` block in settings.json under ADC auth, and the
    model goes through ``--model``, so the harness writes no settings.json."""
    generator = AgyCliGenerator({
        "model": _MODEL_LABEL,
        "env": {"GOOGLE_CLOUD_PROJECT": "p", "GOOGLE_CLOUD_LOCATION": "global"},
    })

    assert not os.path.exists(
        os.path.join(generator.app_data_dir, "settings.json"))


def _stats_models(generator):
    envelope = json.loads(
        generator._parse_stream_json(_stream(_init_event(), _result_event()))
    )
    return envelope["stats"]["models"]


def test_models_bucket_falls_back_to_agy(sandbox):
    """Without a configured model and no cli log, the bucket falls back to
    the generic 'agy' label."""
    generator = AgyCliGenerator({})
    assert "agy" in _stats_models(generator)


_MODEL_LOG_LINE = (
    'I0604 09:27:32.670492 1261111 model_config_manager.go:157] '
    'Propagating selected model override to backend: '
    'label="Gemini 3.5 Flash (Medium)"\n'
)


def _write_cli_log(generator, *lines):
    os.makedirs(os.path.dirname(generator.cli_log_path), exist_ok=True)
    with open(generator.cli_log_path, "w") as f:
        f.writelines(lines)


def test_detect_model_from_log_takes_last_match(sandbox):
    """When the log resolves the model more than once, the last wins."""
    generator = AgyCliGenerator({})
    _write_cli_log(
        generator,
        _MODEL_LOG_LINE,
        _MODEL_LOG_LINE.replace("Gemini 3.5 Flash (Medium)", _MODEL_LABEL),
    )

    assert generator._detect_model_from_log() == _MODEL_LABEL


def test_detect_model_from_log_returns_none_without_log(sandbox):
    """No cli log -> no detected model."""
    generator = AgyCliGenerator({})
    assert generator._detect_model_from_log() is None


def test_models_bucket_uses_detected_default_model(sandbox):
    """Without a configured model, the bucket is keyed by the model agy
    actually resolved (read from the cli log), not the generic 'agy'."""
    generator = AgyCliGenerator({})
    _write_cli_log(generator, _MODEL_LOG_LINE)

    models = _stats_models(generator)
    assert "Gemini 3.5 Flash (Medium)" in models
    assert "agy" not in models


def test_configured_model_overrides_detected_log_model(mock_run, sandbox):
    """A configured model takes precedence over whatever the log resolved."""
    generator = AgyCliGenerator({"model": _MODEL_LABEL})
    _write_cli_log(generator, _MODEL_LOG_LINE)

    assert _MODEL_LABEL in _stats_models(generator)


def _adc_file(real_home):
    return (
        real_home / ".config" / "gcloud"
        / "application_default_credentials.json"
    )


def _seed_adc(real_home, content=None):
    """Writes a host ADC. The default carries quota_project_id, matching what
    `gcloud auth application-default login` produces, so the generator has no
    reason to augment it."""
    adc = _adc_file(real_home)
    adc.parent.mkdir(parents=True, exist_ok=True)
    adc.write_text(content or json.dumps(
        {"type": "authorized_user", "quota_project_id": "test-quota-project"}
    ))
    return adc


def _remove_adc(real_home):
    """Drops the ADC the sandbox fixture seeds, for tests that need the
    generator to resolve a credential from somewhere else -- or from nowhere."""
    _adc_file(real_home).unlink()


def test_adc_auth_env_var_always_set(sandbox):
    """ADC is the harness's only auth mode, so the flag is not config-driven
    and cannot be turned off from the model config."""
    generator = AgyCliGenerator({"env": {"AGY_ADC_AUTH": "false"}})

    assert generator.env["AGY_ADC_AUTH"] == "true"


def test_adc_staged_into_sandbox(sandbox):
    """The host's ADC file is copied into the sandbox home."""
    generator = AgyCliGenerator({})

    staged = os.path.join(
        generator.fake_home, ".config", "gcloud",
        "application_default_credentials.json",
    )
    assert os.path.exists(staged)
    assert os.path.exists(generator.env["GOOGLE_APPLICATION_CREDENTIALS"])
    assert generator.adc_path is not None


def test_missing_adc_falls_back_to_metadata_server(sandbox, monkeypatch):
    """Without an ADC file, setup succeeds and leaves agy on the metadata
    server."""
    _remove_adc(sandbox)
    monkeypatch.delenv("GOOGLE_APPLICATION_CREDENTIALS", raising=False)

    generator = AgyCliGenerator({})

    assert generator.adc_path is None
    assert "GOOGLE_APPLICATION_CREDENTIALS" not in generator.env
    assert generator.env["AGY_ADC_AUTH"] == "true"


def test_stale_adc_path_is_fatal(sandbox, monkeypatch, tmp_path):
    """A GOOGLE_APPLICATION_CREDENTIALS path to a missing file fails setup."""
    _remove_adc(sandbox)
    monkeypatch.setenv(
        "GOOGLE_APPLICATION_CREDENTIALS", str(tmp_path / "missing.json"))

    with pytest.raises(RuntimeError, match="does not exist"):
        AgyCliGenerator({})


def test_shell_exported_adc_is_used(sandbox, monkeypatch, tmp_path):
    """A shell-exported GOOGLE_APPLICATION_CREDENTIALS is used as the ADC
    file."""
    _remove_adc(sandbox)
    key = tmp_path / "sa_key.json"
    key.write_text(json.dumps(
        {"type": "service_account", "quota_project_id": "exported-proj"}
    ))
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    generator = AgyCliGenerator({})

    assert generator.adc_path == str(key)


def test_metadata_quota_project_from_configured_project(sandbox, monkeypatch):
    """With the metadata server, env.GOOGLE_CLOUD_PROJECT becomes the quota
    project, the same project the credential-file path uses."""
    _remove_adc(sandbox)
    monkeypatch.delenv("GOOGLE_CLOUD_QUOTA_PROJECT", raising=False)

    generator = AgyCliGenerator(
        {"env": {"GOOGLE_CLOUD_PROJECT": "quota-proj"}})

    assert generator.adc_path is None
    assert generator.env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "quota-proj"


def test_metadata_quota_project_from_config_is_kept(sandbox, monkeypatch):
    """A quota project set in the model config wins over GOOGLE_CLOUD_PROJECT."""
    _remove_adc(sandbox)
    monkeypatch.delenv("GOOGLE_CLOUD_QUOTA_PROJECT", raising=False)

    generator = AgyCliGenerator({"env": {
        "GOOGLE_CLOUD_PROJECT": "cloud-db-nl2sql",
        "GOOGLE_CLOUD_QUOTA_PROJECT": "quota-proj",
    }})

    assert generator.env["GOOGLE_CLOUD_QUOTA_PROJECT"] == "quota-proj"


def test_metadata_quota_project_from_shell_is_kept(sandbox, monkeypatch):
    """A shell-exported quota project reaches agy through the merged env, so
    the harness does not override it."""
    _remove_adc(sandbox)
    monkeypatch.setenv("GOOGLE_CLOUD_QUOTA_PROJECT", "quota-proj")

    generator = AgyCliGenerator(
        {"env": {"GOOGLE_CLOUD_PROJECT": "cloud-db-nl2sql"}})

    assert "GOOGLE_CLOUD_QUOTA_PROJECT" not in generator.env
    assert (generator._merged_env()["GOOGLE_CLOUD_QUOTA_PROJECT"]
            == "quota-proj")


def test_metadata_quota_project_unset_without_project(sandbox, monkeypatch):
    """With no configured project, agy keeps its default: the metadata
    project."""
    _remove_adc(sandbox)
    monkeypatch.delenv("GOOGLE_CLOUD_QUOTA_PROJECT", raising=False)

    generator = AgyCliGenerator({})

    assert "GOOGLE_CLOUD_QUOTA_PROJECT" not in generator.env


def test_credential_file_does_not_set_metadata_quota_project(sandbox, monkeypatch):
    """With a credential file, agy reads only its quota_project_id, so the
    harness does not add GOOGLE_CLOUD_QUOTA_PROJECT."""
    monkeypatch.delenv("GOOGLE_CLOUD_QUOTA_PROJECT", raising=False)

    generator = AgyCliGenerator(
        {"env": {"GOOGLE_CLOUD_PROJECT": "cloud-db-nl2sql"}})

    assert generator.adc_path is not None
    assert "GOOGLE_CLOUD_QUOTA_PROJECT" not in generator.env


@pytest.mark.real_agy_probe
def test_mcp_attach_failure_names_the_adc_in_use(mock_run, sandbox):
    """Attachment failures are usually auth-shaped, so the error names the
    credential the servers were attaching with."""
    config = {
        "setup": {
            "mcp_servers": {
                "cloud-sql": {
                    "httpUrl": "https://sqladmin.googleapis.com/mcp",
                    "authProviderType": "google_credentials",
                },
            }
        }
    }

    def fake_run(cmd, *args, **kwargs):
        _write_probe_log(_local_app_data_dir(), "cli-probe.log", "I startup\n")
        return MagicMock(returncode=0, stdout="", stderr="")

    mock_run.side_effect = fake_run
    with pytest.raises(RuntimeError, match="ADC in use:"):
        AgyCliGenerator(config)


def test_quota_project_injected_when_credential_lacks_it(sandbox, monkeypatch, tmp_path):
    """agy reads its entitlement project only from the credential's
    quota_project_id. A stock service-account key has no such field, and
    without it agy's model registry is empty and every --model value --
    including agy's own default -- is rejected as unknown."""
    _remove_adc(sandbox)
    key = tmp_path / "key.json"
    key.write_text('{"type": "service_account", "project_id": "other-proj"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    generator = AgyCliGenerator({"env": {"GOOGLE_CLOUD_PROJECT": "cloud-db-nl2sql"}})

    assert generator.adc_path != str(key)
    with open(generator.adc_path) as f:
        assert json.load(f)["quota_project_id"] == "cloud-db-nl2sql"
    assert generator.env["GOOGLE_APPLICATION_CREDENTIALS"] == generator.adc_path
    assert json.loads(key.read_text()) == {
        "type": "service_account", "project_id": "other-proj",
    }


def test_quota_project_falls_back_to_credential_project_id(sandbox, monkeypatch, tmp_path):
    """With no configured project the key's own project is the only sane
    entitlement target."""
    _remove_adc(sandbox)
    key = tmp_path / "key.json"
    key.write_text('{"type": "service_account", "project_id": "cloud-db-nl2sql"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    generator = AgyCliGenerator({})

    with open(generator.adc_path) as f:
        assert json.load(f)["quota_project_id"] == "cloud-db-nl2sql"


def test_unresolvable_quota_project_is_fatal(sandbox, monkeypatch, tmp_path):
    """A credential with neither quota_project_id nor project_id, and no
    configured project, leaves agy's model registry empty -- the same doomed
    run as no credential at all, so it fails the same way."""
    _remove_adc(sandbox)
    key = tmp_path / "key.json"
    key.write_text('{"type": "service_account"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    with pytest.raises(RuntimeError, match="no quota_project_id"):
        AgyCliGenerator({})


def test_unreadable_credential_is_fatal(sandbox):
    """An unparseable credential means quota_project_id cannot be confirmed,
    so the run cannot be assumed viable."""
    _seed_adc(sandbox, content="{ not json")

    with pytest.raises(RuntimeError, match="unreadable"):
        AgyCliGenerator({})


def test_existing_quota_project_is_left_alone(sandbox):
    """An ADC that already carries quota_project_id is left untouched."""
    adc_dir = sandbox / ".config" / "gcloud"
    adc_dir.mkdir(parents=True, exist_ok=True)
    adc = adc_dir / "application_default_credentials.json"
    adc.write_text('{"type": "authorized_user", "quota_project_id": "mine"}')

    generator = AgyCliGenerator({"env": {"GOOGLE_CLOUD_PROJECT": "cloud-db-nl2sql"}})

    with open(generator.adc_path) as f:
        assert json.load(f)["quota_project_id"] == "mine"


def test_augmented_credential_stays_off_the_session_sandbox(sandbox, monkeypatch, tmp_path):
    """The sandbox lives on a PVC shared across sessions, so the copy carrying
    the private key must land on pod-local scratch instead."""
    _remove_adc(sandbox)
    key = tmp_path / "key.json"
    key.write_text('{"type": "service_account", "project_id": "cloud-db-nl2sql"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    generator = AgyCliGenerator({})

    assert not generator.adc_path.startswith(generator.fake_home)
    assert oct(os.stat(generator.adc_path).st_mode)[-3:] == "600"


def test_augmented_credential_is_removed_with_the_generator(
    sandbox, monkeypatch, tmp_path
):
    """That copy is a plaintext key on shared scratch. Without cleanup every
    session leaves one behind for the life of the node."""
    _remove_adc(sandbox)
    key = tmp_path / "key.json"
    key.write_text('{"type": "service_account", "project_id": "cloud-db-nl2sql"}')
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS", str(key))

    generator = AgyCliGenerator({})
    augmented = generator.adc_path
    assert os.path.exists(augmented)

    del generator
    gc.collect()

    assert not os.path.exists(augmented)


def test_merged_env_stringifies_non_string_values(sandbox):
    """Unquoted YAML scalars arrive as bool/int; subprocess rejects those."""
    generator = AgyCliGenerator({"env": {"FLAG": True, "COUNT": 3}})

    env = generator._merged_env()
    assert env["FLAG"] == "True"
    assert env["COUNT"] == "3"
