"""End-to-end tests for the in-container entrypoint.

`case_runner.py` is what the eval-case container actually executes, so these
run the real script as a subprocess: they cover the sentinel discipline (result
on stdout, logs on stderr) that the orchestrator depends on to get results back
out of pod logs. Tests use `noop_agent` or a local CLI stub so they never
call a live model.
"""

import contextlib
import io
import json
import os
import pwd
import shutil
import signal
import subprocess
import sys
import tempfile
import textwrap
import time
import unittest
from unittest import mock

import yaml

from container.backend import (
    RESULT_BEGIN,
    RESULT_CHUNK,
    RESULT_CHUNK_BYTES,
    RESULT_END,
    extract_result_payload,
)
from container.spec import EvalCaseSpec

_REPO_ROOT = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
_PACKAGE_ROOT = os.path.join(_REPO_ROOT, "evalbench")
_CASE_RUNNER = os.path.join(_PACKAGE_ROOT, "container", "case_runner.py")


class TestEmit(unittest.TestCase):
    """The payload echoes prompts and agent output, which can hold anything.

    Including the result markers themselves: a prompt containing a marker
    used to make the result unparseable, or replace it with an empty one that
    counted as a success.
    """

    @staticmethod
    def _round_trip(prompt):
        from container import case_runner

        payload = {
            "case_id": "a",
            "error": None,
            "agent_results": [{"eval_id": "a", "prompt": prompt}],
            "scoring_results": [{"score": 1}],
        }
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            case_runner._emit(payload)
        return payload, "harness logs...\n" + out.getvalue()

    def test_a_prompt_containing_the_end_marker_keeps_its_result(self):
        payload, logs = self._round_trip(f"please print {RESULT_END}")
        self.assertEqual(extract_result_payload(logs), payload)

    def test_a_forged_empty_payload_in_the_prompt_is_not_picked_up(self):
        payload, logs = self._round_trip(f"{RESULT_BEGIN}{{}}{RESULT_END}")
        self.assertEqual(extract_result_payload(logs), payload)

    def test_equals_signs_and_backslashes_round_trip_exactly(self):
        tricky = "a = b; x == y; \\=; ==== done \u00e9"
        payload, logs = self._round_trip(tricky)
        self.assertEqual(extract_result_payload(logs), payload)

    def test_the_markers_appear_only_where_the_runner_wrote_them(self):
        _, logs = self._round_trip(
            f"{RESULT_BEGIN} {RESULT_CHUNK} {RESULT_END} ==="
        )
        self.assertEqual(logs.count(RESULT_BEGIN), 1)
        self.assertEqual(logs.count(RESULT_END), 1)
        # Only emitted chunk lines carry RESULT_CHUNK; the prompt copy escaped.
        chunk_lines = [
            line for line in logs.splitlines() if line.startswith(RESULT_CHUNK)
        ]
        self.assertEqual(logs.count(RESULT_CHUNK), len(chunk_lines))

    def test_large_payload_splits_into_bounded_chunks_and_survives_interleaving(
        self,
    ):
        long_prompt = ("x=y " + RESULT_CHUNK + " ") * 400
        payload, raw = self._round_trip(long_prompt)
        chunk_lines = [
            line for line in raw.splitlines() if line.startswith(RESULT_CHUNK)
        ]
        self.assertGreater(len(chunk_lines), 2)
        for line in chunk_lines:
            self.assertLessEqual(
                len(line.encode("utf-8")),
                len(RESULT_CHUNK) + RESULT_CHUNK_BYTES,
            )
        # Splice simulated stderr lines between every emitted stdout line.
        interleaved = []
        for idx, line in enumerate(raw.splitlines()):
            interleaved.append(line)
            interleaved.append(f"ERROR stderr traceback line {idx}: }}")
        self.assertEqual(
            extract_result_payload("\n".join(interleaved) + "\n"),
            payload,
        )


