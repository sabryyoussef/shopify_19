# -*- coding: utf-8 -*-
"""Pure helpers: data errors that need a human review instead of a retry."""

REVIEW_CODES = (
    "ambiguous_product_sku",
    "archived_product_sku",
    "ambiguous_partner_phone",
    "refund_exceeds_invoice",
)


def review_code(error):
    """Return the review code carried by an error/message, or "".

    These errors are deterministic (same data -> same failure), so retrying
    them only loops; the line must go to review with a clear reason.
    """
    text = str(error or "")
    for code in REVIEW_CODES:
        if code in text:
            return code
    return ""


def failure_vals(error_text, retry_count, max_retries, code):
    """Return the state decision for a failed queue line.

    ``(state, needs_review, retry)``: review codes fail immediately with no retry.
    """
    if code:
        return "failed", True, False
    if retry_count < max_retries:
        return "pending", False, True
    return "failed", False, False
