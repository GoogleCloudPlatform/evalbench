"""In-container entrypoint: run exactly one eval case and report its result.

Invoked by the container backend as::

    python /evalbench/evalbench/container/case_runner.py --case_dir=/etc/evalbench-case

Reads the `EvalCaseSpec` mounted at `--case_dir`, runs the scenario through the
normal `AgentEvaluator` (running generation, the simulated user, and any
sandbox-filesystem scorers kept in the trimmed spec; answer-key scorers run on
the eval server), and writes the result to stdout wrapped in sentinels the
orchestrator parses. Everything else -- harness logs, agent chatter -- goes to
stderr so the payload stays clean.
"""

import argparse
import datetime
import json
import logging
import os
import signal
import sys
import traceback
from typing import Optional

# Bound sandbox archive size and upload time so a sparse/huge file or stalled
# GCS upload never triggers ephemeral-storage eviction or activeDeadlineSeconds
# before `_emit()` writes the result.
_SANDBOX_UPLOAD_TIMEOUT_SECONDS = 60.0
_MAX_SANDBOX_ARCHIVE_BYTES = 256 * 1024 * 1024

# Match how supervisord launches eval_server.py: run by path so the package
# root is on sys.path and the flat intra-package imports resolve.
_PACKAGE_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _PACKAGE_ROOT not in sys.path:
    sys.path.insert(0, _PACKAGE_ROOT)
_PROTO_DIR = os.path.join(_PACKAGE_ROOT, "evalproto")
if os.path.isdir(_PROTO_DIR) and _PROTO_DIR not in sys.path:
    sys.path.insert(0, _PROTO_DIR)

from container.backend import (  # noqa: E402
    RESULT_BEGIN,
    RESULT_CHUNK,
    RESULT_CHUNK_BYTES,
    RESULT_END,
)
from container.spec import CONTAINER_WORK_DIR_ROOT, EvalCaseSpec  # noqa: E402
from util import class_loader  # noqa: E402
from util import netguard  # noqa: E402
from util import secretauth  # noqa: E402
from util.config import disable_yaml_env_expansion  # noqa: E402
from util.dataform_workspace import enforce_dynamic_dataform_repositories  # noqa: E402
from util.safepath import contained_path  # noqa: E402


