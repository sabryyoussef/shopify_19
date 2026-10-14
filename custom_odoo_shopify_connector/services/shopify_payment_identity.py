# -*- coding: utf-8 -*-
"""Shopify payment identity helpers.

The Paymob Accept receipt does not include the Paymob transaction id.
Shopify's Order Transactions API returns ``payment_id``, repeated in
``receipt.payment_id``. For Paymob that value is the Paymob merchant_order_id.
"""


def _text(value):
    if value in (None, False):
        return ""
    return str(value).strip()


def sale_payment_transactions(transactions):
    """Successful Shopify sale transactions that carry a payment reference.

    Refunds, failures, and rows without ``payment_id`` are ignored.
    Each external payment id is returned once, in first-seen order.
    """
    found = []
    seen = set()
    for txn in transactions or []:
        if not isinstance(txn, dict):
            continue
        if _text(txn.get("kind")).lower() != "sale":
            continue
        if _text(txn.get("status")).lower() != "success":
            continue
        receipt = txn.get("receipt") if isinstance(txn.get("receipt"), dict) else {}
        external_id = _text(txn.get("payment_id")) or _text(receipt.get("payment_id"))
        if not external_id or external_id in seen:
            continue
        seen.add(external_id)
        found.append(
            {
                "external_payment_id": external_id,
                "shopify_transaction_id": _text(txn.get("id")),
                "kind": "sale",
                "status": "success",
                "amount": _text(txn.get("amount")),
                "gateway": _text(txn.get("gateway")),
            }
        )
    return found


def transactions_for_order(store, sale_order, order_data, logger=None):
    """Return Shopify transactions, fetching them when the payload has no payment id.

    Only Paymob orders are fetched. The request is read-only. A failure leaves
    the payload transactions unchanged so import can continue.
    """
    txns = (order_data or {}).get("transactions") or []
    if sale_payment_transactions(txns):
        return txns
    names = (order_data or {}).get("payment_gateway_names") or []
    if isinstance(names, str):
        names = [names]
    gateway_text = " ".join(str(name) for name in names)
    gateway_text = "%s %s" % (gateway_text, getattr(sale_order, "shopify_payment_gateway", "") or "")
    if "paymob" not in gateway_text.lower():
        return txns
    shopify_order_id = getattr(sale_order, "shopify_order_id", None)
    if not shopify_order_id or not store or not hasattr(store, "_get_api_client"):
        return txns
    try:
        api = store._get_api_client()
        payload = api._request("GET", "/orders/%s/transactions.json" % shopify_order_id)
    except Exception:
        if logger:
            logger.warning(
                "Shopify payment reference lookup failed for order %s",
                getattr(sale_order, "name", shopify_order_id),
                exc_info=True,
            )
        return txns
    return (payload or {}).get("transactions") or []
