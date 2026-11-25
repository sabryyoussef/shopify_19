# -*- coding: utf-8 -*-
"""Pure settlement batch allocation for WP1060 (MOCK contract shapes only)."""

from . import izone_finance_core as core

ALLOC_EXPLICIT = "explicit"
ALLOC_EQUAL = "equal_split"
ALLOC_WEIGHTED = "weighted_invoice"

STATUS_OK = "ok"
STATUS_REVIEW = "review"
STATUS_ERROR = "error"


def allocate_settlement_fees(
    *,
    total_fees,
    shipments,
    allocation_mode=ALLOC_EXPLICIT,
    rounding=core.DEFAULT_ROUNDING,
):
    """Allocate a settlement-level ``total_fees`` across shipment rows.

    ``shipments`` items: ``shipment_ref``, optional ``allocated_fee``, optional
    ``invoice_total`` (weight), optional ``order_ref``.

    Returns ``{status, rows, message, rounding_delta}``.
    """
    total = core.round_money(abs(core.to_float(total_fees)), rounding)
    if core.is_zero(total, rounding):
        return {"status": STATUS_OK, "rows": [], "message": "zero_fees", "rounding_delta": 0.0}
    if not shipments:
        return {"status": STATUS_REVIEW, "rows": [], "message": "no_shipments", "rounding_delta": 0.0}

    cleaned = []
    for row in shipments:
        ref = str(row.get("shipment_ref") or "").strip()
        if not ref:
            return {"status": STATUS_REVIEW, "rows": [], "message": "missing_shipment_ref", "rounding_delta": 0.0}
        cleaned.append(dict(row))
        cleaned[-1]["shipment_ref"] = ref

    if allocation_mode == ALLOC_EXPLICIT:
        alloc_rows = []
        running = 0.0
        for row in cleaned:
            fee = row.get("allocated_fee")
            if fee in (None, ""):
                return {
                    "status": STATUS_REVIEW,
                    "rows": [],
                    "message": "explicit_mode_requires_allocated_fee",
                    "rounding_delta": 0.0,
                }
            fee_val = core.round_money(core.to_float(fee), rounding)
            running = core.round_money(running + fee_val, rounding)
            alloc_rows.append({**row, "allocated_fee": fee_val})
        delta = core.round_money(total - running, rounding)
        if not core.is_zero(delta, rounding):
            if abs(delta) <= rounding:
                alloc_rows[-1]["allocated_fee"] = core.round_money(
                    alloc_rows[-1]["allocated_fee"] + delta, rounding
                )
                delta = 0.0
            else:
                return {
                    "status": STATUS_REVIEW,
                    "rows": alloc_rows,
                    "message": "explicit_sum_mismatch",
                    "rounding_delta": delta,
                }
        return {"status": STATUS_OK, "rows": alloc_rows, "message": "explicit", "rounding_delta": 0.0}

    weights = []
    for row in cleaned:
        w = core.to_float(row.get("invoice_total") or row.get("weight"), 1.0)
        weights.append(max(w, 0.0))
    if allocation_mode == ALLOC_EQUAL or sum(weights) <= 0:
        weights = [1.0] * len(cleaned)
    weight_sum = sum(weights)
    alloc_rows = []
    running = 0.0
    for row, weight in zip(cleaned, weights):
        share = core.round_money(total * (weight / weight_sum), rounding)
        running = core.round_money(running + share, rounding)
        alloc_rows.append({**row, "allocated_fee": share})
    delta = core.round_money(total - running, rounding)
    if not core.is_zero(delta, rounding):
        alloc_rows[-1]["allocated_fee"] = core.round_money(
            alloc_rows[-1]["allocated_fee"] + delta, rounding
        )
        delta = 0.0
    return {
        "status": STATUS_OK,
        "rows": alloc_rows,
        "message": allocation_mode,
        "rounding_delta": delta,
    }