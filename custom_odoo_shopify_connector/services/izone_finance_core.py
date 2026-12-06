# -*- coding: utf-8 -*-
"""Pure-Python core rules for iZone finance / stock reconciliation.

This module deliberately has NO Odoo imports so every business rule can be
unit-tested with plain ``python -m unittest`` / ``pytest`` without a database.
Odoo models in ``models/izone_*.py`` call these helpers.

Covered rules:
- amount reconciliation (original vs collected, difference, status)
- idempotency keys for external events / generated accounting documents
- Shopify / Paymob order-reference normalization and candidate matching
- credit-note / adjustment category selection (A: Paymob discount,
  B: Paymob commission, C: carrier shipping-fee difference)
- shipment outcome normalization + undelivered shipping treatment
- gift box component multiplication, availability and kit availability
- historical import period split + row dedupe + summary
- closing inventory SKU normalization, duplicate detection, matching and
  adjustment computation
"""

import csv
import hashlib
import io
import json
import math
import re
from collections import Counter, OrderedDict
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal

# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------

DEFAULT_ROUNDING = 0.01

POSTA_NEGATIVE_FEE_MESSAGE = (
    "The carrier reported a negative shipping fee. "
    "Use an approved finance correction before posting an entry."
)


def to_float(value, default=0.0):
    """Parse numbers from API/CSV values ("1,234.50", " 12 ", None)."""
    if value is None:
        return default
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        if isinstance(value, float) and (math.isnan(value) or math.isinf(value)):
            return default
        return float(value)
    text = str(value).strip().replace(",", "")
    if not text:
        return default
    try:
        result = float(text)
    except (TypeError, ValueError):
        return default
    if math.isnan(result) or math.isinf(result):
        return default
    return result


def round_money(value, rounding=DEFAULT_ROUNDING):
    """Round half-up to the currency rounding (default 0.01)."""
    step = Decimal(str(rounding or DEFAULT_ROUNDING))
    quantized = (Decimal(str(to_float(value))) / step).quantize(
        Decimal("1"), rounding=ROUND_HALF_UP
    ) * step
    return float(quantized)


def is_zero(value, rounding=DEFAULT_ROUNDING):
    return abs(round_money(value, rounding)) < (rounding or DEFAULT_ROUNDING) / 2.0


def make_idempotency_key(*parts):
    """Stable key from ordered parts. Empty/None parts are rejected.

    Keys look like ``paymob:txn:123`` and stay human-readable; very long keys
    are shortened with a sha1 suffix so they fit an indexed Char column.
    """
    clean = []
    for part in parts:
        if part is None:
            raise ValueError("idempotency key part may not be None")
        text = str(part).strip()
        if not text:
            raise ValueError("idempotency key part may not be empty")
        clean.append(text.lower())
    key = ":".join(clean)
    if len(key) > 180:
        digest = hashlib.sha1(key.encode("utf-8")).hexdigest()
        key = key[:130] + ":" + digest
    return key


# ---------------------------------------------------------------------------
# Requirement 1 — Paymob amount reconciliation
# ---------------------------------------------------------------------------

RECON_MATCH = "match"
RECON_SHORT = "short"  # gross customer payment < original
RECON_OVER = "over"  # gross customer payment > original


def resolve_paymob_amounts(
    amount=None,
    fee_amount=None,
    net_amount=None,
    gross_amount=None,
    amount_is_net=False,
    rounding=DEFAULT_ROUNDING,
):
    """Resolve Paymob gross / fee / net into three consistent amounts.

    Required business rule:
      Gross Customer Payment = Net Paymob Settlement + Paymob Fees

    Paymob Accept ``amount_cents`` is the **gross** customer payment. The
    mirror stores ``amount`` (gross), ``fee_amount``, ``net_amount``.

    Callers may also pass only net + fee (common settlement view). In that
    case gross is reconstructed as net + fee so the fee is never treated as
    a customer short-payment / discount.

    Returns ``{gross, fee, net}`` (all rounded).
    """
    fee = round_money(abs(to_float(fee_amount)), rounding)

    def _present(value):
        return value is not None and value is not False and str(value).strip() != ""

    explicit_gross = _present(gross_amount)
    explicit_net = _present(net_amount)
    has_amount = _present(amount)

    if explicit_gross:
        gross = round_money(gross_amount, rounding)
        net = round_money(net_amount, rounding) if explicit_net else round_money(gross - fee, rounding)
    elif amount_is_net and has_amount:
        net = round_money(amount, rounding)
        gross = round_money(net + fee, rounding)
    elif explicit_net and (amount_is_net or not has_amount):
        net = round_money(net_amount, rounding)
        gross = round_money(net + fee, rounding)
    elif has_amount:
        # Default Paymob Accept shape: amount is GROSS customer payment.
        gross = round_money(amount, rounding)
        net = round_money(net_amount, rounding) if explicit_net else round_money(gross - fee, rounding)
    elif explicit_net:
        net = round_money(net_amount, rounding)
        gross = round_money(net + fee, rounding)
    else:
        gross = 0.0
        net = 0.0

    return {"gross": gross, "fee": fee, "net": net}


