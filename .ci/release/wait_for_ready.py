#!/usr/bin/env python3
"""Blocks until the eval server reports ready on /readyz, or the deadline passes.

The eval server answers 200 on /readyz when its gRPC server serves and its
event loop runs (evalbench/util/health.py). The check uses HTTP on the local
machine, so it needs no gRPC identity. It also works for a server that limits
its gRPC callers.

Exit codes:
    0  the server is ready
    1  the deadline passed
"""
import argparse
import os
import sys
import time
import urllib.error
import urllib.request

_DEFAULT_PORT = 8000


def wait(timeout: float, interval: float) -> int:
    port = os.getenv("EVALBENCH_HEALTH_PORT", str(_DEFAULT_PORT))
    url = f"http://127.0.0.1:{port}/readyz"
    # The server is on this machine. Do not send the request to a proxy.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    deadline = time.monotonic() + timeout
    attempt = 0
    last_answer = "no attempt completed"

    print(f"Waiting up to {timeout:.0f}s for {url}")
    while time.monotonic() < deadline:
        attempt += 1
        try:
            with opener.open(url, timeout=interval) as response:
                body = response.read().decode("utf-8", "replace").strip()
            print(f"Ready after {attempt} attempts: {body}")
            return 0
        except urllib.error.HTTPError as e:
            # 503: the server runs, and is not ready.
            body = e.read().decode("utf-8", "replace").strip()
            last_answer = f"HTTP {e.code}: {body}"
        except (OSError, ValueError) as e:
            last_answer = f"{type(e).__name__}: {e}"
        time.sleep(interval)

    print(f"Not ready within {timeout:.0f}s after {attempt} attempts.")
    print(f"Last answer: {last_answer}")
    return 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--timeout", type=float, default=120.0,
                        help="Seconds to wait before giving up.")
    parser.add_argument("--interval", type=float, default=3.0,
                        help="Seconds between attempts and per-attempt "
                             "deadline.")
    args = parser.parse_args()
    return wait(args.timeout, args.interval)


if __name__ == "__main__":
    sys.exit(main())
