# -*- coding: utf-8 -*-
"""Carrier (Bosta) shipping cost reconciliation and undelivered-order
shipping treatment (Requirement 4).

No Bosta API/webhook contract exists in the repository or server config, so
actual carrier fees enter through ``record_actual_shipping_cost`` (internal
API) or the carrier statement CSV import (dry-run by default). Shipment
outcomes reuse the existing Posta event fields and Shopify
``shipment_status`` on sale.order.
"""
import csv
import io
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import izone_finance_core as core
from ..services import payment_account_resolver as pay_resolver

_logger = logging.getLogger(__name__)

OUTCOME_SELECTION = [
    (core.OUTCOME_DELIVERED, "Delivered"),
    (core.OUTCOME_CANCELLED, "Cancelled"),
    (core.OUTCOME_REJECTED, "Rejected"),
    (core.OUTCOME_RETURNED, "Returned"),
    (core.OUTCOME_FAILED, "Failed attempt"),
    (core.OUTCOME_IN_PROGRESS, "In progress"),
    (core.OUTCOME_UNKNOWN, "Unknown"),
]


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    def _izone_is_delivery_line(self):
        self.ensure_one()
        if "is_delivery" in self._fields and self.is_delivery:
            return True
        store = self.order_id.shopify_instance_id
        return bool(store and store.delivery_product_id and self.product_id == store.delivery_product_id)