def amount_reconciliation(original, collected, rounding=DEFAULT_ROUNDING):
    """Compare the Shopify/Odoo order total with the **gross** customer payment.

    ``collected`` must be the gross amount the customer paid (NOT the net
    Paymob settlement after fees). Paymob commission is handled separately
    and must never appear here as a short payment.

    ``difference`` = original - gross (positive => customer paid less).
    """
    original = round_money(original, rounding)
    collected = round_money(collected, rounding)
    difference = round_money(original - collected, rounding)
    if is_zero(difference, rounding):
        status = RECON_MATCH
        difference = 0.0
    elif difference > 0:
        status = RECON_SHORT
    else:
        status = RECON_OVER
    return {
        "original": original,
        "collected": collected,
        "difference": difference,
        "status": status,
    }


def paymob_payment_baseline(
    amount_total,
    shopify_order_total=None,
    invoice_total=None,
    rounding=DEFAULT_ROUNDING,
):
    """Payment obligation baseline for Paymob reconciliation.

    Prefer posted invoice / current Odoo total when the stored Shopify
    ``total_price`` snapshot is stale (common after Shopify edits where
    ``amount_total`` was corrected but ``shopify_order_total`` was not).
    """
    odoo = round_money(amount_total or 0.0, rounding)
    invoice = round_money(invoice_total or 0.0, rounding) if invoice_total else 0.0
    shopify = (
        round_money(shopify_order_total or 0.0, rounding)
        if shopify_order_total not in (None, False, "")
        else 0.0
    )
    if invoice > 0:
        return invoice
    if odoo > 0 and shopify > odoo + rounding:
        return odoo
    if shopify > 0:
        return shopify
    return odoo


def reconcile_paymob_order_transactions(baseline, gross_collected_list, rounding=DEFAULT_ROUNDING):
    """Reconcile one or more Paymob captures against a single order obligation.

  Multiple successful captures must be compared in aggregate (sum of gross
    customer payments) to avoid false per-transaction mismatches.

    ``difference`` on each row is for display: with multiple captures only
    the last row carries the order-level residual; others are zero.
    """
    baseline = round_money(baseline or 0.0, rounding)
    grosses = [round_money(g, rounding) for g in (gross_collected_list or [])]
    if not grosses:
        return {
            "order": amount_reconciliation(baseline, 0.0, rounding),
            "transactions": [],
        }
    order = amount_reconciliation(baseline, round_money(sum(grosses), rounding), rounding)
    multi = len(grosses) > 1
    transactions = []
    for index, gross in enumerate(grosses):
        if multi:
            difference = order["difference"] if index == len(grosses) - 1 else 0.0
        else:
            difference = amount_reconciliation(baseline, gross, rounding)["difference"]
        transactions.append(
            {
                "gross": gross,
                "difference": difference,
                "partial": multi,
            }
        )
    return {"order": order, "transactions": transactions}


def normalize_order_ref(value):
    """Normalize a Shopify/Odoo/Paymob order reference for exact matching.

    "#1001" -> "1001", " SO-1001 " -> "so-1001". Returns "" for empty values.
    Never does fuzzy matching; callers only compare normalized values for
    equality.
    """
    if value is None:
        return ""
    text = str(value).strip()
    if not text or text.lower() in ("none", "null", "false"):
        return ""
    text = text.lstrip("#").strip()
    return text.lower()


def parse_paymob_merchant_order_id(payload):
    """Extract Shopify ``payment_id`` / Paymob ``merchant_order_id`` from stored JSON.

    Deterministic paths only (no amount, email, or date heuristics). Returns
    stripped text or "" when absent.
    """
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            return ""
        try:
            payload = json.loads(text)
        except (TypeError, ValueError):
            return ""
    if not isinstance(payload, dict):
        return ""
    for key in ("merchant_order_id",):
        direct = payload.get(key)
        if direct not in (None, False, ""):
            text = str(direct).strip()
            if text and text.lower() not in ("none", "null", "false"):
                return text
    order = payload.get("order")
    if isinstance(order, dict):
        nested = order.get("merchant_order_id")
        if nested not in (None, False, ""):
            text = str(nested).strip()
            if text and text.lower() not in ("none", "null", "false"):
                return text
    source = payload.get("source_data")
    if isinstance(source, dict):
        nested = source.get("merchant_order_id")
        if nested not in (None, False, ""):
            text = str(nested).strip()
            if text and text.lower() not in ("none", "null", "false"):
                return text
    return ""


def paymob_candidate_refs(txn):
    """Return ordered candidate order refs from a Paymob transaction mirror row.

    Only fields already stored by the installed ``petspot_paymob_sync`` mirror
    are used (``merchant_order_id``, ``paymob_order_id``). No Paymob payload
    shape is assumed beyond that.
    """
    refs = []
    for key in ("merchant_order_id", "paymob_order_id"):
        ref = normalize_order_ref((txn or {}).get(key))
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def paymob_merchant_matching_refs(merchant_order_id=None, raw_payload=None):
    """Refs safe for attaching a Paymob capture to a Shopify/Odoo sale order.

    Paymob ``paymob_order_id`` is intentionally excluded — it is a provider
    order key, not a Shopify order / payment identifier.
    """
    refs = []
    for raw in (merchant_order_id, parse_paymob_merchant_order_id(raw_payload)):
        ref = normalize_order_ref(raw)
        if ref and ref not in refs:
            refs.append(ref)
    return refs


