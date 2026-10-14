# -*- coding: utf-8 -*-
"""Payout membership classification.

A payout is accounting-ready only when every transaction id in the payout is
classified. Matching two of four members must not clear or settle the payout.
"""

READY_CLASSES = (
    "matched_sale",
    "matched_refund",
    "matched_chargeback",
    "in_store_card_sale",
    "non_order_adjustment",
    "excluded",
)


def _text(value):
    if value in (None, False):
        return ""
    return str(value).strip()


def _terminal_id(payload):
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    extra = data.get("extra_detail") if isinstance(data.get("extra_detail"), dict) else {}
    top = payload.get("extra_detail") if isinstance(payload.get("extra_detail"), dict) else {}
    return payload.get("terminal_id") or extra.get("pos_id") or top.get("pos_id")


def is_proven_in_store_card_sale(payload):
    """True for a successful Paymob terminal card sale.

    Paymob api_source MPOS and integration_type in_store are gateway metadata.
    They do not mean an Odoo POS order. A null merchant order id is not enough.
    Shopify checkout is not this sale. Refunds, voids, pending, and failed
    transactions do not create revenue.
    """
    if not isinstance(payload, dict):
        return False
    if payload.get("pending") or not payload.get("success"):
        return False
    if payload.get("is_refund") or payload.get("is_refunded"):
        return False
    if payload.get("is_void") or payload.get("is_voided"):
        return False
    if _text(payload.get("api_source")).upper() != "MPOS":
        return False
    if _text(payload.get("integration_type")) != "in_store":
        return False
    order = payload.get("order") if isinstance(payload.get("order"), dict) else {}
    if _text(order.get("api_source")).upper() == "SHOPIFY":
        return False
    terminal = _terminal_id(payload)
    if terminal in (None, False, "", 0, "0"):
        return False
    return True


def classify_member(member):
    """Classify one payout transaction. Unknown stays unresolved.

    ``member`` keys:
    sale_order_id, is_refund, is_chargeback, resolution, resolution_reason,
    in_store_card_sale, paymob_transaction_id.
    """
    member = member or {}
    resolution = _text(member.get("resolution"))
    reason = _text(member.get("resolution_reason"))
    if resolution == "excluded":
        return "excluded" if reason else "unresolved"
    if resolution == "non_order_adjustment":
        return "non_order_adjustment" if reason else "unresolved"
    if member.get("is_chargeback"):
        return "matched_chargeback" if member.get("sale_order_id") else "unresolved"
    if member.get("is_refund"):
        return "matched_refund" if member.get("sale_order_id") else "unresolved"
    if member.get("in_store_card_sale"):
        return "in_store_card_sale"
    if member.get("sale_order_id"):
        return "matched_sale"
    return "unresolved"


def posting_block_reason(members, transaction_count):
    """Return a block reason, or an empty string when every member is classified."""
    members = list(members or [])
    if len(members) != int(transaction_count or 0):
        return "membership count does not equal the payout transaction count"
    unresolved = []
    for member in members:
        if classify_member(member) not in READY_CLASSES:
            unresolved.append(member.get("paymob_transaction_id"))
    if unresolved:
        return "unresolved members: %s" % ", ".join(str(txn) for txn in unresolved)
    return ""


def calculated_payout_net(amounts):
    """Paymob net from the fields that make up amount_net.

    ``deposit`` is stored for audit but is not part of amount_net. Adding or
    subtracting it recreates the 2.00–159.31 gap. VAT, delivery, and balance
    transfer stay in the formula so a real unnamed remainder is still visible.
    """
    amounts = amounts or {}

    def money(key):
        value = amounts.get(key)
        if value in (None, "", False):
            return 0.0
        return round(float(value), 2)

    return round(
        money("gross")
        - money("fees")
        - money("refunds")
        - money("chargebacks")
        - money("transfer_fee")
        - money("subscription")
        - money("delivery_fee")
        - money("vat")
        + money("balance_transfer"),
        2,
    )


def classified_members(members):
    """Return only members that are classified. Does not change the input."""
    ready = []
    for member in members or []:
        if classify_member(member) in READY_CLASSES:
            ready.append(dict(member))
    return ready
