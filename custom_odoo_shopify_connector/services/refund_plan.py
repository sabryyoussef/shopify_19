# -*- coding: utf-8 -*-
"""Pure refund decisions for order payloads (no Odoo imports)."""


def status_refund_id(order_ref):
    """Deterministic refund id for a status-only (no refunds array) full refund.

    Lets the credit note be deduplicated like cancel-<id> so re-polling a
    refunded order never reverses the same invoice twice.
    """
    ref = str(order_ref or "").strip()
    if not ref:
        raise ValueError("order reference required for a status refund id")
    return "status-refunded-%s" % ref


def order_payload_refund_action(financial_status, has_refunds, already_processed):
    """Return "per_refund", "full_reversal" or "none"."""
    if has_refunds:
        return "per_refund"
    if (financial_status or "").strip().lower() != "refunded":
        return "none"
    return "none" if already_processed else "full_reversal"


def _r2(value):
    return round(float(value or 0.0) + 0.0, 2)


def refund_transactions_amount(refund_payload):
    """Sum successful Shopify refund transactions, or None when absent."""
    txns = (refund_payload or {}).get("transactions") or []
    total, seen = 0.0, False
    for txn in txns:
        txn = txn or {}
        if (txn.get("kind") or "").lower() != "refund":
            continue
        if (txn.get("status") or "success").lower() != "success":
            continue
        try:
            total += float(txn.get("amount") or 0.0)
            seen = True
        except (TypeError, ValueError):
            continue
    return _r2(total) if seen else None


def plan_credit_amount(invoice_total, prior_credited, requested=None, tolerance=0.005):
    """Decide the next credit note so cumulative credits never exceed the invoice.

    Returns ``(action, amount)``; action is one of
    ``full`` (first credit, reverse whole invoice), ``amount`` (credit only
    ``amount``), ``none`` (nothing left), ``exceeds`` (requested is more than
    what remains: send to review, never cap silently).
    """
    invoice_total = _r2(invoice_total)
    prior = _r2(prior_credited)
    remaining = _r2(invoice_total - prior)
    if remaining <= tolerance:
        return "none", 0.0
    if requested is None:
        return ("full", invoice_total) if prior <= tolerance else ("amount", remaining)
    requested = _r2(requested)
    if requested <= tolerance:
        return "none", 0.0
    if requested > remaining + tolerance:
        return "exceeds", remaining
    if prior <= tolerance and abs(requested - invoice_total) <= tolerance:
        return "full", invoice_total
    return "amount", requested