def match_order_candidates(refs, order_index):
    """Exact-match candidate refs against an index {normalized_ref: [order_ids]}.

    Returns (order_id | None, reason). Ambiguous (>1 order) never matches.
    """
    for ref in refs or []:
        ids = sorted(set(order_index.get(ref) or []))
        if len(ids) == 1:
            return ids[0], "matched:%s" % ref
        if len(ids) > 1:
            return None, "ambiguous:%s" % ref
    return None, "unmatched"


# ---------------------------------------------------------------------------
# Requirement 4 — credit note / adjustment categories
# ---------------------------------------------------------------------------

CAT_PAYMOB_DISCOUNT = "paymob_discount"  # A
CAT_PAYMOB_COMMISSION = "paymob_commission"  # B
CAT_SHIPPING_DIFF = "shipping_diff"  # C (Bosta / carrier variance only)
CAT_POSTA_SHIPPING_FEE = "posta_shipping_fee"  # D — actual carrier fee deduction
CAT_UNDELIVERED_SHIPPING = "undelivered_shipping"

POSTA_DIR_EXPENSE = "posta_fee_expense"  # Scenario A — expense not previously recognized
POSTA_DIR_ACCRUAL = "posta_fee_accrual"  # Scenario B — relieve shipping payable
POSTA_DIR_SETTLED = "skip_settled"  # Scenario C — fee already netted in settlement

POSTA_SCENARIO_EXPENSE_NEW = "expense_new"
POSTA_SCENARIO_ACCRUED = "accrued"
POSTA_SCENARIO_SETTLED = "settled"

ADJUSTMENT_CATEGORIES = (
    CAT_PAYMOB_DISCOUNT,
    CAT_PAYMOB_COMMISSION,
    CAT_SHIPPING_DIFF,
    CAT_POSTA_SHIPPING_FEE,
    CAT_UNDELIVERED_SHIPPING,
)

PAYMOB_AUTOPOST_CATEGORIES = frozenset({CAT_PAYMOB_DISCOUNT, CAT_PAYMOB_COMMISSION})

_PAYMOB_AUTOPOST_SYNC_STATUSES = frozenset({"matched", "mismatch", "reconciled"})


def parse_minimum_paymob_id(raw):
    """Positive Paymob transaction boundary, or None when unsafe (fail-closed)."""
    if raw in (None, False):
        return None
    text = str(raw).strip()
    if not text or any(char not in "0123456789" for char in text):
        return None
    value = int(text)
    if value <= 0:
        return None
    return value


def paymob_autopost_transaction_eligible(
    *,
    transaction_type,
    success,
    pending,
    sync_status,
    has_sale_order,
    paymob_transaction_ref,
    minimum_paymob_id,
):
    """True when a reconciliation row may drive automatic posting (live ingest only)."""
    if transaction_type not in ("sale", False, "", None):
        return False
    if not success or pending:
        return False
    if sync_status not in _PAYMOB_AUTOPOST_SYNC_STATUSES:
        return False
    if not has_sale_order:
        return False
    if minimum_paymob_id is None:
        return False
    ref = str(paymob_transaction_ref or "").strip()
    if not ref or not ref.isdigit():
        return False
    return int(ref) > minimum_paymob_id


def paymob_autopost_adjustment_eligible(
    *,
    category,
    direction,
    amount,
    transaction_eligible,
):
    """True when a Paymob commission / campaign adjustment may be auto-posted."""
    if not transaction_eligible:
        return False
    if category not in PAYMOB_AUTOPOST_CATEGORIES:
        return False
    if is_zero(amount):
        return False
    if category == CAT_PAYMOB_DISCOUNT:
        return direction == "clearing"
    if category == CAT_PAYMOB_COMMISSION:
        return direction == "expense"
    return False


def parse_paymob_discount_details(payload):
    """Read Paymob's discount breakdown from a stored transaction payload.

    Returns ``explicit`` False when ``discount_details`` is absent. A present
    list is explicit even if the amount is zero. Amounts are major units.
    ``order_amount`` is ``original_amount_cents``. ``amount_paid`` is
    ``after_discount_amount_cents``. ``discount`` is the sum of
    ``discount_amount_cents``.
    """
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            payload = {}
        else:
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                payload = {}
    payload = payload or {}
    details = payload.get("discount_details") if isinstance(payload, dict) else None
    if not isinstance(details, list) or not details:
        return {"explicit": False, "order_amount": None, "discount": 0.0, "amount_paid": None}
    discount = 0.0
    order_amount = None
    amount_paid = None
    seen = False
    for row in details:
        if not isinstance(row, dict):
            continue
        seen = True
        cents = row.get("discount_amount_cents")
        if cents not in (None, "", False):
            discount += abs(to_float(cents)) / 100.0
        if order_amount is None and row.get("original_amount_cents") not in (None, "", False):
            order_amount = abs(to_float(row.get("original_amount_cents"))) / 100.0
        if row.get("after_discount_amount_cents") not in (None, "", False):
            amount_paid = abs(to_float(row.get("after_discount_amount_cents"))) / 100.0
    if not seen:
        return {"explicit": False, "order_amount": None, "discount": 0.0, "amount_paid": None}
    return {
        "explicit": True,
        "order_amount": round_money(order_amount) if order_amount is not None else None,
        "discount": round_money(discount),
        "amount_paid": round_money(amount_paid) if amount_paid is not None else None,
    }


