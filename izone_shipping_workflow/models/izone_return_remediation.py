# -*- coding: utf-8 -*-
"""Return remediation: operational guidance, classification, sync, monitoring."""
from __future__ import annotations

import logging
from datetime import timedelta

from odoo import _, api, fields, models
from odoo.exceptions import UserError

_logger = logging.getLogger(__name__)

RETURN_CLASSIFICATIONS = [
    ("physical_product", "Physical product return"),
    ("shipping_only", "Shipping refund only"),
    ("financial_only", "Financial refund (no stock)"),
    ("goodwill", "Goodwill / discount refund"),
    ("unclassified", "Unclassified"),
]


class IzoneReturnOrderRemediation(models.Model):
    _inherit = "izone.return.order"

    return_classification = fields.Selection(
        RETURN_CLASSIFICATIONS,
        default="unclassified",
        required=True,
        copy=False,
    )
    physical_return_required = fields.Boolean(
        default=True,
        help="When false, warehouse pickup/receipt is not required before financial close.",
    )
    next_action_code = fields.Selection(
        [
            ("confirm_pickup", "Confirm pickup"),
            ("confirm_receipt", "Confirm receipt"),
            ("reconcile_bosta", "Reconcile Bosta CRP"),
            ("close_financial", "Complete financial refund"),
            ("resolve_exception", "Resolve mapping exception"),
            ("wait_carrier", "Wait for carrier events"),
            ("create_bosta_crp", "Create Bosta return pickup"),
            ("completed", "No action"),
        ],
        compute="_compute_operational_guidance",
        string="Next action",
    )
    next_action_help = fields.Char(compute="_compute_operational_guidance")
    days_in_state = fields.Float(compute="_compute_operational_guidance", digits=(16, 2))
    awaiting_warehouse = fields.Boolean(compute="_compute_operational_guidance", store=True)
    awaiting_accounting = fields.Boolean(compute="_compute_operational_guidance", store=True)
    sla_breached = fields.Boolean(compute="_compute_operational_guidance", store=True)

    @api.depends(
        "state",
        "physical_return_required",
        "line_ids",
        "bosta_return_tracking_number",
        "event_ids",
        "warehouse_receipt_pending",
        "credit_note_id",
        "exception_reason",
        "requested_at",
        "write_date",
    )
    def _compute_operational_guidance(self):
        icp = self.env["ir.config_parameter"].sudo()
        sla_days = float(icp.get_param("izone_shipping_workflow.return_sla_days") or 3)
        now = fields.Datetime.now()
        for order in self:
            order.days_in_state = 0.0
            order.awaiting_warehouse = False
            order.awaiting_accounting = False
            order.sla_breached = False
            anchor = order.requested_at or order.create_date or now
            if anchor:
                order.days_in_state = (now - anchor).total_seconds() / 86400.0
                order.sla_breached = order.days_in_state > sla_days and order.state in (
                    "requested",
                    "pickup_pending",
                    "picked_up",
                    "return_in_transit",
                )
            if order.state == "completed":
                order.next_action_code = "completed"
                order.next_action_help = _("Return lifecycle complete.")
                continue
            if order.state == "exception":
                order.next_action_code = "resolve_exception"
                order.next_action_help = order.exception_reason or _("Fix mapping then reset or cancel.")
                continue
            if order.state == "cancelled":
                order.next_action_code = "completed"
                order.next_action_help = _("Cancelled.")
                continue
            if not order.physical_return_required:
                order.next_action_code = "close_financial"
                order.next_action_help = _("No stock leg — complete financial refund when approved.")
                order.awaiting_accounting = True
                continue
            if order.state in ("requested", "pickup_pending"):
                unmatched = self.env["izone.return.event"].search_count(
                    [
                        ("event_type", "=", "crp_unmatched"),
                        ("return_order_id", "=", False),
                        ("business_reference", "in", order._business_reference_candidates()),
                    ]
                )
                if unmatched and not order.bosta_return_tracking_number:
                    order.next_action_code = "reconcile_bosta"
                    order.next_action_help = _(
                        "%s unmatched Bosta CRP event(s) may match this order — use Reconcile Bosta CRP."
                    ) % unmatched
                elif not order.bosta_return_tracking_number:
                    if (
                        self.env["izone.bosta.crp.shipment"].crp_create_enabled()
                        and order.return_classification == "physical_product"
                    ):
                        order.next_action_code = "create_bosta_crp"
                        order.next_action_help = _(
                            "Use Create Bosta Return Pickup, or Confirm Pickup manually if the carrier "
                            "booking was created outside Odoo."
                        )
                    else:
                        order.next_action_code = "confirm_pickup"
                        order.next_action_help = _(
                            "Confirm pickup manually, or configure Bosta CRP webhook until tracking appears."
                        )
                    order.awaiting_warehouse = True
                else:
                    order.next_action_code = "wait_carrier"
                    order.next_action_help = _("Bosta tracking set — wait for carrier state or Confirm Pickup.")
                    order.awaiting_warehouse = True
            elif order.state in ("picked_up", "return_in_transit", "partially_received"):
                order.next_action_code = "confirm_receipt"
                order.next_action_help = _(
                    "Confirm warehouse receipt quantities. Carrier arrival alone does not receive stock."
                )
                order.awaiting_warehouse = True
                if order.warehouse_receipt_pending:
                    order.next_action_help = _(
                        "Carrier delivered to business — confirm received good/damaged quantities."
                    )
            elif order.state == "warehouse_received":
                order.next_action_code = "close_financial"
                order.next_action_help = _("Credit notes should post on receipt; verify accounting completion.")
                order.awaiting_accounting = True
            else:
                order.next_action_code = "confirm_pickup"
                order.next_action_help = _("Review return state.")

    def _business_reference_candidates(self):
        self.ensure_one()
        order = self.sale_order_id
        cands = set()
        for value in (self.business_reference, order.name, order.origin, order.client_order_ref):
            if value:
                cands.add(value)
                norm = self.normalize_business_reference(value)
                if norm:
                    cands.add(norm)
        return list(cands)

    @api.model
    def _classify_shopify_refund(self, refund_payload, has_product_lines):
        shipping = float(
            (refund_payload.get("shipping") or {}).get("amount")
            or refund_payload.get("shipping_amount")
            or 0.0
        )
        note = (refund_payload.get("note") or "").lower()
        if not has_product_lines and shipping > 0:
            return "shipping_only", False
        if not has_product_lines:
            if "goodwill" in note or "discount" in note or "gesture" in note:
                return "goodwill", False
            return "financial_only", False
        return "physical_product", True

    @api.model
    def create_from_shopify_refund(self, order, refund_payload):
        refund_payload = refund_payload or {}
        refund_items = refund_payload.get("refund_line_items") or []
        had_product_refund_lines = any(float(item.get("quantity") or 0.0) > 0 for item in refund_items)
        preview_lines = []
        for item in refund_items:
            qty = float(item.get("quantity") or 0.0)
            if qty <= 0:
                continue
            line_item_id = str(item.get("line_item_id") or "")
            sale_line = order.order_line.filtered(
                lambda line: not line.display_type
                and str(getattr(line, "shopify_line_item_id", "") or "") == line_item_id
            )[:1]
            if sale_line and not sale_line.is_delivery:
                preview_lines.append(item)
        classification, physical = self._classify_shopify_refund(
            refund_payload, bool(preview_lines)
        )
        record = super().create_from_shopify_refund(order, refund_payload)
        if record:
            physical_required = physical and classification == "physical_product"
            biz_ref = False
            for value in (order.origin, order.name, order.client_order_ref):
                biz_ref = self.normalize_business_reference(value)
                if biz_ref:
                    break
                inner = (value or "").strip().strip("#")
                if inner:
                    biz_ref = "#%s#" % inner
                    break
            vals = {
                "return_classification": classification,
                "physical_return_required": physical_required,
            }
            if biz_ref:
                vals["business_reference"] = biz_ref
            mapping_failed = had_product_refund_lines and not preview_lines
            if (
                record.state == "exception"
                and not physical_required
                and classification in ("shipping_only", "financial_only", "goodwill")
                and not mapping_failed
            ):
                vals.update({"state": "requested", "exception_reason": False})
            record.write(vals)
        return record

    def action_complete_financial_refund(self):
        """Post credit without stock when physical return is not required."""
        for order in self:
            if order.physical_return_required:
                raise UserError(
                    _("%(name)s requires physical return before financial close.") % {"name": order.name}
                )
            if order.state in ("completed", "cancelled"):
                continue
            if order.state == "exception":
                raise UserError(_("Resolve the mapping exception first."))
            invoice = order._posted_invoice()
            if not invoice:
                raise UserError(_("Posted customer invoice required before financial close."))
            if not order.line_ids:
                if order.shipping_refund_amount > 0 and not order.shipping_credited:
                    order._credit_received_delta()
                if order.credit_note_ids or order.credit_note_id or not order.shipping_refund_amount:
                    order.write({"state": "completed", "completed_at": fields.Datetime.now()})
                    continue
                raise UserError(
                    _("No credit note was created for the shipping refund. Verify invoice linkage.")
                )
            for line in order.line_ids:
                if line.qty_requested and not line.qty_received:
                    line.write({"qty_received": line.qty_requested, "qty_received_good": line.qty_requested})
            order._credit_received_delta()
            if order.credit_note_ids or order.credit_note_id:
                order.write({"state": "completed", "completed_at": fields.Datetime.now()})
            else:
                raise UserError(
                    _("No credit note was created. Verify invoice linkage and refund amounts.")
                )
        return True

    @api.model
    def cron_sync_pending_returns(self):
        """Reconcile unmatched CRP events and retry per-return Bosta reconcile (TEST/safe)."""
        icp = self.env["ir.config_parameter"].sudo()
        if icp.get_param("izone_shipping_workflow.return_bosta_sync_enabled") != "True":
            return True
        Log = self.env["izone.return.sync.log"]
        log = Log.create({"name": fields.Datetime.now()})
        processed = reconciled = errors = 0
        pending = self.search(
            [
                ("state", "in", ("requested", "pickup_pending", "picked_up", "return_in_transit")),
                ("physical_return_required", "=", True),
            ]
        )
        Event = self.env["izone.return.event"]
        unmatched = Event.search([("event_type", "=", "crp_unmatched"), ("return_order_id", "=", False)])
        for event in unmatched:
            processed += 1
            try:
                canonical = event.business_reference
                if not canonical:
                    continue
                resolved, reason = self._resolve_crp_return(event.tracking_number, canonical)
                if resolved and not reason:
                    resolved._attach_and_apply_events(event, resolved)
                    reconciled += 1
            except Exception as exc:
                errors += 1
                _logger.warning("CRP sync event %s failed: %s", event.id, exc)
        for ret in pending:
            processed += 1
            try:
                before = set(ret.event_ids.ids)
                ret._reconcile_unmatched_bosta_events()
                if set(ret.event_ids.ids) != before:
                    reconciled += 1
            except UserError:
                pass
            except Exception as exc:
                errors += 1
                _logger.warning("Return sync %s failed: %s", ret.name, exc)
        log.write(
            {
                "records_processed": processed,
                "records_reconciled": reconciled,
                "error_count": errors,
                "state": "done" if not errors else "partial",
            }
        )
        icp.set_param("izone_shipping_workflow.return_bosta_sync_last_run", fields.Datetime.now())
        return True

    @api.model
    def return_monitoring_counts(self):
        """Dashboard-friendly aggregates."""
        groups = self.read_group([], ["state"], ["state"])
        by_state = {g["state"]: g["state_count"] for g in groups}
        return {
            "total": sum(by_state.values()),
            "by_state": by_state,
            "missing_tracking": self.search_count(
                [
                    ("physical_return_required", "=", True),
                    ("state", "in", ("requested", "pickup_pending")),
                    ("bosta_return_tracking_number", "=", False),
                ]
            ),
            "sla_breached": len(self.search([]).filtered(lambda r: r.sla_breached)),
            "exceptions": by_state.get("exception", 0),
            "unmatched_crp_events": self.env["izone.return.event"].search_count(
                [("event_type", "=", "crp_unmatched"), ("return_order_id", "=", False)]
            ),
        }


class IzoneReturnSyncLog(models.Model):
    _name = "izone.return.sync.log"
    _description = "Post-delivery return Bosta sync log"
    _order = "id desc"

    name = fields.Datetime(required=True, default=fields.Datetime.now)
    state = fields.Selection(
        [("running", "Running"), ("done", "Done"), ("partial", "Partial"), ("failed", "Failed")],
        default="running",
    )
    records_processed = fields.Integer()
    records_reconciled = fields.Integer()
    error_count = fields.Integer()
    message = fields.Text()