import os
import subprocess
import sys
from typing import Iterable, Mapping, Optional
from absl import logging

SCRIPT_ENV_VARS_SETTING = "EVALBENCH_SCRIPT_ENV_VARS"

# Base environment variables forwarded to setup and teardown scripts in server
# mode. Extra names can be added with EVALBENCH_SCRIPT_ENV_VARS.
#
# This allowlist reduces accidental leaks (such as `env` or `set -x` output in
# logs). It does not isolate untrusted scripts: scripts run with the same UID
# and PID namespace as the server and can still read `/proc/$PPID/environ` or
# `/proc/1/environ`.
DEFAULT_SERVER_SCRIPT_ENV_VARS: frozenset[str] = frozenset({
    "PATH",
    "HOME",
    "VIRTUAL_ENV",
    "PYTHONPATH",
    "PROTOCOL_BUFFERS_PYTHON_IMPLEMENTATION",
    "CLOUDSDK_CONFIG",
    "GCLOUD_CONFIG",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "EVAL_GCP_PROJECT_ID",
    "EVAL_GCP_PROJECT_REGION",
    "UV_CACHE_DIR",
    "TMPDIR",
    "LANG",
    "LC_ALL",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "no_proxy",
})


def server_script_env_names(
    environ: Optional[Mapping[str, str]] = None,
) -> frozenset[str]:
    """Returns environment variable names forwarded to scripts in server mode.

    Starts from `DEFAULT_SERVER_SCRIPT_ENV_VARS` and adds any comma-separated
    names configured in `EVALBENCH_SCRIPT_ENV_VARS`.

    Filtering the subprocess environment prevents accidental exposure in logs
    (for example `env` or `set -x`). It is not a security boundary against
    untrusted scripts sharing the server UID and PID namespace.
    """
    env = os.environ if environ is None else environ
    raw = env.get(SCRIPT_ENV_VARS_SETTING, "")
    extra = frozenset(name.strip() for name in raw.split(",") if name.strip())
    return DEFAULT_SERVER_SCRIPT_ENV_VARS | extra


def build_script_env(
    environ: Mapping[str, str],
    allowed_env_names: Optional[Iterable[str]] = None,
    env_updates: Optional[Mapping[str, str]] = None,
) -> dict[str, str]:
    """Builds the subprocess environment for `run_script`.

    When `allowed_env_names` is None (CLI mode), copies `environ` in full.
    When `allowed_env_names` is provided (server mode), copies only variables
    whose names appear in `allowed_env_names`, then merges `env_updates`.
    """
    if allowed_env_names is None:
        env = dict(environ)
    else:
        allowed = set(allowed_env_names)
        env = {k: v for k, v in environ.items() if k in allowed}
    if env_updates:
        env.update(env_updates)
    return env


def run_script(
    script_path: str,
    session_dir: str,
    label: str = "script",
    env_updates: dict = None,
    allowed_env_names: Optional[Iterable[str]] = None,
) -> int:
    """Runs a shell script, capturing and logging all output to stdout and a file.

    Args:
        script_path: The full path to the shell script file.
        session_dir: The directory where log output should be written.
        label: A descriptive name for the script (e.g. 'setup') to use in the log filename.
        env_updates: Optional dictionary of environment variables to merge
                     into the script's environment.
        allowed_env_names: Optional allowlist of environment variable names to
                           copy from `os.environ`. When None, copies all of
                           `os.environ` (CLI behavior). Filtering prevents
                           accidental leaks (such as `env` or `set -x` in logs)
                           and does not isolate untrusted scripts that share
                           the server UID and PID namespace.

    Returns:
        The return code of the process, or -1 if execution failed.
    """
    if not os.path.exists(script_path):
        logging.error(f"Cannot run script: '{script_path}' not found.")
        return -1

    # Ensure the session directory exists
    try:
        os.makedirs(session_dir, exist_ok=True)
    except Exception as e:
        logging.error(f"Failed to create session directory '{session_dir}': {e}")
        return -1

    log_file_path = os.path.join(session_dir, f"{label}_execution.log")

    logging.info(f"--- Executing {label} script: {script_path} ---")
    logging.info(f"--- Capturing output to: {log_file_path} ---")

    try:
        with open(log_file_path, "w", encoding="utf-8") as log_file:

            env = build_script_env(
                os.environ,
                allowed_env_names=allowed_env_names,
                env_updates=env_updates,
            )

            # Use bash explicitly to execute the shell script
            # Merge stderr into stdout using STDOUT so all outputs are chronologically interleaved
            process = subprocess.Popen(
                ["bash", script_path, session_dir],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                env=env,
                bufsize=1,  # line buffered
            )

            # Stream output live as it is generated by the subprocess
            if process.stdout:
                for line in process.stdout:
                    # Write line directly to sys.stdout stream so it appears in application logs
                    sys.stdout.write(line)
                    sys.stdout.flush()

                    # Save line to the target file in the session directory
                    log_file.write(line)
                    log_file.flush()

            process.wait()

            final_msg = f"\n--- {label} script finished with return code: {process.returncode} ---\n"
            sys.stdout.write(final_msg)
            sys.stdout.flush()
            log_file.write(final_msg)

            if process.returncode != 0:
                logging.error(f"{label} script execution failed with return code {process.returncode}")
            else:
                logging.info(f"{label} script execution completed successfully.")

            return process.returncode

    except Exception as e:
        error_msg = f"Exception encountered running {label} script: {str(e)}"
        logging.exception(error_msg)
        # Attempt fallback write to the log file if we had write permissions issues previously
        try:
            with open(log_file_path, "a", encoding="utf-8") as log_file:
                log_file.write(f"\nFATAL SYSTEM ERROR: {error_msg}\n")
        except Exception as fallback_err:
            logging.debug("Failed to record fatal error to fallback log: %s", fallback_err)
        return -1