class SaleOrder(models.Model):
    _inherit = "sale.order"

    izone_shipment_outcome = fields.Selection(
        OUTCOME_SELECTION,
        string="Shipment Outcome",
        compute="_compute_izone_shipment_outcome",
        store=True,
        index=True,
        help="Normalized outcome from Posta shipment/collection status, Shopify "
        "shipment_status and order cancellation.",
    )
    izone_adjustment_ids = fields.One2many(
        "shopify.financial.adjustment", "sale_order_id", string="Reconciliation Adjustments"
    )
    izone_adjustment_count = fields.Integer(compute="_compute_izone_adjustment_count")

    @api.depends(
        "state",
        "posta_shipment_status",
        "posta_cod_collection_status",
        "shopify_shipment_status",
    )
    def _compute_izone_shipment_outcome(self):
        for order in self:
            statuses = [
                order.posta_shipment_status,
                order.posta_cod_collection_status
                if order.posta_cod_collection_status in ("returned", "failed", "not_collected")
                else False,
                order.shopify_shipment_status,
            ]
            if order.state == "cancel":
                statuses.append("cancelled")
            order.izone_shipment_outcome = core.normalize_shipment_outcome(*statuses)

    def _compute_izone_adjustment_count(self):
        for order in self:
            order.izone_adjustment_count = len(order.izone_adjustment_ids)

    def action_view_izone_adjustments(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Reconciliation Adjustments"),
            "res_model": "shopify.financial.adjustment",
            "view_mode": "list,form",
            "domain": [("sale_order_id", "=", self.id)],
        }

    # ------------------------------------------------------------------
    # Undelivered shipping treatment
    # ------------------------------------------------------------------
    def _izone_invoiced_shipping(self):
        """(invoiced shipping total, already credited shipping total)."""
        self.ensure_one()
        invoiced = credited = 0.0
        for move in self.invoice_ids.filtered(lambda m: m.state == "posted"):
            for line in move.invoice_line_ids.filtered(lambda l: l.display_type == "product"):
                if not any(sl._izone_is_delivery_line() for sl in line.sale_line_ids):
                    continue
                if move.move_type == "out_invoice":
                    invoiced += line.price_total
                elif move.move_type == "out_refund":
                    credited += line.price_total
        # Credit notes created outside sale-line linkage (Shopify refund
        # "Shipping refund" lines, or our own undelivered credit notes).
        refunds = self.env["account.move"].sudo().search(
            [
                ("move_type", "=", "out_refund"),
                ("invoice_origin", "=", self.name),
                ("state", "in", ("draft", "posted")),
            ]
        )
        store_delivery = self.shopify_instance_id.delivery_product_id
        for move in refunds:
            for line in move.invoice_line_ids.filtered(lambda l: l.display_type == "product"):
                if line.sale_line_ids:
                    continue  # already counted above
                if (store_delivery and line.product_id == store_delivery) or (
                    line.name or ""
                ).lower().startswith(("shipping refund", "shipping reversal")):
                    credited += line.price_total
        return core.round_money(invoiced), core.round_money(credited)

    def _izone_is_collected(self):
        self.ensure_one()
        if self.posta_cod_collection_status == "collected":
            return True
        return any(
            m.payment_state in ("paid", "in_payment", "partial")
            for m in self.invoice_ids
            if m.move_type == "out_invoice" and m.state == "posted"
        )

    def _izone_evaluate_undelivered_shipping(self, config=None):
        """Apply the configured undelivered-shipping treatment (idempotent)."""
        Adjustment = self.env["shopify.financial.adjustment"]
        results = {}
        for order in self:
            cfg = config or self.env["shopify.finance.config"]._get_for_company(order.company_id)
            if not cfg:
                results[order.id] = {"action": "none", "reason": "not_configured"}
                continue
            invoiced, credited = order._izone_invoiced_shipping()
            has_posted_invoice = any(
                m.state == "posted" and m.move_type == "out_invoice" for m in order.invoice_ids
            )
            decision = core.undelivered_shipping_treatment(
                order.izone_shipment_outcome,
                invoiced,
                has_posted_invoice,
                existing_shipping_credit=credited,
                collected=order._izone_is_collected(),
                policy=cfg.undelivered_policy,
            )
            results[order.id] = decision
            if decision["action"] == "none":
                continue
            key = core.make_idempotency_key("undelivered", "shipping", order.id)
            adjustment = Adjustment._upsert(
                {
                    "name": _("Undelivered shipping %s") % order.name,
                    "idempotency_key": key,
                    "category": core.CAT_UNDELIVERED_SHIPPING,
                    "direction": decision["action"] if decision["action"] == core.POLICY_DRAFT_CREDIT_NOTE else "flag",
                    "state": "draft" if decision["action"] == core.POLICY_DRAFT_CREDIT_NOTE else "review",
                    "company_id": order.company_id.id,
                    "currency_id": order.currency_id.id,
                    "sale_order_id": order.id,
                    "external_ref": order.posta_tracking_ref or order.shopify_shipment_tracking_number or False,
                    "base_amount": invoiced,
                    "actual_amount": credited,
                    "amount": decision["amount"],
                    "message": _("Outcome %(o)s: %(r)s") % {"o": order.izone_shipment_outcome, "r": decision["reason"]},
                }
            )
            if decision["action"] == core.POLICY_DRAFT_CREDIT_NOTE and adjustment.state == "draft":
                adjustment.action_generate_document()
        return results

    def write(self, vals):
        res = super().write(vals)
        watched = {"state", "posta_shipment_status", "posta_cod_collection_status", "shopify_shipment_status"}
        if watched.intersection(vals) and not self.env.context.get("izone_skip_undelivered_eval"):
            self._izone_auto_evaluate_undelivered()
        return res

    def _izone_auto_evaluate_undelivered(self):
        orders = self.filtered(lambda o: o.izone_shipment_outcome in core.TERMINAL_UNDELIVERED)
        for order in orders:
            cfg = self.env["shopify.finance.config"]._get_for_company(order.company_id)
            if not cfg or not cfg.undelivered_auto_evaluate:
                continue
            try:
                with self.env.cr.savepoint():
                    order.with_context(izone_skip_undelivered_eval=True)._izone_evaluate_undelivered_shipping(cfg)
            except Exception:
                # Never break Posta webhooks / Shopify sync because of the
                # review helper; the daily cron re-evaluates.
                _logger.exception("Undelivered shipping evaluation failed for %s", order.name)

    @api.model
    def cron_izone_evaluate_undelivered(self, limit=1000):
        orders = self.search(
            [("izone_shipment_outcome", "in", list(core.TERMINAL_UNDELIVERED))],
            limit=limit,
            order="write_date desc",
        )
        return orders._izone_evaluate_undelivered_shipping()