def parse_paymob_caf_amount(payload):
    """Sum Paymob instant-refund CAF from ``caf_details.caf_cents``.

    CAF is a customer-paid convenience fee inside the card charge. It is not
    a campaign discount and not the merchant commission. An empty list is 0.
    """
    if isinstance(payload, str):
        text = payload.strip()
        if not text:
            payload = {}
        else:
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                payload = {}
    payload = payload or {}
    details = payload.get("caf_details") if isinstance(payload, dict) else None
    if not isinstance(details, list):
        return 0.0
    total = 0.0
    for row in details:
        if not isinstance(row, dict):
            continue
        cents = row.get("caf_cents")
        if cents in (None, "", False):
            continue
        total += abs(to_float(cents)) / 100.0
    return round_money(total)


def paymob_merchant_net(gross, caf, fee, rounding=DEFAULT_ROUNDING):
    """Merchant settlement: card charge minus CAF minus the VAT-inclusive fee."""
    return round_money(
        to_float(gross) - abs(to_float(caf)) - abs(to_float(fee)),
        rounding,
    )


def paymob_discount_already_on_order(order_total, amount_paid, paymob_discount, rounding=DEFAULT_ROUNDING):
    """True when the Odoo/Shopify total already equals what the customer paid.

    The Paymob discount is then already inside the order and must not be
    credited again. A Shopify discount of a different amount does not match.
    """
    discount = round_money(abs(to_float(paymob_discount)), rounding)
    if is_zero(discount, rounding):
        return False
    if amount_paid in (None, False):
        return False
    return abs(round_money(order_total, rounding) - round_money(amount_paid, rounding)) <= rounding


def customer_refund_amount(
    requested,
    order_amount=None,
    amount_paid=None,
    paymob_discount=None,
    paymob_fee=None,
    rounding=DEFAULT_ROUNDING,
):
    """Customer refund based on the amount paid, never on Paymob net-of-fees.

    ``paymob_fee`` is accepted and ignored. With no Paymob discount, or when
    the order total already equals the amount paid, ``requested`` is returned
    unchanged so a normal Shopify discount is not rescaled.

    When the invoice is still at the pre-discount order amount, a full refund
    of that order amount becomes ``amount_paid``. A smaller request is scaled
    by ``amount_paid / order_amount``.
    """
    del paymob_fee  # never reduce a customer refund by the Paymob fee
    requested = round_money(abs(to_float(requested)), rounding)
    discount = round_money(abs(to_float(paymob_discount)), rounding) if paymob_discount not in (None, False) else 0.0
    if is_zero(discount, rounding):
        return requested
    if amount_paid in (None, False):
        return requested
    paid = round_money(abs(to_float(amount_paid)), rounding)
    if is_zero(paid, rounding):
        return requested
    order_amt = round_money(abs(to_float(order_amount)), rounding) if order_amount not in (None, False) else 0.0
    if order_amt and abs(order_amt - paid) <= rounding:
        return requested
    if not order_amt or order_amt <= paid:
        return min(requested, paid)
    if requested + rounding >= order_amt:
        return paid
    scaled = round_money(requested * (paid / order_amt), rounding)
    return min(scaled, paid)


def select_adjustments(
    original=None,
    collected=None,
    commission=None,
    expected_shipping=None,
    actual_shipping=None,
    fee_already_modeled=False,
    paymob_discount=None,
    discount_already_on_order=False,
    rounding=DEFAULT_ROUNDING,
):
    """Decide which adjustment documents are needed.

    Returns a list of dicts ``{category, amount, direction, base, actual}``.

    - A (paymob_discount): when ``paymob_discount`` is provided and positive,
      one clearing reduction for that explicit Paymob campaign amount, unless
      ``discount_already_on_order`` is set. The entry debits the Paymob
      campaign account and credits Paymob clearing. It is never a customer
      credit note. An explicit amount of zero does not adjust and does not
      fall through to the gap. The generic gap (original - collected) is used
      only when ``paymob_discount`` is omitted, and it uses the same clearing
      direction. Paymob fees must NOT be passed as ``collected``. CAF must
      not be added to this amount. Over-payment with no explicit discount is
      review-only.
    - B (paymob_commission): fee > 0 and not already modeled on the sale order
      -> expense adjustment (never a customer discount). When already modeled
      -> skipped to avoid double counting. This is the Paymob total fee.
    - C (shipping_diff): actual carrier fee != expected -> expense adjustment
      (``cost_increase`` or ``cost_decrease``).
    """
    result = []
    explicit_amount = None
    if paymob_discount is not None:
        explicit_amount = round_money(abs(to_float(paymob_discount)), rounding)
    if explicit_amount is not None:
        if not is_zero(explicit_amount, rounding) and not discount_already_on_order:
            result.append(
                {
                    "category": CAT_PAYMOB_DISCOUNT,
                    "amount": explicit_amount,
                    "direction": "clearing",
                    "base": round_money(original, rounding) if original is not None else 0.0,
                    "actual": round_money(collected, rounding) if collected is not None else 0.0,
                }
            )
    elif original is not None and collected is not None:
        recon = amount_reconciliation(original, collected, rounding)
        if recon["status"] == RECON_SHORT:
            result.append(
                {
                    "category": CAT_PAYMOB_DISCOUNT,
                    "amount": recon["difference"],
                    "direction": "clearing",
                    "base": recon["original"],
                    "actual": recon["collected"],
                }
            )
        elif recon["status"] == RECON_OVER:
            result.append(
                {
                    "category": CAT_PAYMOB_DISCOUNT,
                    "amount": abs(recon["difference"]),
                    "direction": "review",
                    "base": recon["original"],
                    "actual": recon["collected"],
                }
            )
    if commission is not None:
        fee = round_money(abs(to_float(commission)), rounding)
        if not is_zero(fee, rounding):
            result.append(
                {
                    "category": CAT_PAYMOB_COMMISSION,
                    "amount": fee,
                    "direction": "skip_already_modeled" if fee_already_modeled else "expense",
                    "base": 0.0,
                    "actual": fee,
                }
            )
    if expected_shipping is not None and actual_shipping is not None:
        expected = round_money(expected_shipping, rounding)
        actual = round_money(actual_shipping, rounding)
        diff = round_money(actual - expected, rounding)
        if not is_zero(diff, rounding):
            result.append(
                {
                    "category": CAT_SHIPPING_DIFF,
                    "amount": abs(diff),
                    "direction": "cost_increase" if diff > 0 else "cost_decrease",
                    "base": expected,
                    "actual": actual,
                }
            )
    return result


