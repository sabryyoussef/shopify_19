import random
import re
from datetime import timedelta

from odoo import fields
from odoo.tools import config


TRANSIENT_HTTP_STATUS_CODES = {408, 409, 423, 425, 429, 500, 502, 503, 504}
_HTTP_ERROR_RE = re.compile(r"Shopify API error\s+(\d+)\s*:")


# WP1-F2: DB concurrency conflicts that succeed when retried in a FRESH transaction.
_DB_CONFLICT_CLASS_NAMES = {
    "SerializationFailure",        # psycopg2.errors 40001
    "DeadlockDetected",            # 40P01
    "TransactionRollbackError",    # psycopg2.extensions base class of the above
    "ShopifyOrderConcurrentImport",  # WP1: conflicting row committed but not visible in snapshot
}
_DB_CONFLICT_PGCODES = {"40001", "40P01"}


def is_db_concurrency_conflict(exc):
    """True when exc (or its cause/context chain) is a retryable concurrency
    conflict. The current transaction must be rolled back; a retry in a new
    transaction is expected to succeed."""
    seen = set()
    cur = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if any(k.__name__ in _DB_CONFLICT_CLASS_NAMES for k in type(cur).__mro__):
            return True
        if getattr(cur, "pgcode", None) in _DB_CONFLICT_PGCODES:
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def classify_exception(exc):
    """Return transient flag + parsed metadata for an exception."""
    message = str(exc or "")
    status_code = None
    match = _HTTP_ERROR_RE.search(message)
    if match:
        try:
            status_code = int(match.group(1))
        except Exception:
            status_code = None

    lowered = message.lower()
    transient_by_message = any(
        token in lowered
        for token in (
            "timeout",
            "timed out",
            "temporarily unavailable",
            "connection reset",
            "connection aborted",
            "connection refused",
            "try again",
            "rate limit",
            "too many requests",
            "proxy error",
            "bad gateway",
            "gateway timeout",
            "service unavailable",
        )
    )
    transient = (
        status_code in TRANSIENT_HTTP_STATUS_CODES
        or transient_by_message
        or is_db_concurrency_conflict(exc)
    )
    return transient, status_code, message


def testing_fast_retry_enabled():
    """Odoo --test-enable runs: avoid multi-minute HTTP backoff stalls."""
    return bool(config.get("test_enable"))


def backoff_seconds(attempt, base_seconds=30, max_seconds=1800, jitter_seconds=10):
    """Exponential backoff with bounded jitter."""
    if testing_fast_retry_enabled():
        return 0
    safe_attempt = max(1, int(attempt or 1))
    delay = min(max_seconds, base_seconds * (2 ** (safe_attempt - 1)))
    if jitter_seconds:
        delay += random.randint(0, jitter_seconds)
    return int(delay)


def next_retry_at(attempt, base_seconds=30, max_seconds=1800, jitter_seconds=10):
    """Return Odoo datetime for next retry."""
    delay = backoff_seconds(
        attempt=attempt,
        base_seconds=base_seconds,
        max_seconds=max_seconds,
        jitter_seconds=jitter_seconds,
    )
    return fields.Datetime.now() + timedelta(seconds=delay)

