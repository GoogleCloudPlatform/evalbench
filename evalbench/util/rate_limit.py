import logging
import time

from threading import Semaphore
from typing import Tuple, Any


class ResourceExhaustedError(Exception):
    pass


def rate_limit(
    query: Tuple,
    execution_method,
    execs_per_minute: int | float | None,
    semaphore: Semaphore | None,
    max_attempts: int | None,
) -> Any:
    has_qpm_limit = (
        isinstance(execs_per_minute, (int, float))
        and not isinstance(execs_per_minute, bool)
        and execs_per_minute > 0
    )
    attempts_limit = max(1, int(max_attempts or 1))

    result = None
    if has_qpm_limit:
        semaphore.acquire()
    try:
        attempt = 1
        while attempt <= attempts_limit:
            try:
                result = execution_method(*query)
                break
            except ResourceExhaustedError:
                if attempt >= attempts_limit:
                    raise
                # exponentially backoff 10s, 20s, ...
                time.sleep(5 * (2 ** (attempt)))
                attempt += 1
        if has_qpm_limit:
            time.sleep(60 / execs_per_minute)
        return result
    finally:
        if has_qpm_limit:
            semaphore.release()