def resolve_posta_shipping_scenario(
    *,
    expense_accrued=False,
    fee_already_settled=False,
    scenario_hint=None,
):
    """Pick accounting scenario A/B/C for Posta / carrier actual fees."""
    if fee_already_settled or scenario_hint == POSTA_SCENARIO_SETTLED:
        return POSTA_SCENARIO_SETTLED
    if expense_accrued or scenario_hint == POSTA_SCENARIO_ACCRUED:
        return POSTA_SCENARIO_ACCRUED
    if scenario_hint in (POSTA_SCENARIO_EXPENSE_NEW, POSTA_SCENARIO_ACCRUED, POSTA_SCENARIO_SETTLED):
        return scenario_hint
    return POSTA_SCENARIO_EXPENSE_NEW


def select_posta_shipping_fee_adjustment(
    *,
    actual_fee,
    scenario=None,
    fee_already_settled=False,
    expense_accrued=False,
    gross_collected=None,
    invoice_total=None,
    rounding=DEFAULT_ROUNDING,
):
    """Build zero or one Posta shipping fee adjustment (not shipping variance).

    Full carrier fees use ``posta_shipping_fee`` even when actual equals expected
  shipping on the invoice (client 1000 / fee 50 / net 950 pattern).
    """
    fee_raw = to_float(actual_fee)
    if fee_raw < 0:
        fee = round_money(abs(fee_raw), rounding)
        return [
            {
                "category": CAT_POSTA_SHIPPING_FEE,
                "amount": fee,
                "direction": "review",
                "base": round_money(invoice_total, rounding) if invoice_total is not None else 0.0,
                "actual": round_money(gross_collected, rounding) if gross_collected is not None else 0.0,
                "scenario": POSTA_SCENARIO_EXPENSE_NEW,
                "message": POSTA_NEGATIVE_FEE_MESSAGE,
            }
        ]
    fee = round_money(abs(fee_raw), rounding)
    if is_zero(fee, rounding):
        return []
    scenario = resolve_posta_shipping_scenario(
        expense_accrued=expense_accrued,
        fee_already_settled=fee_already_settled,
        scenario_hint=scenario,
    )
    if scenario == POSTA_SCENARIO_SETTLED or fee_already_settled:
        return [
            {
                "category": CAT_POSTA_SHIPPING_FEE,
                "amount": fee,
                "direction": POSTA_DIR_SETTLED,
                "base": round_money(invoice_total, rounding) if invoice_total is not None else 0.0,
                "actual": round_money(gross_collected, rounding) if gross_collected is not None else 0.0,
                "scenario": scenario,
            }
        ]
    direction = POSTA_DIR_ACCRUAL if scenario == POSTA_SCENARIO_ACCRUED else POSTA_DIR_EXPENSE
    return [
        {
            "category": CAT_POSTA_SHIPPING_FEE,
            "amount": fee,
            "direction": direction,
            "base": round_money(invoice_total, rounding) if invoice_total is not None else 0.0,
            "actual": round_money(gross_collected, rounding) if gross_collected is not None else 0.0,
            "scenario": scenario,
        }
    ]


def posta_shipping_fee_entry_accounts(direction, finance_config, collection_account_id):
    """Debit/credit accounts for scenarios A and B (pure ids)."""
    finance_config = finance_config or {}
    if direction == POSTA_DIR_SETTLED:
        return None, None
    if direction == POSTA_DIR_ACCRUAL:
        debit = finance_config.get("shipping_payable_account_id")
        credit = collection_account_id
    elif direction == POSTA_DIR_EXPENSE:
        debit = finance_config.get("shipping_expense_account_id")
        credit = collection_account_id
    else:
        return None, None
    if not debit or not credit:
        return None, None
    return int(debit), int(credit)


# ---------------------------------------------------------------------------
# Requirement 4 — shipment outcomes / undelivered treatment
# ---------------------------------------------------------------------------

OUTCOME_DELIVERED = "delivered"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_REJECTED = "rejected"
OUTCOME_RETURNED = "returned"
OUTCOME_FAILED = "failed"  # attempt failed; may still be re-attempted
OUTCOME_IN_PROGRESS = "in_progress"
OUTCOME_UNKNOWN = "unknown"

