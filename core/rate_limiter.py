"""
Rate Limiter, Quota Management, and Exponential Backoff for Google APIs.
"""

from functools import wraps
import random
import time
from typing import Any, Callable, TypeVar
from googleapiclient.errors import HttpError
from core.logger import get_logger

F = TypeVar("F", bound=Callable[..., Any])

# Retryable HTTP status codes and Google error reasons
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
RETRYABLE_REASONS = {
    "rateLimitExceeded",
    "userRateLimitExceeded",
    "quotaExceeded",
    "backendError",
    "internalError",
}


def is_retryable_error(exc: Exception) -> bool:
    """Checks if an exception represents a transient or rate-limit Google API error."""
    if isinstance(exc, HttpError):
        if exc.resp.status in RETRYABLE_STATUS_CODES:
            return True
        # Check details in content/reason
        try:
            content_str = exc.content.decode("utf-8") if isinstance(exc.content, bytes) else str(exc.content)
            for reason in RETRYABLE_REASONS:
                if reason in content_str:
                    return True
        except Exception:
            pass
    # Transient connection errors
    error_str = str(exc).lower()
    if any(term in error_str for term in ["connection reset", "broken pipe", "timeout", "timed out"]):
        return True
    return False


def execute_with_backoff(
    request: Any,
    max_retries: int = 7,
    initial_backoff: float = 2.0,
    max_backoff: float = 64.0,
    jitter: bool = True,
) -> Any:
    """
    Executes a Google API HttpRequest object with automatic exponential backoff.
    """
    logger = get_logger()
    backoff = initial_backoff

    for attempt in range(1, max_retries + 1):
        try:
            return request.execute()
        except Exception as e:
            if not is_retryable_error(e) or attempt == max_retries:
                logger.error(f"API request failed permanently after attempt {attempt}: {e}")
                raise

            sleep_time = min(backoff, max_backoff)
            if jitter:
                sleep_time += random.uniform(0.1, 1.5)

            logger.warning(
                f"[Rate Limit / Transient Error] Attempt {attempt}/{max_retries} failed ({e}). "
                f"Backing off for {sleep_time:.2f}s..."
            )
            time.sleep(sleep_time)
            backoff *= 2.0


def with_backoff(
    max_retries: int = 7,
    initial_backoff: float = 2.0,
    max_backoff: float = 64.0,
    jitter: bool = True,
) -> Callable[[F], F]:
    """Decorator for arbitrary Google API call functions."""
    def decorator(func: F) -> F:
        @wraps(func)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            logger = get_logger()
            backoff = initial_backoff

            for attempt in range(1, max_retries + 1):
                try:
                    return func(*args, **kwargs)
                except Exception as e:
                    if not is_retryable_error(e) or attempt == max_retries:
                        raise

                    sleep_time = min(backoff, max_backoff)
                    if jitter:
                        sleep_time += random.uniform(0.1, 1.5)

                    logger.warning(
                        f"[{func.__name__}] Transient error on attempt {attempt}/{max_retries}: {e}. "
                        f"Retrying in {sleep_time:.2f}s..."
                    )
                    time.sleep(sleep_time)
                    backoff *= 2.0
        return wrapper  # type: ignore
    return decorator
