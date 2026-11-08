# -*- coding: utf-8 -*-
"""Shopify sale transactions for tests (payment_id required for Paymob evidence)."""


def sale_payment_transaction(txn_id, amount, payment_id=None):
    """Build a Shopify sale txn that satisfies sale_payment_transactions()."""
    payment_id = payment_id or "pay-%s" % txn_id
    return {
        "id": txn_id,
        "kind": "sale",
        "status": "success",
        "amount": "%.2f" % float(amount),
        "payment_id": payment_id,
        "receipt": {"payment_id": payment_id},
    }


def enrich_sale_transactions(transactions):
    """Return transactions with payment_id when only legacy id/amount were set."""
    out = []
    for txn in transactions or []:
        if not isinstance(txn, dict):
            continue
        row = dict(txn)
        if not row.get("payment_id"):
            pid = row.get("id")
            if pid:
                row.setdefault("payment_id", "pay-%s" % pid)
                row.setdefault("receipt", {"payment_id": row["payment_id"]})
        out.append(row)
    return out