_OUTCOME_MAP = {
    "delivered": OUTCOME_DELIVERED,
    "collected": OUTCOME_DELIVERED,
    "cod_collected": OUTCOME_DELIVERED,
    "cancelled": OUTCOME_CANCELLED,
    "canceled": OUTCOME_CANCELLED,
    "cancel": OUTCOME_CANCELLED,
    "rejected": OUTCOME_REJECTED,
    "refused": OUTCOME_REJECTED,
    "customer_refused": OUTCOME_REJECTED,
    "returned": OUTCOME_RETURNED,
    "rts": OUTCOME_RETURNED,
    "return_to_shipper": OUTCOME_RETURNED,
    "returned_to_origin": OUTCOME_RETURNED,
    "failed": OUTCOME_FAILED,
    "failed_delivery": OUTCOME_FAILED,
    "failure": OUTCOME_FAILED,
    "attempted": OUTCOME_FAILED,
    "attempted_delivery": OUTCOME_FAILED,
    "not_collected": OUTCOME_FAILED,
    "in_transit": OUTCOME_IN_PROGRESS,
    "out_for_delivery": OUTCOME_IN_PROGRESS,
    "confirmed": OUTCOME_IN_PROGRESS,
    "ready": OUTCOME_IN_PROGRESS,
    "label_printed": OUTCOME_IN_PROGRESS,
    "label_purchased": OUTCOME_IN_PROGRESS,
    "ready_for_pickup": OUTCOME_IN_PROGRESS,
    "pending": OUTCOME_IN_PROGRESS,
}

# Outcomes after which the goods will not reach the customer.
TERMINAL_UNDELIVERED = {OUTCOME_CANCELLED, OUTCOME_REJECTED, OUTCOME_RETURNED}

POLICY_FLAG_ONLY = "flag_only"
POLICY_DRAFT_CREDIT_NOTE = "draft_credit_note"
UNDELIVERED_POLICIES = (POLICY_FLAG_ONLY, POLICY_DRAFT_CREDIT_NOTE)


def normalize_shipment_outcome(*statuses):
    """Normalize carrier / Shopify / Posta statuses into one outcome.

    Several statuses may be given (e.g. Posta shipment + collection signal);
    the most final one wins: terminal-undelivered > delivered > failed >
    in progress > unknown.
    """
    priority = {
        OUTCOME_RETURNED: 60,
        OUTCOME_REJECTED: 59,
        OUTCOME_CANCELLED: 58,
        OUTCOME_DELIVERED: 50,
        OUTCOME_FAILED: 40,
        OUTCOME_IN_PROGRESS: 20,
        OUTCOME_UNKNOWN: 0,
    }
    best = OUTCOME_UNKNOWN
    for status in statuses:
        if status is None:
            continue
        key = str(status).strip().lower().replace(" ", "_").replace("-", "_")
        outcome = _OUTCOME_MAP.get(key, OUTCOME_UNKNOWN)
        if priority[outcome] > priority[best]:
            best = outcome
    return best


def undelivered_shipping_treatment(
    outcome,
    invoiced_shipping,
    has_posted_invoice,
    existing_shipping_credit=0.0,
    collected=False,
    policy=POLICY_FLAG_ONLY,
    rounding=DEFAULT_ROUNDING,
):
    """Decide what to do with invoiced shipping for a non-delivered order.

    Returns ``{"action": ..., "amount": ..., "reason": ...}`` where action is
    one of: ``none``, ``flag``, ``draft_credit_note``.

    Conservative rules:
    - only TERMINAL undelivered outcomes (cancelled / rejected / returned);
      a failed attempt may be re-delivered -> ``none``.
    - never when cash was collected (needs a human refund decision -> flag).
    - never when there is no posted invoice (nothing to correct).
    - amount = invoiced shipping minus shipping already credited (so a
      Shopify refund that already credited shipping is not duplicated).
    - policy ``flag_only`` (default) never creates accounting documents.
    """
    if policy not in UNDELIVERED_POLICIES:
        raise ValueError("unknown undelivered policy %r" % (policy,))
    if outcome not in TERMINAL_UNDELIVERED:
        return {"action": "none", "amount": 0.0, "reason": "outcome_not_terminal"}
    if not has_posted_invoice:
        return {"action": "none", "amount": 0.0, "reason": "no_posted_invoice"}
    remaining = round_money(
        to_float(invoiced_shipping) - to_float(existing_shipping_credit), rounding
    )
    if remaining <= 0 or is_zero(remaining, rounding):
        return {"action": "none", "amount": 0.0, "reason": "shipping_already_credited"}
    if collected:
        return {"action": "flag", "amount": remaining, "reason": "cash_collected_review"}
    if policy == POLICY_FLAG_ONLY:
        return {"action": "flag", "amount": remaining, "reason": "policy_flag_only"}
    return {"action": "draft_credit_note", "amount": remaining, "reason": "policy_draft_credit_note"}


# ---------------------------------------------------------------------------
# Requirement 2 — gift box components
# ---------------------------------------------------------------------------