class ShopifyShippingCostLine(models.Model):
    _name = "shopify.shipping.cost.line"
    _description = "Carrier Shipping Cost (actual vs expected)"
    _order = "id desc"

    name = fields.Char(required=True)
    idempotency_key = fields.Char(required=True, index=True, copy=False, readonly=True)
    carrier = fields.Char(required=True, default="bosta", index=True)
    shipment_ref = fields.Char(string="Shipment / Tracking Ref", required=True, index=True)
    order_ref = fields.Char(string="Order Reference")
    statement_ref = fields.Char()
    posta_settlement_owner = fields.Char(
        string="Posta settlement owner",
        index=True,
        copy=False,
        help="Settlement that owns this Posta fee economic event (prevents cross-batch mutations).",
    )
    statement_date = fields.Date()
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True
    )
    currency_id = fields.Many2one(
        "res.currency", default=lambda self: self.env.company.currency_id
    )
    sale_order_id = fields.Many2one("sale.order", index=True, ondelete="set null")
    expected_shipping = fields.Monetary(
        currency_field="currency_id",
        help="Defaults to the untaxed shipping charged on the sale order; editable "
        "until the adjustment document is generated.",
    )
    actual_shipping = fields.Monetary(currency_field="currency_id")
    difference = fields.Monetary(
        currency_field="currency_id", compute="_compute_difference", store=True
    )
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("unmatched", "Order Not Found"),
            ("no_diff", "No Difference"),
            ("diff", "Difference"),
            ("adjusted", "Adjustment Generated"),
        ],
        default="draft",
        required=True,
        index=True,
    )
    adjustment_id = fields.Many2one("shopify.financial.adjustment", readonly=True, copy=False)
    posta_fee_adjustment_id = fields.Many2one(
        "shopify.financial.adjustment",
        string="Posta Fee Adjustment",
        readonly=True,
        copy=False,
    )
    posta_gross_collected = fields.Monetary(currency_field="currency_id")
    posta_net_collected = fields.Monetary(currency_field="currency_id")
    posta_payment_method = fields.Char(compute="_compute_posta_display", store=True)
    posta_recon_status = fields.Selection(
        [
            ("none", "N/A"),
            ("open", "Open"),
            ("review", "Review"),
            ("posted", "Document Posted"),
            ("skipped", "Skipped"),
            ("unmatched", "Unmatched"),
        ],
        compute="_compute_posta_display",
        store=True,
    )
    is_posta_fee_line = fields.Boolean(compute="_compute_posta_display", store=True)
    posta_can_generate_entry = fields.Boolean(
        compute="_compute_posta_can_generate",
        store=True,
        string="Can generate journal entry",
    )
    invoice_id = fields.Many2one(
        "account.move", string="Customer Invoice", compute="_compute_posta_display", store=True
    )
    raw_payload = fields.Text()
    message = fields.Char()

    _idempotency_key_uniq = models.Constraint(
        "unique(idempotency_key)",
        "This carrier shipment cost was already recorded.",
    )

    @api.depends("expected_shipping", "actual_shipping")
    def _compute_difference(self):
        for rec in self:
            rec.difference = core.round_money((rec.actual_shipping or 0.0) - (rec.expected_shipping or 0.0))

    @api.depends(
        "idempotency_key",
        "sale_order_id",
        "state",
        "posta_fee_adjustment_id",
        "posta_fee_adjustment_id.state",
        "posta_fee_adjustment_id.move_id.state",
        "sale_order_id.shopify_payment_gateway",
        "sale_order_id.invoice_ids",
    )
    def _compute_posta_display(self):
        for rec in self:
            rec.is_posta_fee_line = bool(
                rec.idempotency_key and "shipping_fee" in (rec.idempotency_key or "")
            )
            rec.posta_payment_method = (
                (rec.sale_order_id.shopify_payment_gateway or "") if rec.sale_order_id else ""
            )
            inv = self.env["account.move"]
            if rec.sale_order_id:
                inv = rec.sale_order_id.invoice_ids.filtered(
                    lambda m: m.state == "posted" and m.move_type == "out_invoice"
                )[:1]
                if not inv:
                    inv = rec.sale_order_id.invoice_ids[:1]
            rec.invoice_id = inv.id if inv else False
            if not rec.is_posta_fee_line:
                rec.posta_recon_status = "none"
                continue
            if rec.state == "unmatched":
                rec.posta_recon_status = "unmatched"
            elif rec.posta_fee_adjustment_id:
                adj = rec.posta_fee_adjustment_id
                if adj.state == "review":
                    rec.posta_recon_status = "review"
                elif adj.state == "skipped":
                    rec.posta_recon_status = "skipped"
                elif adj.state == "done" and not adj.move_id:
                    rec.posta_recon_status = "review"
                elif adj.move_id and adj.move_id.state == "posted":
                    rec.posta_recon_status = "posted"
                elif adj.move_id:
                    rec.posta_recon_status = "open"
                else:
                    rec.posta_recon_status = "open"
            else:
                rec.posta_recon_status = "open"

    @api.depends(
        "is_posta_fee_line",
        "posta_recon_status",
        "posta_fee_adjustment_id",
        "posta_fee_adjustment_id.move_id",
        "posta_fee_adjustment_id.state",
    )
    def _compute_posta_can_generate(self):
        for rec in self:
            adj = rec.posta_fee_adjustment_id
            rec.posta_can_generate_entry = bool(
                rec.is_posta_fee_line
                and rec.posta_recon_status == "open"
                and adj
                and not adj.move_id
                and adj.state not in ("skipped", "review")
            )

    def action_retry_posta_fee(self):
        for rec in self:
            if not rec.is_posta_fee_line:
                continue
            rec._reconcile_posta_fee()
        return True

    def action_open_posta_adjustment(self):
        self.ensure_one()
        adj = self.posta_fee_adjustment_id
        if not adj:
            raise UserError(_("No Posta fee adjustment linked."))
        return {
            "type": "ir.actions.act_window",
            "res_model": "shopify.financial.adjustment",
            "view_mode": "form",
            "res_id": adj.id,
            "target": "current",
        }

    def _raise_if_live_unverified_accounting_blocked(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"].sudo()
        for rec in self.filtered("is_posta_fee_line"):
            owner = (rec.posta_settlement_owner or rec.statement_ref or "").strip()
            if not owner:
                continue
            batch = Batch.search([("settlement_ref", "=", owner)], limit=1)
            if batch and batch._is_live_settlement_unverified():
                raise UserError(
                    _(
                        "Accounting cannot be generated for shipment %(ship)s until "
                        "settlement %(settlement)s is membership-verified."
                    )
                    % {"ship": rec.shipment_ref, "settlement": owner}
                )

    def action_generate_posta_adjustment(self):
        self._raise_if_live_unverified_accounting_blocked()
        candidates = self.mapped("posta_fee_adjustment_id").filtered(
            lambda a: a
            and not a.move_id
            and a.state in ("draft", "pending_config", "error")
            and a.direction
            not in (core.POSTA_DIR_SETTLED, "review")
        )
        if not candidates:
            raise UserError(
                _("No Posta fee adjustment is ready to generate (already generated, skipped, or missing).")
            )
        before = set(candidates.ids)
        candidates.action_generate_document()
        generated = candidates.filtered(lambda a: a.id in before and a.move_id)
        if not generated:
            states = ", ".join(sorted(set(candidates.mapped("state"))))
            raise UserError(
                _("Generate did not create a journal entry. Adjustment states: %s. Review configuration or use Retry.")
                % states
            )
        return True

    @api.model
    def _find_order(self, shipment_ref, order_ref=None):
        SaleOrder = self.env["sale.order"].sudo()
        orders = SaleOrder.browse()
        if shipment_ref:
            orders = SaleOrder.search(
                [
                    "|",
                    ("posta_tracking_ref", "=", shipment_ref),
                    ("shopify_shipment_tracking_number", "=", shipment_ref),
                ],
                limit=2,
            )
            Picking = self.env["stock.picking"].sudo()
            if not orders and "sale_id" in Picking._fields and "carrier_tracking_ref" in Picking._fields:
                pickings = Picking.search(
                    [("carrier_tracking_ref", "=", shipment_ref), ("sale_id", "!=", False)], limit=2
                )
                orders = pickings.mapped("sale_id")
        if not orders and order_ref:
            ref = str(order_ref).strip().lstrip("#")
            orders = SaleOrder.search(
                ["|", "|", ("name", "=", ref), ("name", "=", "#" + ref), ("shopify_order_id", "=", ref)],
                limit=2,
            )
        return orders if len(orders) == 1 else SaleOrder.browse()

    @api.model
    def _expected_for_order(self, order):
        return core.round_money(
            sum(l.price_subtotal for l in order.order_line if l._izone_is_delivery_line())
        )

    @api.model
    def record_actual_shipping_cost(self, values):
        """Idempotently record one carrier fee (keys: shipment_ref, actual_fee,
        carrier, order_ref, statement_ref, statement_date, expected_fee, raw)."""
        shipment_ref = str(values.get("shipment_ref") or "").strip()
        if not shipment_ref:
            raise UserError(_("Shipment / tracking reference is required."))
        carrier = str(values.get("carrier") or "bosta").strip().lower()
        key = core.make_idempotency_key("carrier", carrier, shipment_ref)
        rec = self.sudo().search([("idempotency_key", "=", key)], limit=1)
        vals = {
            "actual_shipping": core.round_money(values.get("actual_fee")),
            "order_ref": values.get("order_ref") or False,
            "statement_ref": values.get("statement_ref") or False,
            "statement_date": core.parse_date(values.get("statement_date")) or False,
            "raw_payload": json.dumps(values.get("raw") or {}, default=str)[:8000],
        }
        if rec:
            if rec.state == "adjusted":
                return rec
            rec.write(vals)
        else:
            vals.update(
                {
                    "name": "%s %s" % (carrier.upper(), shipment_ref),
                    "idempotency_key": key,
                    "carrier": carrier,
                    "shipment_ref": shipment_ref,
                }
            )
            rec = self.sudo().create(vals)
        if values.get("expected_fee") not in (None, ""):
            rec.expected_shipping = core.round_money(values.get("expected_fee"))
        rec._reconcile()
        return rec

    @api.model
    def _finance_config_as_dict(self, config):
        if not config:
            return {}
        return {
            "cod_collection_account_id": config.cod_collection_account_id.id or None,
            "shopify_prepaid_collection_account_id": config.shopify_prepaid_collection_account_id.id
            or None,
            "paymob_clearing_account_id": config.paymob_clearing_account_id.id or None,
            "shipping_expense_account_id": config.shipping_expense_account_id.id or None,
            "shipping_payable_account_id": config.shipping_payable_account_id.id or None,
        }

    @api.model
    def _payment_context_for_order(self, order):
        config = self.env["shopify.finance.config"]._get_for_company(order.company_id)
        Gateway = self.env["shopify.payment.gateway"].sudo()
        gateway_rows = []
        journal_default = None
        if order.shopify_instance_id and order.shopify_payment_gateway:
            gw = Gateway.search(
                [
                    ("instance_id", "=", order.shopify_instance_id.id),
                    ("payment_code", "ilike", order.shopify_payment_gateway.strip()),
                    ("active", "=", True),
                ],
                limit=1,
            )
            if not gw:
                gw = Gateway.search(
                    [
                        ("instance_id", "=", order.shopify_instance_id.id),
                        ("name", "ilike", order.shopify_payment_gateway.strip()),
                        ("active", "=", True),
                    ],
                    limit=1,
                )
            if gw:
                gateway_rows.append(
                    {
                        "gateway_type": gw.gateway_type,
                        "payment_code": gw.payment_code,
                    }
                )
                if gw.odoo_journal_id and gw.odoo_journal_id.default_account_id:
                    journal_default = gw.odoo_journal_id.default_account_id.id
        return pay_resolver.build_order_payment_context(
            finance_config=self._finance_config_as_dict(config),
            gateway_rows=gateway_rows,
            shopify_gateway_name=order.shopify_payment_gateway,
            gateway_default_account_id=journal_default,
        )

    def _assert_posta_settlement_owner(self, settlement_ref, batch_id=None):
        """Block cross-batch mutations on a shared shipment economic event."""
        self.ensure_one()
        settlement_ref = (settlement_ref or "").strip()
        if not settlement_ref:
            return
        owner = (self.posta_settlement_owner or "").strip()
        if owner and owner != settlement_ref:
            raise UserError(
                _(
                    "Shipment %(ship)s is already owned by settlement %(owner)s. "
                    "Remove it from the other batch or use an approved correction workflow."
                )
                % {"ship": self.shipment_ref, "owner": owner}
            )
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"].sudo()
        domain = [
            ("shipment_ref", "=", self.shipment_ref),
            ("batch_id.settlement_ref", "!=", settlement_ref),
            ("batch_id.state", "in", ("processing", "allocated", "done", "review")),
        ]
        if batch_id:
            domain.append(("batch_id", "!=", batch_id))
        if BatchLine.search_count(domain):
            other = BatchLine.search(domain, limit=1).batch_id.settlement_ref
            raise UserError(
                _(
                    "Shipment %(ship)s is already allocated under settlement %(other)s."
                )
                % {"ship": self.shipment_ref, "other": other}
            )

    @api.model
    def record_posta_shipping_fee(self, values):
        """Idempotently record an actual carrier fee (WP1060) and link a Posta fee adjustment."""
        if not self.env["ir.config_parameter"].sudo().get_param(
            "izone.posta_shipping_fee.enabled", "True"
        ).lower() in ("1", "true", "yes"):
            raise UserError(_("Posta shipping fee processing is disabled."))
        shipment_ref = str(values.get("shipment_ref") or "").strip()
        if not shipment_ref:
            raise UserError(_("Shipment / tracking reference is required."))
        carrier = str(values.get("carrier") or "bosta").strip().lower()
        settlement_ref = (values.get("statement_ref") or "").strip()
        batch_id = values.get("batch_id")
        lock_key = "posta-fee:%s:%s" % (carrier, shipment_ref)
        self.env.cr.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [lock_key])
        key = core.make_idempotency_key("posta", "shipping_fee", carrier, shipment_ref)
        rec = self.sudo().search([("idempotency_key", "=", key)], limit=1)
        if rec and settlement_ref:
            rec._assert_posta_settlement_owner(settlement_ref, batch_id=batch_id)
        vals = {
            "actual_shipping": core.round_money(values.get("actual_fee")),
            "order_ref": values.get("order_ref") or False,
            "statement_ref": settlement_ref or False,
            "statement_date": core.parse_date(values.get("statement_date")) or False,
            "posta_gross_collected": core.round_money(values.get("gross_collected"))
            if values.get("gross_collected") not in (None, "")
            else 0.0,
            "posta_net_collected": core.round_money(values.get("net_collected"))
            if values.get("net_collected") not in (None, "")
            else 0.0,
            "raw_payload": json.dumps(values.get("raw") or {}, default=str)[:8000],
        }
        if rec:
            rec.write(vals)
        else:
            vals.update(
                {
                    "name": "Posta fee %s %s" % (carrier.upper(), shipment_ref),
                    "idempotency_key": key,
                    "carrier": carrier,
                    "shipment_ref": shipment_ref,
                }
            )
            rec = self.sudo().create(vals)
        if settlement_ref and not rec.posta_settlement_owner:
            rec.write({"posta_settlement_owner": settlement_ref})
        elif settlement_ref:
            rec._assert_posta_settlement_owner(settlement_ref, batch_id=batch_id)
        if values.get("expected_fee") not in (None, ""):
            rec.expected_shipping = core.round_money(values.get("expected_fee"))
        rec._reconcile_posta_fee(
            scenario_hint=values.get("scenario_hint"),
            fee_already_settled=bool(values.get("fee_already_settled")),
            expense_accrued=bool(values.get("expense_accrued")),
            gross_collected=values.get("gross_collected"),
        )
        return rec

    def _align_posta_fee_to_allocation(self, allocated_fee, settlement_ref=None, batch_id=None):
        """Match cost line, adjustment and draft JE to batch allocation (same settlement only)."""
        self.ensure_one()
        target = core.round_money(allocated_fee)
        settlement_ref = (settlement_ref or self.statement_ref or "").strip()
        if not settlement_ref:
            return "ownership_conflict"
        try:
            self._assert_posta_settlement_owner(settlement_ref, batch_id=batch_id)
        except UserError:
            return "ownership_conflict"
        if self.posta_settlement_owner and self.posta_settlement_owner != settlement_ref:
            return "ownership_conflict"
        if core.is_zero(target):
            return "ok"
        self.write({"actual_shipping": target, "statement_ref": settlement_ref})
        adj = self.posta_fee_adjustment_id
        if not adj:
            return "ok"
        if not adj.invoice_id and self.sale_order_id:
            inv_id = self._post_posta_invoice_id(self.sale_order_id)
            if inv_id:
                adj.write({"invoice_id": inv_id})
        if adj.state == "skipped":
            return "ok"
        if not adj.move_id:
            if adj.state in ("draft", "error", "pending_config", "done"):
                adj.write(
                    {
                        "amount": target,
                        "actual_amount": target,
                        "invoice_id": adj.invoice_id or self._post_posta_invoice_id(self.sale_order_id),
                    }
                )
            return "ok"
        if adj.move_id.state == "posted":
            if core.is_zero(adj.amount - target) and core.is_zero((self.actual_shipping or 0) - target):
                return "ok"
            return "posted_mismatch"
        if not core.is_zero(adj.amount - target):
            adj._sync_draft_entry_amount(target)
        return "ok"

    @api.model
    def _post_posta_invoice_id(self, order):
        if not order:
            return False
        inv = order.invoice_ids.filtered(
            lambda m: m.state == "posted" and m.move_type == "out_invoice"
        )[:1]
        return inv.id if inv else False

    @api.model
    def _posta_fee_line_for_shipment(self, carrier, shipment_ref):
        key = core.make_idempotency_key("posta", "shipping_fee", carrier, shipment_ref)
        return self.sudo().search([("idempotency_key", "=", key)], limit=1)

    def _reconcile_posta_fee(
        self,
        scenario_hint=None,
        fee_already_settled=False,
        expense_accrued=False,
        gross_collected=None,
    ):
        Adjustment = self.env["shopify.financial.adjustment"]
        for rec in self:
            if rec.posta_fee_adjustment_id and rec.posta_fee_adjustment_id.state == "done":
                rec.state = "adjusted"
                continue
            order = rec.sale_order_id or rec._find_order(rec.shipment_ref, rec.order_ref)
            if not order:
                rec.write({"state": "unmatched", "message": _("No unique sale order for this shipment.")})
                continue
            pay_ctx = self._payment_context_for_order(order)
            vals = {"sale_order_id": order.id, "currency_id": order.currency_id.id}
            if not rec.expected_shipping:
                vals["expected_shipping"] = self._expected_for_order(order)
            rec.write(vals)
            if pay_ctx["status"] == pay_resolver._RESOLUTION_REVIEW:
                adjustment = Adjustment._upsert(
                    {
                        "name": _("Posta shipping fee %s") % rec.name,
                        "idempotency_key": core.make_idempotency_key(
                            "posta", "fee", rec.carrier, rec.shipment_ref
                        ),
                        "category": core.CAT_POSTA_SHIPPING_FEE,
                        "direction": "review",
                        "state": "review",
                        "company_id": rec.company_id.id,
                        "currency_id": rec.currency_id.id,
                        "sale_order_id": order.id,
                        "invoice_id": self._post_posta_invoice_id(order),
                        "external_ref": rec.shipment_ref,
                        "shipping_cost_id": rec.id,
                        "amount": abs(rec.actual_shipping or 0.0),
                        "message": _("Ambiguous payment method: %s") % pay_ctx.get("class_reason"),
                    }
                )
                rec.write({"posta_fee_adjustment_id": adjustment.id, "state": "diff"})
                continue
            selected = core.select_posta_shipping_fee_adjustment(
                actual_fee=rec.actual_shipping,
                scenario=scenario_hint,
                fee_already_settled=fee_already_settled,
                expense_accrued=expense_accrued,
                gross_collected=gross_collected,
                invoice_total=sum(
                    l.price_total for l in order.order_line if not l.display_type
                ),
            )
            if not selected:
                rec.write({"state": "no_diff", "message": False})
                continue
            item = selected[0]
            state = "draft"
            if item["direction"] == core.POSTA_DIR_SETTLED:
                state = "skipped"
            elif item["direction"] == "review":
                state = "review"
            msg = item.get("message") or pay_ctx.get("collection_reason")
            if msg == core.POSTA_NEGATIVE_FEE_MESSAGE:
                msg = _(core.POSTA_NEGATIVE_FEE_MESSAGE)
            elif msg == "negative_fee_correction":
                msg = _(core.POSTA_NEGATIVE_FEE_MESSAGE)
            if state == "skipped":
                msg = False
            adjustment = Adjustment._upsert(
                {
                    "name": _("Posta shipping fee %s") % rec.name,
                    "idempotency_key": core.make_idempotency_key(
                        "posta", "fee", rec.carrier, rec.shipment_ref
                    ),
                    "category": core.CAT_POSTA_SHIPPING_FEE,
                    "direction": item["direction"],
                    "state": state,
                    "company_id": rec.company_id.id,
                    "currency_id": rec.currency_id.id,
                    "sale_order_id": order.id,
                    "invoice_id": self._post_posta_invoice_id(order),
                    "external_ref": rec.shipment_ref,
                    "shipping_cost_id": rec.id,
                    "base_amount": item.get("base") or 0.0,
                    "actual_amount": item.get("actual") or 0.0,
                    "amount": item["amount"],
                    "source_date": rec.statement_date or False,
                    "message": msg,
                }
            )
            rec.write(
                {
                    "posta_fee_adjustment_id": adjustment.id,
                    "state": "adjusted" if adjustment.move_id else "diff",
                    "message": False,
                }
            )

    def _reconcile(self):
        Adjustment = self.env["shopify.financial.adjustment"]
        for rec in self:
            if rec.is_posta_fee_line:
                rec._reconcile_posta_fee()
                continue
            if rec.state == "adjusted":
                continue
            posta_line = rec._posta_fee_line_for_shipment(rec.carrier, rec.shipment_ref)
            if posta_line and posta_line.posta_fee_adjustment_id:
                rec.write(
                    {
                        "message": _(
                            "Posta carrier fee already recorded for this shipment; "
                            "shipping variance reconciliation was not applied."
                        ),
                        "state": "no_diff",
                    }
                )
                continue
            order = rec.sale_order_id or rec._find_order(rec.shipment_ref, rec.order_ref)
            if not order:
                rec.write({"state": "unmatched", "message": _("No unique sale order for this shipment.")})
                continue
            vals = {"sale_order_id": order.id, "currency_id": order.currency_id.id}
            if not rec.expected_shipping:
                vals["expected_shipping"] = self._expected_for_order(order)
            rec.write(vals)
            selected = core.select_adjustments(
                expected_shipping=rec.expected_shipping, actual_shipping=rec.actual_shipping
            )
            if not selected:
                rec.write({"state": "no_diff", "message": False})
                continue
            item = selected[0]
            adjustment = Adjustment._upsert(
                {
                    "name": _("Shipping difference %s") % rec.name,
                    "idempotency_key": core.make_idempotency_key("shipping", rec.carrier, rec.shipment_ref),
                    "category": core.CAT_SHIPPING_DIFF,
                    "direction": item["direction"],
                    "state": "draft",
                    "company_id": rec.company_id.id,
                    "currency_id": rec.currency_id.id,
                    "sale_order_id": order.id,
                    "external_ref": rec.shipment_ref,
                    "shipping_cost_id": rec.id,
                    "base_amount": item["base"],
                    "actual_amount": item["actual"],
                    "amount": item["amount"],
                    "source_date": rec.statement_date or False,
                }
            )
            rec.write(
                {
                    "adjustment_id": adjustment.id,
                    "state": "adjusted" if adjustment.move_id else "diff",
                    "message": False,
                }
            )

    def action_reconcile(self):
        posta = self.filtered(lambda r: r.is_posta_fee_line)
        if posta:
            posta._reconcile_posta_fee()
        legacy = self - posta
        if legacy:
            legacy._reconcile()
        return True

    def action_generate_adjustment(self):
        self.mapped("adjustment_id").action_generate_document()
        for rec in self:
            if rec.adjustment_id.move_id:
                rec.state = "adjusted"
        return True

    @api.model
    def import_carrier_statement_csv(self, text, carrier="bosta", dry_run=True):
        """Import a carrier statement CSV.

        Required columns: shipment_ref, actual_fee. Optional: order_ref,
        statement_ref, statement_date, expected_fee. ``dry_run`` (default)
        validates and reports without writing anything.
        """
        reader = csv.DictReader(io.StringIO(text or ""))
        headers = [(h or "").strip().lower() for h in (reader.fieldnames or [])]
        missing = [c for c in ("shipment_ref", "actual_fee") if c not in headers]
        report = {"missing_columns": missing, "rows": 0, "recorded": 0, "errors": [], "dry_run": dry_run}
        if missing:
            return report
        seen = set()
        for index, raw in enumerate(reader, start=2):
            row = {(k or "").strip().lower(): (v or "").strip() for k, v in raw.items() if k}
            report["rows"] += 1
            ref = row.get("shipment_ref")
            fee = core.to_float(row.get("actual_fee"), default=None)
            if not ref or fee is None:
                report["errors"].append({"line": index, "error": "missing shipment_ref or invalid actual_fee"})
                continue
            if ref in seen:
                report["errors"].append({"line": index, "error": "duplicate shipment_ref in file"})
                continue
            seen.add(ref)
            if dry_run:
                continue
            self.record_actual_shipping_cost(
                {
                    "shipment_ref": ref,
                    "actual_fee": fee,
                    "carrier": carrier,
                    "order_ref": row.get("order_ref"),
                    "statement_ref": row.get("statement_ref"),
                    "statement_date": row.get("statement_date"),
                    "expected_fee": row.get("expected_fee"),
                    "raw": row,
                }
            )
            report["recorded"] += 1
        return report
