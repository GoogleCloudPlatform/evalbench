import os
import signal
import subprocess
import sys
import threading
from typing import Optional
from absl import logging

# run_script returns this code if the script ran for longer than the timeout.
# A script cannot return it. An exit status is 0 to 255, and a script that a
# signal stopped gives -1 to -64.
TIMEOUT_RETURN_CODE = -124

# Seconds between SIGTERM and SIGKILL for a script that timed out.
_KILL_GRACE_SECONDS = 5.0


def _signal_script(process: subprocess.Popen, force: bool) -> bool:
    """Signals the script and its child processes. Returns False if none are left."""
    try:
        if hasattr(os, "killpg"):
            # The script is the leader of its own process group.
            os.killpg(
                process.pid, signal.SIGKILL if force else signal.SIGTERM)
        elif force:
            process.kill()  # Windows has no process groups: the script only.
        else:
            process.terminate()
        return True
    except OSError:
        return False


def _kill_on_timeout(
    process: subprocess.Popen,
    state_lock: threading.Lock,
    state: dict,
    finished: threading.Event,
) -> None:
    """Stops a script that used all of its timeout. Runs on a timer thread."""
    with state_lock:
        if state["finished"]:
            return
        state["timed_out"] = True
        if not _signal_script(process, force=False):
            state["timed_out"] = False
            return
    if not finished.wait(_KILL_GRACE_SECONDS):
        with state_lock:
            if not state["finished"]:
                _signal_script(process, force=True)


def _wait_without_reaping(process: subprocess.Popen) -> None:
    """Waits for `process` to exit without reaping its PID when supported.

    Keeping the zombie un-reaped until `state["finished"]` is set prevents the
    OS from recycling `process.pid` before `_kill_on_timeout` stops signaling.
    """
    if (
        isinstance(process.pid, int)
        and hasattr(os, "waitid")
        and hasattr(os, "P_PID")
        and hasattr(os, "WNOWAIT")
    ):
        try:
            os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOWAIT)
            return
        except ChildProcessError:
            return
    process.wait()


def _terminate_and_reap(process: subprocess.Popen, own_group: bool) -> None:
    """Stops a still-running script (escalating to SIGKILL) and reaps it."""
    if process.poll() is None:
        if own_group:
            _signal_script(process, force=False)
        else:
            try:
                process.terminate()
            except OSError as terminate_err:
                # Best-effort cleanup if the process already exited.
                logging.debug(
                    "Ignoring terminate error during cleanup: %s",
                    terminate_err,
                )
        try:
            process.wait(timeout=_KILL_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            if own_group:
                _signal_script(process, force=True)
            else:
                try:
                    process.kill()
                except OSError as kill_err:
                    # Best-effort cleanup if the process already exited.
                    logging.debug(
                        "Ignoring kill error during cleanup: %s", kill_err
                    )
            process.wait()
    elif process.returncode is None:
        process.wait()


def run_script(
    script_path: str,
    session_dir: str,
    label: str = "script",
    env_updates: dict = None,
    timeout_seconds: Optional[float] = None,
) -> int:
    """Runs a shell script, capturing and logging all output to stdout and a file.

    Args:
        script_path: The full path to the shell script file.
        session_dir: The directory where log output should be written.
        label: A descriptive name for the script (e.g. 'setup') to use in the log filename.
        env_updates: Optional dictionary of environment variables to merge
                     into the script's environment.
        timeout_seconds: Optional time limit. At the limit, the script and its
                         child processes get SIGTERM, then SIGKILL. A child
                         that starts its own session (setsid) is not stopped.

    Returns:
        The return code of the process, TIMEOUT_RETURN_CODE if the script
        timed out, or -1 if execution failed.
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

            env = os.environ.copy()
            if env_updates:
                env.update(env_updates)

            # With a timeout, the script leads its own process group, so the
            # timeout can stop the script and its child processes together.
            # Without a timeout, the script stays in the group of the caller.
            own_group = timeout_seconds is not None

            # Use bash explicitly to execute the shell script
            # Merge stderr into stdout using STDOUT so all outputs are chronologically interleaved
            process = subprocess.Popen(
                ["bash", script_path, session_dir],
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                bufsize=1,  # line buffered
                start_new_session=own_group,
            )

            state_lock = threading.Lock()
            state = {"finished": False, "timed_out": False}
            finished = threading.Event()
            timer = None
            if own_group:
                timer = threading.Timer(
                    timeout_seconds, _kill_on_timeout,
                    args=(process, state_lock, state, finished))
                timer.daemon = True
                timer.start()

            try:
                # Stream output live as it is generated by the subprocess
                if process.stdout:
                    for line in process.stdout:
                        # Write line directly to sys.stdout stream so it appears in application logs
                        sys.stdout.write(line)
                        sys.stdout.flush()

                        # Save line to the target file in the session directory
                        log_file.write(line)
                        log_file.flush()

                if own_group:
                    _wait_without_reaping(process)
                else:
                    process.wait()
            finally:
                if process.stdout:
                    try:
                        process.stdout.close()
                    except OSError as close_err:
                        # Best-effort cleanup if the pipe already closed.
                        logging.debug(
                            "Ignoring stdout close error during cleanup: %s",
                            close_err,
                        )
                with state_lock:
                    state["finished"] = True
                    finished.set()
                if timer:
                    timer.cancel()
                    timer.join()
                _terminate_and_reap(process, own_group)

            if state["timed_out"]:
                final_msg = f"\n--- {label} script timed out after {timeout_seconds:g}s and was killed ---\n"
                sys.stdout.write(final_msg)
                sys.stdout.flush()
                log_file.write(final_msg)
                logging.error(f"{label} script timed out after {timeout_seconds:g}s and was killed")
                return TIMEOUT_RETURN_CODE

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
