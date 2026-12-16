"""Supervisord eventlistener that stops supervisord on PROCESS_STATE_FATAL.

When a managed process fails startup repeatedly (for example, invalid caller
policy settings), supervisord marks it FATAL and stays alive as PID 1. Without
probes—or while waiting on a long startupProbe—Kubernetes keeps the container
running with a dead server. This listener signals SIGTERM to supervisord (the
parent process) so the container exits and enters CrashLoopBackOff immediately.

Note: SIGTERM triggers a graceful supervisord shutdown that exits with code 0
(Linux PID 1 ignores unhandled SIGKILL). Under restartPolicy: Always,
Kubernetes still restarts the pod and enters CrashLoopBackOff, but reports
Reason: Completed with exit code 0, so alerts checking only non-zero exit codes
miss this restart.
"""

import os
import signal
import sys
from typing import BinaryIO, Callable, Optional


def _parse_headers(line: bytes) -> dict[str, str]:
    headers: dict[str, str] = {}
    for token in line.decode("utf-8", errors="replace").split():
        if ":" in token:
            key, value = token.split(":", 1)
            headers[key] = value
    return headers


def _stop_supervisord(
    headers: dict[str, str], payload: bytes, stderr: BinaryIO
) -> None:
    ppid = os.getppid()
    details = payload.decode("utf-8", errors="replace").strip()
    msg = (
        f"exit_on_fatal: received {headers.get('eventname')} ({details}); "
        f"sending SIGTERM to supervisord PID {ppid}\n"
    )
    stderr.write(msg.encode("utf-8"))
    stderr.flush()
    os.kill(ppid, signal.SIGTERM)


def handle_one_event(
    stdin: BinaryIO,
    stdout: BinaryIO,
    stderr: BinaryIO,
    on_fatal: Optional[
        Callable[[dict[str, str], bytes, BinaryIO], None]
    ] = None,
) -> bool:
    """Handles one supervisord eventlistener cycle.

    Returns True to keep listening, or False on EOF or after handling FATAL.
    """
    stdout.write(b"READY\n")
    stdout.flush()

    header_line = stdin.readline()
    if not header_line:
        return False

    headers = _parse_headers(header_line)
    try:
        payload_len = int(headers.get("len", "0"))
    except ValueError:
        payload_len = 0
    payload = stdin.read(payload_len) if payload_len > 0 else b""

    stdout.write(b"RESULT 2\nOK")
    stdout.flush()

    if headers.get("eventname") == "PROCESS_STATE_FATAL":
        handler = _stop_supervisord if on_fatal is None else on_fatal
        handler(headers, payload, stderr)
        return False
    return True


def main() -> None:
    while handle_one_event(
        sys.stdin.buffer, sys.stdout.buffer, sys.stderr.buffer
    ):
        pass


if __name__ == "__main__":
    main()