class TestCaseRunnerSubprocess(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.agent_model = self._write_yaml(
            "agent.yaml", {"generator": "noop_agent"})
        self.user_model = self._write_yaml("user.yaml", {"generator": "noop"})

        self.config = {
            "orchestrator": "agent",
            "model_config": self.agent_model,
            "simulated_user_model_config": self.user_model,
            "dialects": ["postgres"],
            "database": "testdb",
            "scorers": {"turn_count": {}, "agent_steps": {}},
        }

    def _write_yaml(self, name, data):
        path = os.path.join(self.tmp, name)
        with open(path, "w") as f:
            yaml.safe_dump(data, f)
        return path

    def _case_dir(self, scenario, config=None):
        spec = EvalCaseSpec.build(
            scenario=scenario,
            config=config or self.config,
            job_id="job-xyz",
            run_time_iso="2026-09-10T12:00:00",
        )
        return spec.write_to_dir(os.path.join(self.tmp, "case"))

    def _run(self, case_dir):
        env = dict(os.environ)
        env["PYTHONPATH"] = os.pathsep.join(
            [_PACKAGE_ROOT, os.path.join(_PACKAGE_ROOT, "evalproto")]
        )
        env["EVALBENCH_CASE_ID"] = "test-case"
        env["EVALBENCH_WORKER_POOL"] = "pool-a"
        env["HOME"] = self.tmp
        # Exercise the metadata path without reading a developer's ADC file.
        env.pop("GOOGLE_APPLICATION_CREDENTIALS", None)
        env.pop("GOOGLE_CLOUD_QUOTA_PROJECT", None)
        env["PATH"] = self.tmp + os.pathsep + env["PATH"]
        return subprocess.run(
            [sys.executable, _CASE_RUNNER, f"--case_dir={case_dir}"],
            capture_output=True,
            text=True,
            cwd=self.tmp,
            env=env,
            timeout=300,
        )

    def test_runs_a_case_and_emits_a_parseable_payload(self):
        case_dir = self._case_dir({
            "id": "cuj_01",
            "starting_prompt": "hello",
            "max_turns": 1,
            "expected_trajectory": ["secret__tool"],
            "binary_rubric": ["secret criterion"],
        })
        with open(os.path.join(case_dir, "scenario.json"), encoding="utf-8") as f:
            mounted_scenario = json.load(f)
        self.assertNotIn("expected_trajectory", mounted_scenario)
        self.assertNotIn("binary_rubric", mounted_scenario)

        proc = self._run(case_dir)

        payload = extract_result_payload(proc.stdout)
        self.assertIsNotNone(
            payload,
            f"no payload in stdout.\nstdout={proc.stdout}\nstderr={proc.stderr}",
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["case_id"], "cuj_01")
        self.assertEqual(len(payload["agent_results"]), 1)
        self.assertEqual(payload["agent_results"][0]["eval_id"], "cuj_01")
        # Server-side scorers (`turn_count`, `agent_steps`) stay off the pod.
        self.assertEqual(payload["scoring_results"], [])
        self.assertIn("agent_version", payload)

    def test_gemini_cli_resumes_in_the_case_sandbox(self):
        version = "@google/gemini-cli@0.73.0"
        model = self._write_yaml("gemini.yaml", {
            "generator": "gemini_cli",
            "gemini_cli_version": version,
            "env": {"GOOGLE_GENAI_USE_VERTEXAI": "true"},
        })
        case_dir = self._case_dir(
            {"id": "chat", "starting_prompt": "Hello", "max_turns": 2},
            config=dict(self.config, orchestrator="geminicli", model_config=model),
        )
        # Only stub npm. The real generator creates the sandbox, parses the
        # stream and passes the first turn's session ID to the second turn.
        npm = os.path.join(self.tmp, "npm")
        with open(npm, "w") as f:
            f.write(textwrap.dedent('''\
                #!/bin/sh
                set -eu
                test -f "$GEMINI_CLI_SYSTEM_SETTINGS_PATH"
                test "$GOOGLE_GENAI_USE_VERTEXAI" = true
                echo '{"type":"init","session_id":"case-session"}'
                if [ ! -f "$HOME/last_args" ]; then
                    echo '{"type":"tool_use","tool_id":"1","tool_name":"write_file"}'
                    echo '{"type":"tool_result","tool_id":"1","status":"success"}'
                fi
                printf '%s\\n' "$@" > "$HOME/last_args"
                echo '{"type":"message","role":"assistant","content":"Hello!"}'
                echo '{"type":"result","stats":{}}'
            '''))
        os.chmod(npm, 0o700)

        proc = self._run(case_dir)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = extract_result_payload(proc.stdout)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["agent_version"], version)
        row, = payload["agent_results"]
        self.assertEqual(row["returncode"], 0, row["stderr"])
        self.assertEqual(json.loads(row["stdout"])["response"], "Hello!")
        self.assertEqual(row["accumulated_tools"], ["write_file"])
        self.assertIsNone(row["fake_home"])
        with open(os.path.join(self.tmp, ".venv", "fake_home", "last_args")) as f:
            args = f.read().splitlines()
        self.assertIn(version, args)
        self.assertEqual(args[args.index("--resume") + 1], "case-session")

    def test_agy_cli_installs_and_resumes_in_the_case_sandbox(self):
        model = self._write_yaml("agy.yaml", {
            "generator": "agy_cli",
            "env": {"GOOGLE_CLOUD_PROJECT": "case-project"},
        })
        case_dir = self._case_dir(
            {"id": "chat", "starting_prompt": "Hello", "max_turns": 2},
            config=dict(self.config, model_config=model),
        )
        # Supply an offline installer. The real generator chooses the install
        # directory, probes the binary and parses its stream across turns.
        curl = os.path.join(self.tmp, "curl")
        with open(curl, "w") as f:
            f.write(textwrap.dedent('''\
                #!/bin/sh
                set -eu
                test "$2" = -o
                echo 'install -m 700 agy-stub "$2/agy"' > "$3"
            '''))
        os.chmod(curl, 0o700)
        with open(os.path.join(self.tmp, "agy-stub"), "w") as f:
            f.write(textwrap.dedent('''\
                #!/bin/sh
                set -eu
                if [ "$1" = --version ]; then echo 1.2.3; exit 0; fi
                test "$PWD" = "$HOME"
                test "$AGY_ADC_AUTH" = true
                test "$GOOGLE_CLOUD_QUOTA_PROJECT" = case-project
                if [ "$2" = ping ]; then touch "$HOME/probed"; exit 0; fi
                test -f "$HOME/probed"
                if [ ! -f "$HOME/last_args" ]; then
                    echo '{"event":"step_update","step_update":{"step_index":1,"step_type":"tool","tool_name":"run_command","state":"ACTIVE"}}'
                    echo '{"event":"step_update","step_update":{"step_index":1,"step_type":"tool","tool_name":"run_command","state":"DONE"}}'
                fi
                printf '%s\\n' "$@" > "$HOME/last_args"
                echo '{"event":"result","result":{"conversation_id":"case-chat","response":"Hello!","status":"SUCCESS"}}'
            '''))

        proc = self._run(case_dir)

        self.assertEqual(proc.returncode, 0, proc.stderr)
        payload = extract_result_payload(proc.stdout)
        self.assertIsNone(payload["error"])
        self.assertEqual(payload["agent_version"], "agy@1.2.3")
        row, = payload["agent_results"]
        self.assertEqual(row["returncode"], 0, row["stderr"])
        self.assertEqual(json.loads(row["stdout"])["response"], "Hello!")
        self.assertEqual(row["accumulated_tools"], ["run_command"])
        self.assertIsNone(row["fake_home"])
        home = os.path.join(self.tmp, ".venv", "fake_home_agy")
        with open(os.path.join(home, "last_args")) as f:
            args = f.read().splitlines()
        self.assertEqual(args[args.index("--add-dir") + 1], home)
        self.assertEqual(args[args.index("--conversation") + 1], "case-chat")

    def test_codex_resolves_the_key_and_resumes_in_the_case_sandbox(self):
        from container import case_runner

        version = "@openai/codex@0.174.0"
        secret = "projects/sample/secrets/codex/versions/1"
        model = self._write_yaml("codex.yaml", {
            "generator": "codex_cli",
            "codex_cli_version": version,
            "sandbox_mode": "read-only",
            "openai_api_key_secret": secret,
        })
        case_dir = self._case_dir(
            {"id": "chat", "starting_prompt": "List instances", "max_turns": 2},
            config=dict(self.config, model_config=model),
        )
        npm = os.path.join(self.tmp, "npm")
        with open(npm, "w") as f:
            f.write(textwrap.dedent('''\
                #!/bin/sh
                set -eu
                test "$PWD" = "$HOME"
                test "$CODEX_HOME" = "$HOME/.codex"
                test -f "$CODEX_HOME/auth.json"
                test "$OPENAI_API_KEY" = worker-only-value
                echo '{"type":"thread.started","thread_id":"case-thread"}'
                if [ ! -f "$HOME/last_args" ]; then
                    echo '{"type":"item.completed","item":{"id":"1","type":"mcp_tool_call","server":"cloud-sql","tool":"list_instances","status":"completed"}}'
                fi
                printf '%s\\n' "$@" > "$HOME/last_args"
                echo '{"type":"item.completed","item":{"id":"2","type":"agent_message","text":"Done"}}'
                echo '{"type":"turn.completed","usage":{"input_tokens":5,"output_tokens":2}}'
            '''))
        os.chmod(npm, 0o700)
        with (
            contextlib.chdir(self.tmp),
            mock.patch.dict(os.environ, {
                "HOME": self.tmp,
                "PATH": self.tmp,
                "EVALBENCH_SECRET_CHECK": "enforce",
                "EVALBENCH_ALLOWED_MODEL_SECRETS": secret,
            }, clear=True),
            mock.patch("generators.models.codex_cli._fetch_secret_manager",
                       return_value="worker-only-value") as fetch,
        ):
            payload = case_runner.run_case(case_dir)
        fetch.assert_called_once_with(secret)
        self.assertIsNone(payload["error"])
        self.assertNotIn("worker-only-value", json.dumps(payload))
        self.assertEqual(payload["agent_version"], version)
        row, = payload["agent_results"]
        self.assertEqual(row["returncode"], 0, row["stderr"])
        self.assertEqual(row["accumulated_tools"], ["cloud-sql__list_instances"])
        self.assertIsNone(row["fake_home"])
        home = os.path.join(self.tmp, ".venv", "fake_home_codex")
        with open(os.path.join(home, "last_args")) as f:
            args = f.read().splitlines()
        self.assertEqual(args[:5], ["exec", "--yes", version, "--", "exec"])
        self.assertIn("--json", args)
        self.assertEqual(args[args.index("--sandbox") + 1], "read-only")
        self.assertEqual(args[args.index("-c") + 1], 'approval_policy="never"')
        self.assertEqual(args[-4:], ["resume", "case-thread", "--", ""])
        auth_path = os.path.join(home, ".codex", "auth.json")
        self.assertEqual(os.stat(auth_path).st_mode & 0o777, 0o600)

    def test_missing_codex_executable_leaves_empty_trajectory_unscored(self):
        from container import case_runner
        from reporting.analyzer import analyze_result
        from work.agentscorework import AgentScoreWork

        model = self._write_yaml("codex.yaml", {
            "generator": "codex_cli",
            "openai_api_key_secret": "projects/sample/secrets/codex/versions/1",
        })
        config = dict(self.config, model_config=model, scorers={"trajectory_matcher": {}})
        scenario = {"id": "missing-cli", "starting_prompt": "Hello", "expected_trajectory": []}
        case_dir = self._case_dir(scenario, config=config)
        # Use the default binary name with an empty search directory.
        with (
            contextlib.chdir(self.tmp),
            mock.patch.dict(os.environ, {"HOME": self.tmp, "PATH": self.tmp}, clear=True),
            mock.patch("generators.models.codex_cli._fetch_secret_manager",
                       return_value="worker-only-value"),
        ):
            payload = case_runner.run_case(case_dir)
        row, = payload["agent_results"]
        self.assertEqual(row["returncode"], 127)
        # Restore the expected trajectory for scoring, as the dispatcher does.
        row["scenario"] = scenario
        scores = []
        AgentScoreWork(config, row, scores).run()
        _, summary = analyze_result(scores, config)
        metric = summary.set_index("metric_name").loc["trajectory_matcher"]
        self.assertEqual(metric["total_results_count"], 0)
        self.assertEqual(metric["correct_results_count"], 0)
        self.assertIn("Agent infrastructure error (exit 127)", row["generated_error"])

    def test_codex_worker_rejects_unlisted_model_secret_before_lookup(self):
        from container import case_runner
        from util.secretauth import SecretNotPermittedError

        model = self._write_yaml("codex.yaml", {
            "generator": "codex_cli",
            "openai_api_key_secret": "projects/sample/secrets/codex/versions/1",
        })
        case_dir = self._case_dir(
            {"id": "chat", "starting_prompt": "List instances"},
            config=dict(self.config, model_config=model),
        )
        with (
            contextlib.chdir(self.tmp),
            mock.patch.dict(os.environ, {
                "HOME": self.tmp,
                "EVALBENCH_SECRET_CHECK": "enforce",
                "EVALBENCH_ALLOWED_MODEL_SECRETS": "projects/sample/secrets/codex/versions/2",
            }, clear=True),
            mock.patch("generators.models.codex_cli._fetch_secret_manager") as fetch,
        ):
            with self.assertRaises(SecretNotPermittedError):
                case_runner.run_case(case_dir)
            fetch.assert_not_called()

    def test_codex_secret_failure_stops_before_the_first_turn(self):
        from container import case_runner

        model = self._write_yaml("codex.yaml", {
            "generator": "codex_cli",
            "openai_api_key_secret": "projects/sample/secrets/codex/versions/1",
        })
        case_dir = self._case_dir(
            {"id": "chat", "starting_prompt": "List instances"},
            config=dict(self.config, model_config=model),
        )
        with (
            contextlib.chdir(self.tmp),
            mock.patch.dict(os.environ, {"HOME": self.tmp}, clear=True),
            mock.patch("generators.models.codex_cli._fetch_secret_manager",
                       side_effect=RuntimeError("unavailable")),
            mock.patch("generators.models.codex_cli.CodexCliGenerator.safe_generate") as run,
        ):
            with self.assertRaisesRegex(RuntimeError, "Secret Manager"):
                case_runner.run_case(case_dir)
            run.assert_not_called()

    def test_logs_go_to_stderr_so_the_payload_stays_clean(self):
        case_dir = self._case_dir({"id": "cuj_01", "starting_prompt": "hi"})
        proc = self._run(case_dir)

        begin = proc.stdout.index(RESULT_BEGIN) + len(RESULT_BEGIN)
        end = proc.stdout.index(RESULT_END)
        # Every non-empty line between the sentinels must be a bounded
        # RESULT_CHUNK line whose concatenation is the exact JSON payload.
        chunk_lines = [
            line for line in proc.stdout[begin:end].splitlines() if line
        ]
        self.assertTrue(chunk_lines)
        for line in chunk_lines:
            self.assertTrue(line.startswith(RESULT_CHUNK), line)
            self.assertLessEqual(
                len(line.encode("utf-8")),
                len(RESULT_CHUNK) + RESULT_CHUNK_BYTES,
            )
        json.loads("".join(line[len(RESULT_CHUNK):] for line in chunk_lines))
        self.assertIn("case: running cuj_01", proc.stderr)

    def test_reports_a_bad_case_dir_as_a_payload_error_not_a_silent_crash(self):
        proc = self._run(os.path.join(self.tmp, "does-not-exist"))

        payload = extract_result_payload(proc.stdout)
        self.assertIsNotNone(payload, proc.stderr)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("FileNotFoundError", payload["error"])
        self.assertEqual(payload["agent_results"], [])

    def test_a_case_that_produces_no_row_is_reported_as_failed(self):
        # A missing starting prompt raises during scenario execution,
        # before an execution record can be produced.
        case_dir = self._case_dir(
            {"id": "cuj_01", "max_turns": 1})
        proc = self._run(case_dir)

        payload = extract_result_payload(proc.stdout)
        self.assertIsNotNone(payload, proc.stderr)
        self.assertEqual(payload["agent_results"], [])
        self.assertEqual(payload["scoring_results"], [])
        self.assertIn("produced no result row", payload["error"])
        self.assertIn("starting_prompt", payload["error"])
        self.assertEqual(proc.returncode, 1)

    def test_scorer_failure_preserves_execution_evidence(self):
        # A scorer-construction failure must not discard a completed
        # execution or represent it as a valid scoring verdict.
        config = dict(self.config, scorers={"skills_best_practices": {}})
        case_dir = self._case_dir(
            {"id": "cuj_01", "starting_prompt": "hello", "max_turns": 1},
            config=config)
        proc = self._run(case_dir)

        payload = extract_result_payload(proc.stdout)
        self.assertIsNotNone(payload, proc.stderr)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(payload["error"])

        self.assertEqual(len(payload["agent_results"]), 1)
        execution = payload["agent_results"][0]
        self.assertEqual(execution["eval_id"], "cuj_01")
        self.assertEqual(execution["returncode"], 0)
        self.assertIsNone(execution["generated_error"])

        self.assertEqual(len(payload["scoring_results"]), 1)
        row = payload["scoring_results"][0]
        self.assertEqual(row["id"], "cuj_01")
        self.assertEqual(row["comparator"], "skills_best_practices")
        self.assertEqual(row["score"], 0)
        self.assertIn("model_config is required", row["comparison_error"])
        self.assertIsNone(row["generated_error"])

    def test_scorer_failure_preserves_independent_score(self):
        config = dict(self.config, scorers={
            "broken_skills": {
                "type": "skills_best_practices",
            },
            "skills_best_practices": {
                "model_config": self.user_model,
            },
        })
        case_dir = self._case_dir(
            {"id": "cuj_01", "starting_prompt": "hello", "max_turns": 1},
            config=config)
        proc = self._run(case_dir)

        payload = extract_result_payload(proc.stdout)
        self.assertIsNotNone(payload, proc.stderr)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIsNone(payload["error"])
        self.assertEqual(len(payload["agent_results"]), 1)
        self.assertEqual(len(payload["scoring_results"]), 2)

        rows = {
            row["comparator"]: row
            for row in payload["scoring_results"]
        }
        self.assertEqual(set(rows), {"broken_skills", "skills_best_practices"})
        self.assertEqual(rows["broken_skills"]["score"], 0)
        self.assertIn(
            "model_config is required",
            rows["broken_skills"]["comparison_error"])
        self.assertIsNone(rows["skills_best_practices"]["comparison_error"])
        self.assertEqual(rows["skills_best_practices"]["score"], 100)
        self.assertIsNone(rows["broken_skills"]["generated_error"])
        self.assertIsNone(rows["skills_best_practices"]["generated_error"])

    def test_creates_the_scenario_work_dir(self):
        work_dir = os.path.join(self.tmp, "work", "cuj")
        case_dir = self._case_dir(
            {
                "id": "cuj_01",
                "starting_prompt": "hi",
                "resolved_work_dir": work_dir,
            }
        )
        # build() re-roots the work dir into the container namespace; read the
        # rewritten value back rather than assuming the original path.
        spec = EvalCaseSpec.load_from_dir(case_dir)
        rerooted = spec.scenario["resolved_work_dir"]
        self.addCleanup(shutil.rmtree, rerooted, ignore_errors=True)

        proc = self._run(case_dir)
        self.assertIsNotNone(extract_result_payload(proc.stdout), proc.stderr)
        self.assertTrue(os.path.isdir(rerooted))

    def test_exits_promptly_on_sigterm_while_a_runner_thread_is_busy(self):
        # The evaluator runs the case on a ThreadPoolExecutor, as MPRunner
        # does. Leaving through SystemExit would wait for that worker at
        # interpreter shutdown, so the handler has to end the process itself.
        script = (
            "import concurrent.futures, sys, time\n"
            f"sys.path.insert(0, {_PACKAGE_ROOT!r})\n"
            "from container import case_runner\n"
            "case_runner._install_sigterm_handler()\n"
            "pool = concurrent.futures.ThreadPoolExecutor(1)\n"
            "busy = pool.submit(time.sleep, 60)\n"
            "print('READY', flush=True)\n"
            "busy.result()\n"
        )
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            rc = proc.wait(timeout=5)
            elapsed = time.monotonic() - started
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
        self.assertEqual(rc, 128 + signal.SIGTERM)
        self.assertLess(elapsed, 2.0)