def component_requirements(box_qty, components):
    """Multiply per-box component quantities by the number of boxes.

    ``components``: iterable of (component_key, qty_per_box). Duplicated keys
    are summed. Returns OrderedDict {component_key: required_qty}.
    """
    box_qty = to_float(box_qty)
    if box_qty < 0:
        raise ValueError("box quantity must be >= 0")
    required = OrderedDict()
    for key, per_box in components or []:
        per_box = to_float(per_box)
        if per_box <= 0:
            raise ValueError("component quantity per box must be > 0 (%s)" % (key,))
        required[key] = required.get(key, 0.0) + per_box * box_qty
    return required


def check_component_availability(required, available, precision=1e-6):
    """Return list of shortages ``(key, required, available, missing)``."""
    shortages = []
    for key, qty in (required or {}).items():
        have = to_float((available or {}).get(key))
        if qty - have > precision:
            shortages.append((key, qty, have, qty - have))
    return shortages


def kit_available_qty(components, available):
    """Number of complete boxes buildable from component availability."""
    counts = []
    for key, per_box in components or []:
        per_box = to_float(per_box)
        if per_box <= 0:
            continue
        have = max(to_float((available or {}).get(key)), 0.0)
        counts.append(math.floor(have / per_box + 1e-9))
    if not counts:
        return 0.0
    return float(min(counts))


# ---------------------------------------------------------------------------
# Requirement 3 — historical import (sales / expenses)
# ---------------------------------------------------------------------------

PERIOD_HISTORICAL = "historical"  # through 2026-08-31
PERIOD_SEPTEMBER = "september_2026"  # 2026-09-01 .. 2026-09-30
PERIOD_OUT_OF_SCOPE = "out_of_scope"

HISTORICAL_END = date(2026, 8, 31)
SEPTEMBER_START = date(2026, 9, 1)
SEPTEMBER_END = date(2026, 9, 30)

_DATE_FORMATS = ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S")


