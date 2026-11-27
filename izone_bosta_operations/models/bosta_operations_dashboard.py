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
    count_posta_fees_open = fields.Integer(compute="_compute_metrics")
    count_posta_fees_review = fields.Integer(compute="_compute_metrics")
    count_posta_unmatched = fields.Integer(compute="_compute_metrics")
    count_posta_batches_review = fields.Integer(compute="_compute_metrics")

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
                self._domain_carrier_costs_pending(company.id)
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
            rec.count_posta_fees_open = ShipCost.search_count(
                [
                    ("company_id", "=", company.id),
                    ("is_posta_fee_line", "=", True),
                    ("posta_recon_status", "=", "open"),
                ]
            )
            rec.count_posta_fees_review = Adjustment.search_count(
                [
                    ("company_id", "=", company.id),
                    ("category", "=", "posta_shipping_fee"),
                    ("state", "in", ("review", "pending_config")),
                ]
            )
            rec.count_posta_unmatched = ShipCost.search_count(
                [
                    ("company_id", "=", company.id),
                    ("is_posta_fee_line", "=", True),
                    ("posta_recon_status", "=", "unmatched"),
                ]
            )
            Batch = self.env.get("shopify.posta.shipping.fee.batch")
            if Batch is not None:
                rec.count_posta_batches_review = Batch.search_count(
                    [("company_id", "=", company.id), ("state", "=", "review")]
                )
            else:
                rec.count_posta_batches_review = 0

    @api.model
    def _domain_carrier_costs_pending(self, company_id):
        """Open carrier differences — exclude posted / skipped Posta fee lines."""
        return [
            ("company_id", "=", company_id),
            "|",
            "&",
            ("is_posta_fee_line", "=", False),
            ("state", "in", ("draft", "diff")),
            "&",
            "&",
            ("is_posta_fee_line", "=", True),
            ("state", "=", "diff"),
            ("posta_recon_status", "in", ("open", "review", "unmatched")),
        ]

    @api.model
    def _domain_posta_fees_open(self, company_id):
        return [
            ("company_id", "=", company_id),
            ("is_posta_fee_line", "=", True),
            ("posta_recon_status", "=", "open"),
        ]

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
            self._domain_carrier_costs_pending(self.company_id.id),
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

    def action_open_posta_shipping_fees(self):
        self.ensure_one()
        action = self.env.ref(
            "custom_odoo_shopify_connector.action_posta_shipping_fee_lines"
        ).read()[0]
        action["domain"] = self._domain_posta_fees_open(self.company_id.id)
        return action

    def action_open_posta_fee_adjustments(self):
        self.ensure_one()
        action = self.env.ref(
            "custom_odoo_shopify_connector.action_posta_fee_adjustments"
        ).read()[0]
        action["domain"] = [
            ("company_id", "=", self.company_id.id),
            ("category", "=", "posta_shipping_fee"),
            ("state", "in", ("review", "pending_config")),
        ]
        return action

    def action_open_posta_unmatched(self):
        self.ensure_one()
        action = self.action_open_posta_shipping_fees()
        action["domain"] = [
            ("company_id", "=", self.company_id.id),
            ("is_posta_fee_line", "=", True),
            ("posta_recon_status", "=", "unmatched"),
        ]
        return action

    def action_open_posta_batches(self):
        self.ensure_one()
        action = self.env.ref(
            "custom_odoo_shopify_connector.action_posta_fee_batches"
        ).read()[0]
        action["domain"] = [
            ("company_id", "=", self.company_id.id),
            ("state", "=", "review"),
        ]
        return action