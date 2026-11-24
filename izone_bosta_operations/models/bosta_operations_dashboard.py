# -*- coding: utf-8 -*-
"""Bosta / Posta operations hub — read-only metrics backed by existing models."""
from odoo import _, api, fields, models


class IzoneBostaOperationsDashboard(models.TransientModel):
    _name = "izone.bosta.operations.dashboard"
    _description = "Bosta Operations Dashboard"

    company_id = fields.Many2one(
        "res.company", default=lambda self: self.env.company, required=True
    )

    count_shipments_in_progress = fields.Integer(compute="_compute_metrics")
    count_cod_pending = fields.Integer(compute="_compute_metrics")
    count_cod_mismatch = fields.Integer(compute="_compute_metrics")
    count_posta_events_failed = fields.Integer(compute="_compute_metrics")
    count_posta_events_open = fields.Integer(compute="_compute_metrics")
    count_carrier_cost_pending = fields.Integer(compute="_compute_metrics")
    count_shipping_adj_open = fields.Integer(compute="_compute_metrics")
    count_undelivered_review = fields.Integer(compute="_compute_metrics")

    @api.depends("company_id")
    def _compute_metrics(self):
        SaleOrder = self.env["sale.order"].sudo()
        PostaEvent = self.env["posta.cod.event"].sudo()
        ShipCost = self.env["shopify.shipping.cost.line"].sudo()
        Adjustment = self.env["shopify.financial.adjustment"].sudo()
        for rec in self:
            company = rec.company_id
            so_domain = [("company_id", "=", company.id), ("shopify_order_id", "!=", False)]
            rec.count_shipments_in_progress = SaleOrder.search_count(
                so_domain + [("izone_shipment_outcome", "=", "in_progress")]
            )
            rec.count_cod_pending = SaleOrder.search_count(
                so_domain
                + [
                    ("posta_cod_collection_status", "=", "pending"),
                    "|",
                    ("shopify_payment_gateway", "ilike", "cod"),
                    ("shopify_payment_gateway", "ilike", "cash on delivery"),
                ]
            )
            rec.count_cod_mismatch = SaleOrder.search_count(
                so_domain + [("posta_cod_collection_status", "=", "amount_mismatch")]
            )
            if "posta.cod.event" in self.env:
                rec.count_posta_events_failed = PostaEvent.search_count(
                    [("state", "=", "failed")]
                )
                rec.count_posta_events_open = PostaEvent.search_count(
                    [("state", "=", "received")]
                )
            else:
                rec.count_posta_events_failed = 0
                rec.count_posta_events_open = 0
            rec.count_carrier_cost_pending = ShipCost.search_count(
                [("company_id", "=", company.id), ("state", "in", ("draft", "diff"))]
            )
            rec.count_shipping_adj_open = Adjustment.search_count(
                [
                    ("company_id", "=", company.id),
                    ("category", "=", "shipping_diff"),
                    ("state", "in", ("draft", "pending_config", "error")),
                ]
            )
            rec.count_undelivered_review = Adjustment.search_count(
                [
                    ("company_id", "=", company.id),
                    ("category", "=", "undelivered_shipping"),
                    ("state", "=", "review"),
                ]
            )

    def _action_open(self, name, model, domain, view_mode="list,form"):
        return {
            "type": "ir.actions.act_window",
            "name": name,
            "res_model": model,
            "view_mode": view_mode,
            "domain": domain,
            "target": "current",
        }

    def action_open_shipments_in_progress(self):
        self.ensure_one()
        return self._action_open(
            _("Shipments in progress"),
            "sale.order",
            [
                ("company_id", "=", self.company_id.id),
                ("shopify_order_id", "!=", False),
                ("izone_shipment_outcome", "=", "in_progress"),
            ],
        )

    def action_open_cod_pending(self):
        self.ensure_one()
        return self._action_open(
            _("COD — pending collection"),
            "sale.order",
            [
                ("company_id", "=", self.company_id.id),
                ("shopify_order_id", "!=", False),
                ("posta_cod_collection_status", "=", "pending"),
                "|",
                ("shopify_payment_gateway", "ilike", "cod"),
                ("shopify_payment_gateway", "ilike", "cash on delivery"),
            ],
        )

    def action_open_cod_mismatch(self):
        self.ensure_one()
        return self._action_open(
            _("COD — amount mismatch"),
            "sale.order",
            [
                ("company_id", "=", self.company_id.id),
                ("shopify_order_id", "!=", False),
                ("posta_cod_collection_status", "=", "amount_mismatch"),
            ],
        )

    def action_open_posta_events_failed(self):
        self.ensure_one()
        return self._action_open(
            _("Posta COD events — failed"),
            "posta.cod.event",
            [("state", "=", "failed")],
        )

    def action_open_posta_events_open(self):
        self.ensure_one()
        return self._action_open(
            _("Posta COD events — to process"),
            "posta.cod.event",
            [("state", "=", "received")],
        )

    def action_open_carrier_costs(self):
        self.ensure_one()
        return self._action_open(
            _("Carrier shipping costs"),
            "shopify.shipping.cost.line",
            [("company_id", "=", self.company_id.id)],
        )

    def action_open_shipping_adjustments(self):
        self.ensure_one()
        return self._action_open(
            _("Carrier fee adjustments (open)"),
            "shopify.financial.adjustment",
            [
                ("company_id", "=", self.company_id.id),
                ("category", "=", "shipping_diff"),
                ("state", "in", ("draft", "pending_config", "error")),
            ],
        )

    def action_open_undelivered_review(self):
        self.ensure_one()
        return self._action_open(
            _("Undelivered shipping — review"),
            "shopify.financial.adjustment",
            [
                ("company_id", "=", self.company_id.id),
                ("category", "=", "undelivered_shipping"),
                ("state", "=", "review"),
            ],
        )

    def action_open_deliveries(self):
        return self.env.ref(
            "custom_odoo_shopify_connector.action_shopify_deliveries"
        ).read()[0]

    def action_open_finance_settings(self):
        return self.env.ref(
            "custom_odoo_shopify_connector.action_izone_finance_config"
        ).read()[0]