def parse_date(value):
    """Parse a date from CSV text. Ambiguous US m/d/Y is NOT accepted."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("Z", "")
    if "." in text and "T" in text:
        text = text.split(".")[0]
    if len(text) > 19 and text[19] in "+-":
        text = text[:19]
    for fmt in _DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date()
        except ValueError:
            continue
    return None


def period_for_date(value):
    day = parse_date(value)
    if day is None:
        return None
    if day <= HISTORICAL_END:
        return PERIOD_HISTORICAL
    if SEPTEMBER_START <= day <= SEPTEMBER_END:
        return PERIOD_SEPTEMBER
    return PERIOD_OUT_OF_SCOPE


IMPORT_KIND_SALE = "sale"
IMPORT_KIND_EXPENSE = "expense"
IMPORT_KINDS = (IMPORT_KIND_SALE, IMPORT_KIND_EXPENSE)

# Required CSV columns per import kind (exact header names, case-insensitive).
IMPORT_REQUIRED_COLUMNS = {
    IMPORT_KIND_SALE: ("source_ref", "date", "amount"),
    IMPORT_KIND_EXPENSE: ("source_ref", "date", "amount", "expense_account_code"),
}
IMPORT_OPTIONAL_COLUMNS = {
    IMPORT_KIND_SALE: ("order_name", "customer", "currency", "description", "sku", "quantity"),
    IMPORT_KIND_EXPENSE: ("vendor", "currency", "description", "tax_code"),
}


def import_row_key(kind, source_system, source_ref):
    """Dedupe key for one imported source row (kind + source system + ref)."""
    if kind not in IMPORT_KINDS:
        raise ValueError("unknown import kind %r" % (kind,))
    return make_idempotency_key("hist", kind, source_system, source_ref)


def parse_import_csv(text, kind, source_system):
    """Parse + validate historical import CSV text.

    Returns ``{"rows": [...], "errors": [...], "missing_columns": [...]}``.
    Each row: {line, key, source_ref, date, period, amount, raw}.
    Duplicate keys inside the same file are reported as errors (first wins).
    """
    if kind not in IMPORT_KINDS:
        raise ValueError("unknown import kind %r" % (kind,))
    reader = csv.DictReader(io.StringIO(text or ""))
    headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    missing = [c for c in IMPORT_REQUIRED_COLUMNS[kind] if c not in headers]
    result = {"rows": [], "errors": [], "missing_columns": missing}
    if missing:
        return result
    seen = set()
    for index, raw in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        ref = row.get("source_ref")
        if not ref:
            result["errors"].append({"line": index, "error": "missing source_ref"})
            continue
        day = parse_date(row.get("date"))
        if day is None:
            result["errors"].append({"line": index, "error": "invalid date", "source_ref": ref})
            continue
        amount_text = row.get("amount")
        amount = to_float(amount_text, default=None)
        if amount is None:
            result["errors"].append({"line": index, "error": "invalid amount", "source_ref": ref})
            continue
        if kind == IMPORT_KIND_EXPENSE and not row.get("expense_account_code"):
            result["errors"].append({"line": index, "error": "missing expense_account_code", "source_ref": ref})
            continue
        key = import_row_key(kind, source_system, ref)
        if key in seen:
            result["errors"].append({"line": index, "error": "duplicate source_ref in file", "source_ref": ref})
            continue
        seen.add(key)
        result["rows"].append(
            {
                "line": index,
                "key": key,
                "source_ref": ref,
                "date": day,
                "period": period_for_date(day),
                "amount": round_money(amount),
                "raw": row,
            }
        )
    return result


def plan_import(rows, existing_keys, period_filter=None):
    """Split parsed rows into create / skip-duplicate / out-of-period.

    ``period_filter``: None (all in-scope periods) or one period constant.
    Out-of-scope dates (after 2026-09-30) are never imported.
    """
    existing_keys = set(existing_keys or [])
    plan = {"create": [], "duplicate": [], "out_of_period": []}
    for row in rows or []:
        if row["period"] == PERIOD_OUT_OF_SCOPE or (
            period_filter and row["period"] != period_filter
        ):
            plan["out_of_period"].append(row)
        elif row["key"] in existing_keys:
            plan["duplicate"].append(row)
        else:
            plan["create"].append(row)
    return plan


def summarize_import(plan, errors=None):
    """Totals per period for the reconciliation report."""
    summary = {
        "to_create": len(plan.get("create", [])),
        "duplicates": len(plan.get("duplicate", [])),
        "out_of_period": len(plan.get("out_of_period", [])),
        "errors": len(errors or []),
        "by_period": {},
    }
    for row in plan.get("create", []):
        bucket = summary["by_period"].setdefault(row["period"], {"count": 0, "amount": 0.0})
        bucket["count"] += 1
        bucket["amount"] = round_money(bucket["amount"] + row["amount"])
    return summary


# ---------------------------------------------------------------------------
# Requirement 5 — closing inventory
# ---------------------------------------------------------------------------

_WS = re.compile(r"\s+")


def normalize_sku(value):
    """Exact SKU normalization: trim, collapse inner whitespace, upper-case."""
    if value is None:
        return ""
    text = _WS.sub(" ", str(value).strip())
    if text.lower() in ("", "none", "null", "false"):
        return ""
    return text.upper()


def detect_duplicate_skus(skus):
    """Return sorted list of normalized SKUs occurring more than once."""
    counts = Counter(normalize_sku(s) for s in skus if normalize_sku(s))
    return sorted(sku for sku, count in counts.items() if count > 1)


def build_sku_index(products):
    """``products``: iterable of (product_id, sku). Returns (index, dup_skus).

    SKUs mapped to more than one product are excluded from the index and
    returned as duplicates (never auto-matched).
    """
    buckets = {}
    for product_id, sku in products or []:
        norm = normalize_sku(sku)
        if not norm:
            continue
        buckets.setdefault(norm, set()).add(product_id)
    index = {sku: next(iter(ids)) for sku, ids in buckets.items() if len(ids) == 1}
    dups = sorted(sku for sku, ids in buckets.items() if len(ids) > 1)
    return index, dups


def plan_inventory_adjustments(report_rows, sku_index, odoo_qty, odoo_dup_skus=(), precision=1e-6):
    """Compare a counted closing-inventory report with Odoo quantities.

    ``report_rows``: iterable of dicts {sku, qty, line}.
    Returns dict with lists: ``adjust``, ``no_change``, ``unknown_sku``,
    ``duplicate_in_report``, ``duplicate_in_odoo``, ``invalid``.
    """
    rows = list(report_rows or [])
    report_dups = set(detect_duplicate_skus(r.get("sku") for r in rows))
    odoo_dups = set(odoo_dup_skus or [])
    plan = {
        "adjust": [],
        "no_change": [],
        "unknown_sku": [],
        "duplicate_in_report": [],
        "duplicate_in_odoo": [],
        "invalid": [],
    }
    for row in rows:
        sku = normalize_sku(row.get("sku"))
        counted = to_float(row.get("qty"), default=None)
        entry = {"line": row.get("line"), "sku": sku, "counted_qty": counted}
        if not sku or counted is None or counted < 0:
            entry["error"] = "missing sku" if not sku else "invalid quantity"
            plan["invalid"].append(entry)
            continue
        if sku in report_dups:
            plan["duplicate_in_report"].append(entry)
            continue
        if sku in odoo_dups:
            plan["duplicate_in_odoo"].append(entry)
            continue
        product_id = sku_index.get(sku)
        if not product_id:
            plan["unknown_sku"].append(entry)
            continue
        current = to_float((odoo_qty or {}).get(product_id))
        entry.update(
            {
                "product_id": product_id,
                "odoo_qty": current,
                "adjustment_qty": counted - current,
            }
        )
        if abs(counted - current) <= precision:
            plan["no_change"].append(entry)
        else:
            plan["adjust"].append(entry)
    return plan


INVENTORY_REQUIRED_COLUMNS = ("sku", "qty")


def parse_inventory_csv(text):
    """Parse closing inventory CSV (columns: sku, qty[, location, name])."""
    reader = csv.DictReader(io.StringIO(text or ""))
    headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
    missing = [c for c in INVENTORY_REQUIRED_COLUMNS if c not in headers]
    rows = []
    if missing:
        return {"rows": rows, "missing_columns": missing}
    for index, raw in enumerate(reader, start=2):
        row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
        rows.append({"line": index, "sku": row.get("sku"), "qty": row.get("qty"), "raw": row})
    return {"rows": rows, "missing_columns": []}


def paymob_reconciliation_residual(original, gross, caf=0.0, campaign=0.0):
    """Unexplained payment gap: baseline + customer CAF - gross - campaign.

    Merchant commission never explains a customer payment difference.
    """
    payment_for_order = round_money(to_float(gross) - to_float(caf))
    if paymob_discount_already_on_order(original, payment_for_order, campaign):
        campaign = 0.0
    return round_money(to_float(original) - payment_for_order - to_float(campaign))
