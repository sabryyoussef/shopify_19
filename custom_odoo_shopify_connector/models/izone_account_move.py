# -*- coding: utf-8 -*-
from odoo import _, api, fields, models
from odoo.exceptions import UserError


class AccountMove(models.Model):
    _inherit = "account.move"

    shopify_adjustment_key = fields.Char(
        string="Reconciliation Key",
        index=True,
        copy=False,
        readonly=True,
        help="Idempotency key of the iZone reconciliation / import row that generated "
        "this document (prevents duplicate documents on reruns).",
    )
    shopify_adjustment_id = fields.Many2one(
        "shopify.financial.adjustment",
        string="Reconciliation Adjustment",
        copy=False,
        readonly=True,
        index="btree_not_null",
    )

    def action_post(self):
        for move in self:
            adj = move.shopify_adjustment_id
            if not adj or adj.category not in ("paymob_discount", "paymob_commission"):
                continue
            adj._check_paymob_document()
            if adj.category == "paymob_commission" and adj.paymob_reconciliation_id._settled_payout_lines():
                raise UserError(_("Commission already recognized by a posted payout."))
            if adj.category == "paymob_discount":
                if move.move_type != "out_refund":
                    raise UserError(_("Legacy clearing-only campaign document requires correction before posting."))
                recon = adj.paymob_reconciliation_id
                gap = recon._discount_invoice_total(adj.sale_order_id) - recon._merchant_collected()
                if gap < move.amount_total - 0.01:
                    raise UserError(_("Invoice discount changed; review this campaign credit before posting."))
        result = super().action_post()
        for move in self.filtered(lambda m: m.move_type == "out_refund" and m.shopify_adjustment_id.category == "paymob_discount"):
            invoice = move.reversed_entry_id
            lines = (invoice.line_ids | move.line_ids).filtered(
                lambda l: l.account_id.account_type == "asset_receivable" and not l.reconciled
            )
            if invoice.state == "posted":
                for account in lines.account_id:
                    lines.filtered(lambda l: l.account_id == account).reconcile()
        return result

    # Display-only Paymob breakdown. Source of truth remains sale.order.paymob_*.
    paymob_sale_order_id = fields.Many2one(
        "sale.order",
        string="Paymob Sale Order",
        compute="_compute_paymob_settlement_display",
        help="Sale order used as the source of Paymob gross / fee / net amounts.",
    )
    paymob_reconciliation_id = fields.Many2one(
        "shopify.paymob.reconciliation",
        string="Paymob Reconciliation",
        compute="_compute_paymob_settlement_display",
        help="Linked Paymob reconciliation row when available.",
    )
    paymob_gross_payment = fields.Float(
        string="Paymob Gross / Card Charge",
        compute="_compute_paymob_settlement_display",
        digits="Product Price",
        help="Actual Paymob card charge, including CAF when present.",
    )
    paymob_discount_amount = fields.Float(
        string="Paymob Campaign",
        compute="_compute_paymob_settlement_display",
        digits="Product Price",
        help="Paymob campaign discount. Does not include CAF.",
    )
    paymob_caf_amount = fields.Float(
        string="Paymob CAF",
        compute="_compute_paymob_settlement_display",
        digits="Product Price",
        help="Instant-refund CAF paid by the customer. Display only.",
    )
    paymob_fee_amount = fields.Float(
        string="Paymob Fee",
        compute="_compute_paymob_settlement_display",
        digits="Product Price",
        help="Paymob commission / fees (from the linked sale order).",
    )
    paymob_net_settlement = fields.Float(
        string="Paymob Net Settlement",
        compute="_compute_paymob_settlement_display",
        digits="Product Price",
        help="Amount received after Paymob fees (from the linked sale order).",
    )
    paymob_has_settlement = fields.Boolean(
        compute="_compute_paymob_settlement_display",
    )

    _shopify_adjustment_key_uniq = models.Constraint(
        "unique(shopify_adjustment_key)",
        "A document was already generated for this reconciliation key.",
    )

    @api.depends(
        "invoice_origin",
        "invoice_line_ids.sale_line_ids.order_id",
        "invoice_line_ids.sale_line_ids.order_id.paymob_gross_payment",
        "invoice_line_ids.sale_line_ids.order_id.paymob_discount_amount",
        "invoice_line_ids.sale_line_ids.order_id.paymob_caf_amount",
        "invoice_line_ids.sale_line_ids.order_id.paymob_fee_amount",
        "invoice_line_ids.sale_line_ids.order_id.paymob_net_settlement",
        "shopify_adjustment_id",
        "shopify_adjustment_id.sale_order_id",
        "shopify_adjustment_id.sale_order_id.paymob_gross_payment",
        "shopify_adjustment_id.sale_order_id.paymob_fee_amount",
        "shopify_adjustment_id.sale_order_id.paymob_net_settlement",
        "shopify_adjustment_id.paymob_reconciliation_id",
        "shopify_adjustment_id.paymob_reconciliation_id.gross_amount",
        "shopify_adjustment_id.paymob_reconciliation_id.commission_amount",
        "shopify_adjustment_id.paymob_reconciliation_id.net_settlement_amount",
    )
    def _compute_paymob_settlement_display(self):
        SaleOrder = self.env["sale.order"]
        Recon = self.env["shopify.paymob.reconciliation"]
        for move in self:
            order = SaleOrder.browse()
            recon = Recon.browse()
            adj = move.shopify_adjustment_id
            if adj:
                order = adj.sale_order_id
                recon = adj.paymob_reconciliation_id
            if not order:
                orders = move.invoice_line_ids.mapped("sale_line_ids.order_id")
                if len(orders) == 1:
                    order = orders
                elif move.invoice_origin:
                    order = SaleOrder.search([("name", "=", move.invoice_origin)], limit=1)
            if order and not recon:
                recon = Recon.search(
                    [
                        ("sale_order_id", "=", order.id),
                        ("sync_status", "in", ("matched", "mismatch", "reconciled")),
                    ],
                    order="id desc",
                    limit=1,
                )
            # Source of truth: sale.order fields written by Paymob reconciliation.
            # Fallback to the recon row only when the SO has not been populated yet.
            if order and (
                order.paymob_gross_payment
                or order.paymob_fee_amount
                or order.paymob_net_settlement
                or order.paymob_discount_amount
                or order.paymob_caf_amount
            ):
                gross = order.paymob_gross_payment
                campaign = order.paymob_discount_amount
                caf = order.paymob_caf_amount
                fee = order.paymob_fee_amount
                net = order.paymob_net_settlement
            elif recon:
                gross = recon.gross_amount
                campaign = recon.paymob_discount_amount
                caf = recon.paymob_caf_amount
                fee = recon.commission_amount
                net = recon.net_settlement_amount
            else:
                gross = campaign = caf = fee = net = 0.0
            move.paymob_sale_order_id = order
            move.paymob_reconciliation_id = recon
            move.paymob_gross_payment = gross
            move.paymob_discount_amount = campaign
            move.paymob_caf_amount = caf
            move.paymob_fee_amount = fee
            move.paymob_net_settlement = net
            move.paymob_has_settlement = bool(order or recon) and bool(
                gross or campaign or caf or fee or net
            )

    def action_open_paymob_reconciliation(self):
        self.ensure_one()
        if not self.paymob_reconciliation_id:
            return False
        return {
            "type": "ir.actions.act_window",
            "name": "Paymob Reconciliation",
            "res_model": "shopify.paymob.reconciliation",
            "res_id": self.paymob_reconciliation_id.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_post(self):
        res = super().action_post()
        Adjustment = self.env["shopify.financial.adjustment"].sudo()
        for move in self.filtered(lambda m: m.state == "posted"):
            adjs = Adjustment.search([("move_id", "=", move.id)])
            if move.shopify_adjustment_id:
                adjs |= move.shopify_adjustment_id
            adjs._sync_message_with_move()
        return res