class TestPrepareWorkDir(unittest.TestCase):

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="evalbench-prepare-wd-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work_root = os.path.join(self.tmp, "evalbench-work")

    @staticmethod
    def _root_generator(uid=1001, gid=1001):
        account = pwd.struct_passwd(
            ("claudeuser", "x", uid, gid, "", "/home/claudeuser", "/bin/bash"))
        generator = mock.MagicMock()
        generator._non_root_account.return_value = account
        return generator

    def test_chowns_work_dir_under_container_root_for_non_root_generator(self):
        from container import case_runner

        work_dir = os.path.join(self.work_root, "case-1")
        generator = self._root_generator()

        with mock.patch("generators.models.claude_code._chown_tree") as mock_chown:
            case_runner._prepare_work_dir(
                work_dir, generator, work_dir_root=self.work_root)

        self.assertTrue(os.path.isdir(work_dir))
        mock_chown.assert_called_once_with(work_dir, 1001, 1001)

    def test_skips_chown_outside_root_on_root_itself_and_on_symlink(self):
        from container import case_runner

        outside = os.path.join(self.tmp, "outside")
        inside_target = os.path.join(self.work_root, "real-target")
        os.makedirs(inside_target, exist_ok=True)
        os.makedirs(outside, exist_ok=True)
        link_dir = os.path.join(self.work_root, "link-case")
        os.symlink(outside, link_dir)
        inside_link = os.path.join(self.work_root, "inside-link")
        os.symlink(inside_target, inside_link)
        generator = self._root_generator()

        for path in (
            outside,
            self.work_root,
            link_dir,
            link_dir + os.sep,
            inside_link + os.sep,
        ):
            with self.subTest(path=path):
                with mock.patch("generators.models.claude_code._chown_tree") as mock_chown:
                    case_runner._prepare_work_dir(
                        path, generator, work_dir_root=self.work_root)
                mock_chown.assert_not_called()

    def test_skips_chown_when_generator_has_no_non_root_account(self):
        from container import case_runner

        work_dir = os.path.join(self.work_root, "case-2")
        non_root_gen = mock.MagicMock()
        non_root_gen._non_root_account.return_value = None
        plain_gen = object()

        for generator in (non_root_gen, plain_gen):
            with self.subTest(generator=type(generator).__name__):
                with mock.patch("generators.models.claude_code._chown_tree") as mock_chown:
                    case_runner._prepare_work_dir(
                        work_dir, generator, work_dir_root=self.work_root)
                mock_chown.assert_not_called()


if __name__ == "__main__":
    unittest.main()
