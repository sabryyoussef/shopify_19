from collections import Counter, defaultdict

from odoo import api, fields, models
from odoo.exceptions import AccessError


class PaymobSyncTransaction(models.Model):
    _inherit = "paymob.sync.transaction"

    sale_order_id = fields.Many2one(
        "sale.order",
        string="Odoo Sales Order",
        compute="_compute_sale_order_id",
        readonly=True,
    )

    @api.depends("merchant_order_id", "transaction_type", "success", "pending", "company_id")
    @api.depends_context("uid", "company", "allowed_company_ids")
    def _compute_sale_order_id(self):
        for transaction in self:
            transaction.sale_order_id = False

        eligible = self.filtered(
            lambda transaction: (
                transaction.transaction_type == "sale"
                and transaction.success
                and not transaction.pending
                and bool((transaction.merchant_order_id or "").strip())
                and transaction.merchant_order_id == transaction.merchant_order_id.strip()
            )
        )
        if not eligible:
            return

        refs_by_id = {
            transaction.id: transaction.merchant_order_id
            for transaction in eligible
        }
        company_ids = set(eligible.mapped("company_id").ids)

        try:
            candidates = self.env["paymob.sync.transaction"].search(
                [
                    ("merchant_order_id", "in", list(set(refs_by_id.values()))),
                    ("transaction_type", "=", "sale"),
                    ("success", "=", True),
                    ("pending", "=", False),
                ]
            )
            transaction_counts = Counter(row.merchant_order_id for row in candidates)
            unique_keys = {
                (ref, company_id)
                for ref, company_id in (
                    (transaction.merchant_order_id, transaction.company_id.id)
                    for transaction in eligible
                )
                if transaction_counts[ref] == 1
            }
            if not unique_keys:
                return

            unique_refs = {ref for ref, _company_id in unique_keys}
            unique_company_ids = {company_id for _ref, company_id in unique_keys}
            payments = self.env["shopify.external.payment"].search(
                [
                    ("external_payment_id", "in", list(unique_refs)),
                    ("kind", "=", "sale"),
                    ("status", "=", "success"),
                    ("company_id", "in", list(unique_company_ids)),
                    ("sale_order_id.state", "!=", "cancel"),
                ]
            )
            candidate_order_ids = payments.mapped("sale_order_id").ids
            readable_orders = self.env["sale.order"].search(
                [
                    ("id", "in", candidate_order_ids),
                    ("company_id", "in", list(unique_company_ids)),
                    ("state", "!=", "cancel"),
                ]
            )
        except AccessError:
            return

        orders_by_id = {order.id: order for order in readable_orders}
        orders_by_key = defaultdict(set)
        for payment in payments:
            order = payment.sale_order_id
            if order.id in orders_by_id:
                orders_by_key[(payment.external_payment_id, order.company_id.id)].add(order.id)

        for transaction in eligible:
            key = (refs_by_id[transaction.id], transaction.company_id.id)
            if transaction_counts[key[0]] != 1:
                continue
            order_ids = orders_by_key.get(key, set())
            if len(order_ids) == 1:
                transaction.sale_order_id = orders_by_id[next(iter(order_ids))]

    def action_open_sale_order(self):
        """Navigation only: open the matched Sales Order (respects record rules)."""
        self.ensure_one()
        order = self.sale_order_id
        if not order:
            return False
        order.check_access("read")
        return {
            "type": "ir.actions.act_window",
            "res_model": "sale.order",
            "res_id": order.id,
            "view_mode": "form",
            "views": [(False, "form")],
            "target": "current",
        }
