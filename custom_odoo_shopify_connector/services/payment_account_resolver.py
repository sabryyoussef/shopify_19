# -*- coding: utf-8 -*-
"""Resolve collection / clearing accounts from payment context (no hardcoded IDs).

Pure-Python classification and account selection for WP1060 Posta shipping fees.
Odoo models call ``build_order_payment_context`` with structured dicts from the DB.
"""

from . import izone_finance_core as core

PAY_COD = "cod"
PAY_SHOPIFY_PREPAID = "shopify_prepaid"
PAY_PAYMOB = "paymob"
PAY_BANK = "bank"
PAY_MANUAL = "manual"
PAY_UNKNOWN = "unknown"
PAY_MIXED = "mixed"
PAY_PARTIAL = "partial"

_RESOLUTION_OK = "ok"
_RESOLUTION_REVIEW = "review"
_RESOLUTION_MISSING = "missing_config"

_PAYMENT_METHODS = frozenset(
    {
        PAY_COD,
        PAY_SHOPIFY_PREPAID,
        PAY_PAYMOB,
        PAY_BANK,
        PAY_MANUAL,
        PAY_UNKNOWN,
        PAY_MIXED,
        PAY_PARTIAL,
    }
)


def classify_gateway(gateway_type=None, payment_code=None, shopify_gateway_name=None):
    """Map gateway metadata to a supported payment method."""
    code = " ".join(
        str(x or "").lower()
        for x in (payment_code, shopify_gateway_name)
    )
    gt = str(gateway_type or "unknown").lower()
    if gt == "cod" or "cod" in code or "cash on delivery" in code or "cash_on_delivery" in code:
        return PAY_COD
    if gt == "bank" or "instapay" in code or "bank_transfer" in code:
        return PAY_BANK
    if gt == "online":
        if "paymob" in code:
            return PAY_PAYMOB
        return PAY_SHOPIFY_PREPAID
    if gt == "manual":
        return PAY_MANUAL
    if "paymob" in code:
        return PAY_PAYMOB
    if "shopify" in code or "card" in code or "paypal" in code:
        return PAY_SHOPIFY_PREPAID
    return PAY_UNKNOWN


def classify_order_payments(gateway_rows, shopify_gateway_name=None):
    """Classify when multiple gateway rows or ambiguous signals exist.

    ``gateway_rows`` is a list of dicts with keys:
    gateway_type, payment_code, weight (optional float 0..1).
    """
    if not gateway_rows:
        method = classify_gateway(shopify_gateway_name=shopify_gateway_name)
        if method == PAY_UNKNOWN:
            return PAY_UNKNOWN, _RESOLUTION_REVIEW, "no_gateway_rows"
        return method, _RESOLUTION_OK, "shopify_name_only"

    methods = []
    weights = []
    for row in gateway_rows:
        method = classify_gateway(row.get("gateway_type"), row.get("payment_code"))
        methods.append(method)
        weights.append(core.to_float(row.get("weight"), 1.0))
    unique = sorted(set(methods))
    if len(unique) == 1:
        if unique[0] in (PAY_UNKNOWN,):
            return PAY_UNKNOWN, _RESOLUTION_REVIEW, "unknown_gateway_type"
        return unique[0], _RESOLUTION_OK, "single_gateway"
    if len(unique) > 1:
        nonzero = [w for w in weights if w > 0]
        if nonzero and max(nonzero) < 1.0:
            return PAY_PARTIAL, _RESOLUTION_REVIEW, "partial_payment_weights"
        return PAY_MIXED, _RESOLUTION_REVIEW, "multiple_payment_methods"
    return PAY_UNKNOWN, _RESOLUTION_REVIEW, "unclassified"


def resolve_collection_account_id(payment_method, finance_config, gateway_default_account_id=None):
    """Return account id for crediting carrier fee against the payment clearing side.

    ``finance_config`` is a plain dict mirroring ``shopify.finance.config`` fields.
    """
    if payment_method in (PAY_MIXED, PAY_PARTIAL, PAY_UNKNOWN):
        return {
            "status": _RESOLUTION_REVIEW,
            "account_id": None,
            "payment_method": payment_method,
            "reason": "ambiguous_payment",
        }
    field_by_method = {
        PAY_COD: "cod_collection_account_id",
        PAY_SHOPIFY_PREPAID: "shopify_prepaid_collection_account_id",
        PAY_PAYMOB: "paymob_clearing_account_id",
        PAY_BANK: "shopify_prepaid_collection_account_id",
        PAY_MANUAL: "shopify_prepaid_collection_account_id",
    }
    field = field_by_method.get(payment_method)
    if not field:
        return {
            "status": _RESOLUTION_REVIEW,
            "account_id": None,
            "payment_method": payment_method,
            "reason": "unsupported_method",
        }
    account_id = finance_config.get(field)
    if account_id:
        return {
            "status": _RESOLUTION_OK,
            "account_id": int(account_id),
            "payment_method": payment_method,
            "reason": field,
        }
    if payment_method == PAY_COD and gateway_default_account_id:
        return {
            "status": _RESOLUTION_OK,
            "account_id": int(gateway_default_account_id),
            "payment_method": payment_method,
            "reason": "cod_journal_default_account",
        }
    return {
        "status": _RESOLUTION_MISSING,
        "account_id": None,
        "payment_method": payment_method,
        "reason": "missing_%s" % field,
    }


def build_order_payment_context(
    *,
    finance_config,
    gateway_rows=None,
    shopify_gateway_name=None,
    gateway_default_account_id=None,
):
    """Full resolution payload for one sale order."""
    method, class_status, class_reason = classify_order_payments(
        gateway_rows or [], shopify_gateway_name=shopify_gateway_name
    )
    collection = resolve_collection_account_id(
        method, finance_config or {}, gateway_default_account_id=gateway_default_account_id
    )
    status = class_status
    if collection["status"] == _RESOLUTION_MISSING:
        status = _RESOLUTION_MISSING
    elif collection["status"] == _RESOLUTION_REVIEW and status == _RESOLUTION_OK:
        status = _RESOLUTION_REVIEW
    return {
        "payment_method": method,
        "status": status,
        "class_reason": class_reason,
        "collection_account_id": collection.get("account_id"),
        "collection_reason": collection.get("reason"),
    }