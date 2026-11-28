"""
Retry engine: run a function, and if it fails with an error we consider
temporary, wait a little and try again, waiting longer each time.

Real websites fail randomly (slow server, dropped connection, a timeout).
Without retries, one hiccup on page 7 of 10 kills the whole job. With
retries, the job survives hiccups and only gives up when something is
genuinely broken.
"""
from __future__ import annotations

import logging
import random
import time
from functools import wraps

logger = logging.getLogger(__name__)


class RetryError(Exception):
    """Raised when every attempt failed. Keeps the facts for debugging."""

    def __init__(self, attempts: int, last_exception: Exception):
        self.attempts = attempts
        self.last_exception = last_exception
        super().__init__(
            f"Failed after {attempts} attempts. Last error: "
            f"{type(last_exception).__name__}: {last_exception}"
        )


def compute_delay(attempt: int, base_delay: float, max_delay: float,
                  jitter: bool = True) -> float:
    """
    How long to wait after failed attempt number `attempt` (1, 2, 3...).

    Exponential backoff: base, base*2, base*4, ... capped at max_delay.
    Jitter adds up to 25% random extra so many jobs do not all retry at
    the exact same moment.
    """
    delay = min(base_delay * (2 ** (attempt - 1)), max_delay)
    if jitter:
        delay += random.uniform(0, delay * 0.25)
    return delay


def retry(max_attempts: int = 3, base_delay: float = 1.0,
          max_delay: float = 30.0, jitter: bool = True,
          exceptions: tuple = (Exception,), sleep=time.sleep):
    """
    Decorator. Retries the wrapped function when it raises one of
    `exceptions`. Any other exception passes straight through, because
    retrying a real bug (like a typo) just wastes time.

    `sleep` can be swapped out so tests run instantly.
    """
    if max_attempts < 1:
        raise ValueError("max_attempts must be at least 1")

    def decorator(func):
        @wraps(func)
        def wrapper(*args, **kwargs):
            last_exc = None
            for attempt in range(1, max_attempts + 1):
                try:
                    return func(*args, **kwargs)
                except exceptions as exc:
                    last_exc = exc
                    if attempt == max_attempts:
                        break
                    delay = compute_delay(attempt, base_delay, max_delay, jitter)
                    logger.warning(
                        "Attempt %d/%d failed (%s: %s). Retrying in %.1fs",
                        attempt, max_attempts, type(exc).__name__, exc, delay,
                    )
                    sleep(delay)
            raise RetryError(max_attempts, last_exc) from last_exc
        return wrapper
    return decorator