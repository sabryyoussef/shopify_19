#!/usr/bin/env python3
"""Historical post-delivery return recovery — DRY-RUN by default.

Reads return rows via Odoo env (TEST or read-only XML-RPC to production).
Never applies stock or accounting without --apply and explicit ids.

Usage (Odoo shell):
  from odoo.addons.custom_odoo_shopify_connector.scripts.izone_post_delivery_return_recovery import run
  run(env, dry_run=True)
"""
from __future__ import annotations

CLASSIFICATIONS = [
    "READY_FOR_CONTROLLED_RECOVERY",
    "WAREHOUSE_CONFIRMATION_REQUIRED",
    "CARRIER_EVIDENCE_REQUIRED",
    "ACCOUNTANT_REVIEW_REQUIRED",
    "PRODUCT_MAPPING_REQUIRED",
    "DUPLICATE_OR_ALREADY_PROCESSED",
    "NO_PHYSICAL_RETURN_REQUIRED",
    "MANUAL_REVIEW_REQUIRED",
]


def _existing_credit_for_refund(env, order, refund_id):
    Move = env["account.move"]
    domain = [
        ("move_type", "=", "out_refund"),
        ("invoice_origin", "=", order.name),
    ]
    if refund_id and "shopify_refund_id" in Move._fields:
        domain = ["|", ("shopify_refund_id", "=", refund_id)] + domain
    return Move.search(domain)


def classify_return(env, ret):
    """Single return classification for recovery preview."""
    order = ret.sale_order_id
    pickings = ret.picking_ids
    credits = env["account.move"].search([("izone_return_order_id", "=", ret.id)])
    if not credits:
        credits = _existing_credit_for_refund(env, order, ret.shopify_refund_id)
    if ret.state == "exception":
        return "PRODUCT_MAPPING_REQUIRED", _("Mapping exception: %s") % (ret.exception_reason or "")
    if ret.state in ("completed", "cancelled"):
        return "DUPLICATE_OR_ALREADY_PROCESSED", _("Already terminal state %s") % ret.state
    if credits and ret.state == "requested":
        return "ACCOUNTANT_REVIEW_REQUIRED", _("Credit exists without return progression: %s") % credits.mapped("name")
    if not ret.physical_return_required:
        return "NO_PHYSICAL_RETURN_REQUIRED", _("Financial-only classification")
    if ret.state in ("requested", "pickup_pending") and not ret.bosta_return_tracking_number:
        if ret.physical_return_required:
            return "WAREHOUSE_CONFIRMATION_REQUIRED", _("Manual Confirm Pickup or Bosta CRP required")
    if ret.state in ("requested", "pickup_pending") and ret.bosta_return_tracking_number and not pickings:
        return "CARRIER_EVIDENCE_REQUIRED", _("Tracking present but no pickup move")
    if ret.state in ("picked_up", "return_in_transit", "partially_received"):
        return "WAREHOUSE_CONFIRMATION_REQUIRED", _("Confirm Receipt required")
    if ret.state == "warehouse_received" and not credits:
        return "ACCOUNTANT_REVIEW_REQUIRED", _("Receipt done but no credit note")
    if ret.state == "requested" and ret.line_ids:
        return "READY_FOR_CONTROLLED_RECOVERY", _("Eligible for controlled pickup/receipt after approval")
    return "MANUAL_REVIEW_REQUIRED", _("Review manually")


def run(env, dry_run=True, limit=0, sale_order_name=None):
    Return = env["izone.return.order"]
    domain = []
    if sale_order_name:
        domain.append(("sale_order_id.name", "=", sale_order_name))
    returns = Return.search(domain, order="id")
    if limit:
        returns = returns[:limit]
    rows = []
    totals = {k: 0 for k in CLASSIFICATIONS}
    for ret in returns:
        bucket, note = classify_return(env, ret)
        totals[bucket] = totals.get(bucket, 0) + 1
        line_qty = sum(ret.line_ids.mapped("qty_requested"))
        refund_val = sum(ret.line_ids.mapped("refund_amount"))
        rows.append(
            {
                "return_name": ret.name,
                "return_id": ret.id,
                "sale_order": ret.sale_order_id.name,
                "shopify_refund_id": ret.shopify_refund_id,
                "state": ret.state,
                "classification": bucket,
                "note": note,
                "product_qty": line_qty,
                "refund_amount": refund_val,
                "bosta_tracking": ret.bosta_return_tracking_number or "",
                "pickings": ", ".join(ret.picking_ids.mapped("name")),
                "credits": ", ".join(
                    env["account.move"]
                    .search([("izone_return_order_id", "=", ret.id)])
                    .mapped("name")
                ),
                "physical_return_required": ret.physical_return_required,
                "dry_run": dry_run,
                "recommended_action": note,
            }
        )
    if dry_run:
        return {"dry_run": True, "rows": rows, "totals": totals, "applied": []}
    return {"dry_run": False, "rows": rows, "totals": totals, "applied": [], "warning": "Apply mode not enabled in 013"}


def _(msg):
    return msg