def _configure_logging() -> None:
    """Sends every log line to stderr so stdout carries only the payload."""
    logging.basicConfig(
        level=logging.INFO,
        stream=sys.stderr,
        format="%(asctime)s %(levelname)s %(message)s",
        force=True,
    )
    logging.getLogger("google_genai.models").setLevel(logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    os.environ.setdefault("GRPC_VERBOSITY", "NONE")

    # Scorers and generators reach for absl logging, which warns (and buffers)
    # until flags are parsed. This process is not an absl app, so mark them
    # parsed with just the program name.
    try:
        from absl import flags

        if not flags.FLAGS.is_parsed():
            flags.FLAGS(sys.argv[:1], known_only=True)
    except Exception:  # absl absent or already configured; not worth failing on
        logging.debug("absl flags not initialized", exc_info=True)


def _emit(payload: dict) -> None:
    # The payload echoes the prompt and the agent's output, which can contain
    # anything -- including the result markers. `=` is only legal inside JSON
    # strings, so writing it as \u003d keeps the JSON valid (json.loads turns
    # it back into `=`) while guaranteeing the payload never contains the
    # `===` every marker needs.
    #
    # Kubernetes merges container stdout and stderr line-by-line into one CRI
    # log stream, and splits lines over 16 KiB into partial records. Framing
    # ASCII chunks <= 4 KiB with `RESULT_CHUNK` prevents interleaved stderr
    # lines or partial-line splits from corrupting the JSON payload.
    sys.stderr.flush()
    body = json.dumps(payload, default=str, ensure_ascii=True).replace(
        "=", "\\u003d"
    )
    lines = ["", RESULT_BEGIN]
    for offset in range(0, len(body), RESULT_CHUNK_BYTES):
        chunk = body[offset:offset + RESULT_CHUNK_BYTES]
        lines.append(f"{RESULT_CHUNK}{chunk}")
    lines.append(RESULT_END)
    lines.append("")
    sys.stdout.write("\n".join(lines))
    sys.stdout.flush()


def _materialize_env_files(spec: EvalCaseSpec, session_dir: str) -> None:
    """Recreates the scenario's declared env files where the evaluator looks.

    `AgentEvaluator.process_scenario` copies them out of
    `<parent-of-fake-home>/env_files/`, which in a fresh container is empty
    until we write them back.
    """
    if not spec.env_files:
        return
    env_dir = os.path.join(session_dir, "env_files")
    os.makedirs(env_dir, exist_ok=True)
    for name, content in spec.env_files.items():
        try:
            path = contained_path(env_dir, name)
        except ValueError as e:
            logging.error("case: skipped an env file: %s", e)
            continue
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
        logging.info("case: materialized env file %s", path)


def _prepare_work_dir(
    work_dir: str,
    generator,
    work_dir_root: str = CONTAINER_WORK_DIR_ROOT,
) -> None:
    """Creates the scenario work_dir and gives container-managed paths to a
    non-root agent user.

    Case pods run as root so Claude Code can drop privileges to `claudeuser`.
    `EvalCaseSpec.build` re-roots scenario work dirs under
    `CONTAINER_WORK_DIR_ROOT`, which is outside the sandbox home. Give only
    paths strictly below that root to the generator's non-root account so a
    crafted spec cannot chown arbitrary container paths.
    """
    work_dir = os.path.normpath(work_dir)
    os.makedirs(work_dir, exist_ok=True)
    account_fn = getattr(generator, "_non_root_account", None)
    account = account_fn() if callable(account_fn) else None
    if account is None or os.path.islink(work_dir):
        return
    root_real = os.path.realpath(work_dir_root)
    work_real = os.path.realpath(work_dir)
    if (
        work_real == root_real
        or os.path.commonpath([work_real, root_real]) != root_real
    ):
        return
    from generators.models.claude_code import _chown_tree

    _chown_tree(work_dir, account.pw_uid, account.pw_gid)


def run_case(case_dir: str) -> dict:
    """Runs the case described by `case_dir` and returns its result payload."""
    from dataset.evalgeminicliinput import EvalGeminiCliRequest
    from evaluator.agentevaluator import AgentEvaluator
    from generators.models import gcp_data_engineering_agent
    from generators.models.codex_cli import CodexCliGenerator

    # Case configs come from the eval server client; block model_env='local'
    # unless the container environment explicitly opts in, and enforce the
    # Secret Manager allowlist policy.
    gcp_data_engineering_agent.restrict_local_model_env()
    netguard.restrict_mcp_tools()
    secretauth.restrict_secret_access()

    spec = EvalCaseSpec.load_from_dir(case_dir)
    if not spec.allow_yaml_env:
        disable_yaml_env_expansion()
    config = spec.resolve_model_paths(case_dir)
    logging.info(
        "case: running %s (job %s) on worker pool %s",
        spec.case_id, spec.job_id, os.environ.get("EVALBENCH_WORKER_POOL", "?"))

    evaluator = AgentEvaluator(config)
    # An isolated worker cannot fall back to an interactive Codex login.
    # Report a setup failure instead of scoring an unauthenticated turn.
    if isinstance(evaluator.generator, CodexCliGenerator):
        if not evaluator.generator.env.get("OPENAI_API_KEY", "").strip():
            raise RuntimeError("Codex could not load the API key from Secret Manager.")

    # The generator owns the sandbox home; env files live beside it.
    fake_home = getattr(evaluator.generator, "fake_home", None)
    if fake_home:
        _materialize_env_files(spec, os.path.dirname(fake_home))

    work_dir = spec.scenario.get("resolved_work_dir")
    if work_dir:
        _prepare_work_dir(work_dir, evaluator.generator)

    item = EvalGeminiCliRequest(
        id=str(spec.case_id), payload=json.dumps(spec.scenario))

    run_time = _parse_run_time(spec.run_time_iso)
    errors = _ErrorCapture()
    logging.getLogger().addHandler(errors)
    eval_exc: Optional[Exception] = None
    eval_tb: Optional[str] = None
    eval_outputs: list = []
    scoring_results: list = []
    try:
        eval_outputs, scoring_results = evaluator.evaluate(
            [item], spec.job_id, run_time)
    except Exception as e:
        logging.exception("case: evaluation of %s raised", spec.case_id)
        eval_exc = e
        eval_tb = traceback.format_exc()
    finally:
        logging.getLogger().removeHandler(errors)

    sandbox_dir = getattr(evaluator.generator, "fake_home", None) or fake_home
    if not sandbox_dir and eval_outputs and isinstance(eval_outputs[0], dict):
        sandbox_dir = eval_outputs[0].get("fake_home")
    artifact_uri = _publish_sandbox(config, spec, sandbox_dir, eval_outputs)
    agent_version = getattr(evaluator, "agent_version", None)

    if eval_exc is not None:
        # A crashed case is the one someone will want to debug, so still ship
        # whatever the agent left in its sandbox.
        return {
            "case_id": spec.case_id,
            "agent_results": [],
            "scoring_results": [],
            "agent_version": agent_version,
            "error": f"{type(eval_exc).__name__}: {eval_exc}\n{eval_tb}",
            "artifact_uri": artifact_uri,
        }

    # The evaluator catches an exception raised while running a scenario and
    # only logs it, returning no row. This runner always runs exactly one
    # case, so no row means it failed -- report that, with the error it
    # logged, instead of exiting 0 with nothing (which the orchestrator would
    # count as a success and the case would silently vanish from the run).
    error = None
    if not eval_outputs:
        cause = errors.messages[-1] if errors.messages else (
            "no error was logged; see the case pod's logs")
        error = f"Case {spec.case_id} produced no result row: {cause}"

    return {
        "case_id": spec.case_id,
        "agent_results": eval_outputs,
        "scoring_results": scoring_results,
        # Resolved here, where the generator actually runs: the orchestrator
        # never instantiates one, and reporting records it per run.
        "agent_version": agent_version,
        "error": error,
        "artifact_uri": artifact_uri,
    }


def _gcs_artifacts_config(config: dict) -> Optional[dict]:
    """Returns the `reporting.gcs_artifacts` block this case honours, if any.

    Mirrors `reporting.get_reporters`: a `delegated` block means another
    component owns artifact upload, so the case must not upload either.
    """
    reporting = config.get("reporting") if isinstance(config, dict) else None
    gcs = reporting.get("gcs_artifacts") if isinstance(reporting, dict) else None
    if not isinstance(gcs, dict) or gcs.get("delegated", False):
        return None
    bucket = gcs.get("bucket")
    if not isinstance(bucket, str) or not bucket.strip():
        return None
    return gcs


def _publish_sandbox(
    config: dict,
    spec: EvalCaseSpec,
    fake_home: Optional[str],
    eval_outputs: list,
    bucket_factory=None,
) -> Optional[str]:
    """Uploads this case's sandbox home and updates rows to point at it.

    Clears each row's container-local `fake_home` whether or not GCS upload
    is configured or succeeds, so the eval server's `GcsReporter` never tries
    to zip a pod-local path. Returns the `gs://` URI or None; never raises.
    """
    uri: Optional[str] = None
    gcs = _gcs_artifacts_config(config)
    norm_home = os.path.normpath(fake_home) if fake_home else ""
    is_real_dir = (
        bool(fake_home)
        and not (os.path.islink(fake_home) or os.path.islink(norm_home))
        and os.path.isdir(norm_home)
    )
    if gcs and is_real_dir:
        try:
            from reporting.gcs_artifact import (
                DEFAULT_PATH_PREFIX,
                artifact_blob_name,
                zip_and_upload_dir,
            )

            if bucket_factory is None:
                from google.cloud import storage

                def bucket_factory(name: str):
                    return storage.Client().bucket(name)

            blob_name = artifact_blob_name(
                gcs.get("path_prefix") or DEFAULT_PATH_PREFIX,
                spec.job_id,
                str(spec.case_id),
            )
            uri = zip_and_upload_dir(
                norm_home,
                bucket_factory(gcs["bucket"].strip()),
                blob_name,
                timeout=_SANDBOX_UPLOAD_TIMEOUT_SECONDS,
                max_bytes=_MAX_SANDBOX_ARCHIVE_BYTES,
            )
        except Exception:
            logging.exception("case: failed to publish sandbox %s", fake_home)
            uri = None
    elif gcs:
        logging.warning(
            "case: gcs_artifacts is configured but sandbox %r is missing or "
            "not a real directory; skipping upload",
            fake_home,
        )

    for row in eval_outputs:
        if not isinstance(row, dict):
            continue
        row["fake_home"] = None
        if uri:
            row["artifact_uri"] = uri
    return uri


class _ErrorCapture(logging.Handler):
    """Keeps ERROR-level messages logged while the case runs."""

    def __init__(self) -> None:
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


def _parse_run_time(run_time_iso: str) -> datetime.datetime:
    if run_time_iso:
        try:
            return datetime.datetime.fromisoformat(run_time_iso)
        except ValueError:
            logging.warning(
                "case: unparseable run_time %r; using now()", run_time_iso)
    return datetime.datetime.now()


def _install_sigterm_handler() -> None:
    """Exits promptly on SIGTERM instead of ignoring it as PID 1.

    Linux PID 1 drops SIGTERM when its disposition is SIG_DFL, so a deleted
    case pod keeps running until SIGKILL. Raising SystemExit is not enough
    either: AgentEvaluator uses MPRunner's non-daemon ThreadPoolExecutor, so
    interpreter shutdown would block waiting for the worker thread. Calling
    `os._exit` terminates PID 1 immediately and the container PID namespace
    reaps every child process with it.
    """
    def _on_sigterm(signum, _frame):
        try:
            os.write(2, b"case: received SIGTERM; exiting immediately\n")
        except OSError:
            # Best-effort stderr write in signal context; ignore failures and exit.
            pass
        os._exit(128 + signum)

    signal.signal(signal.SIGTERM, _on_sigterm)


def main(argv: list[str]) -> int:
    _install_sigterm_handler()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case_dir",
        default=os.environ.get("EVALBENCH_CASE_DIR", "/etc/evalbench-case"),
        help="Directory holding the mounted EvalCaseSpec files.",
    )
    args = parser.parse_args(argv)

    _configure_logging()
    # The case config comes from a client, as on the eval server.
    class_loader.restrict_custom_classes()
    netguard.restrict_mcp_tools()
    secretauth.restrict_secret_access()
    enforce_dynamic_dataform_repositories()

    case_id = os.environ.get("EVALBENCH_CASE_ID", "unknown")
    try:
        payload = run_case(args.case_dir)
    except Exception as e:
        logging.exception("case: failed to run eval case")
        _emit(
            {
                "case_id": case_id,
                "agent_results": [],
                "scoring_results": [],
                "error": f"{type(e).__name__}: {e}\n{traceback.format_exc()}",
            }
        )
        return 1

    _emit(payload)
    # Exit non-zero on errors so Kubernetes marks the Job Failed (triggering
    # failed-job retention). `KubernetesJobBackend` ignores `RESULT_BEGIN`
    # payloads from failed Jobs and reports diagnostics from stderr/pod logs;
    # the emitted payload remains available for direct CLI/unit-test runs.
    return 1 if payload.get("error") else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
