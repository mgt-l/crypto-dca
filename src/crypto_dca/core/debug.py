"""Debug messages about requests, shown with --verbose."""

import logging
import time
from collections.abc import Generator
from contextlib import contextmanager

logger = logging.getLogger(__name__)


@contextmanager
def log_request(service: str, operation: str) -> Generator[None]:
    """Log how long a request took, and the type of its error.

    Error messages are left out, because they can contain keys and signed URLs.
    """
    start = time.monotonic()
    result = "reply"
    try:
        yield
    except BaseException as error:  # including Ctrl-C, after which there was no reply
        result = type(error).__name__
        raise
    finally:
        duration = time.monotonic() - start
        logger.debug(f"[debug] {service} {operation}: {result} after {duration:.2f} s")
