# -*- coding: utf-8 -*-
"""Stored Shopify payment reference used to attach a Paymob transaction.

``external_payment_id`` is Shopify's transaction ``payment_id``. For Paymob
that equals ``merchant_order_id``. The Paymob transaction id is not present
on the Shopify transaction.
"""
import logging

from odoo import fields, models

from ..services.shopify_payment_identity import sale_payment_transactions

_logger = logging.getLogger(__name__)


class ShopifyExternalPayment(models.Model):
    _name = "shopify.external.payment"
    _description = "Shopify External Payment Reference"
    _order = "id"

    sale_order_id = fields.Many2one("sale.order", required=True, ondelete="cascade", index=True)
    company_id = fields.Many2one(related="sale_order_id.company_id", store=True, index=True)
    external_payment_id = fields.Char(
        string="External Payment Reference",
        required=True,
        index=True,
        help="Shopify transaction payment_id. For Paymob this is the merchant order id.",
    )
    shopify_transaction_id = fields.Char(string="Shopify Transaction ID", index=True)
    kind = fields.Char(default="sale")
    status = fields.Char(default="success")
    amount = fields.Char(string="Shopify Transaction Amount")
    gateway = fields.Char()

    _order_external_payment_uniq = models.Constraint(
        "unique(sale_order_id, external_payment_id)",
        "This Shopify payment reference is already stored on the order.",
    )


class SaleOrderShopifyExternalPayment(models.Model):
    _inherit = "sale.order"

    shopify_external_payment_ids = fields.One2many(
        "shopify.external.payment",
        "sale_order_id",
        string="Shopify Payment References",
        copy=False,
    )

    def _sync_shopify_external_payments(self, transactions):
        """Store successful sale payment references. Existing rows are updated."""
        self.ensure_one()
        Reference = self.env["shopify.external.payment"].sudo()
        for item in sale_payment_transactions(transactions):
            current = Reference.search(
                [
                    ("sale_order_id", "=", self.id),
                    ("external_payment_id", "=", item["external_payment_id"]),
                ],
                limit=1,
            )
            if current:
                current.write(item)
            else:
                current = Reference.create(dict(item, sale_order_id=self.id))
        return self.shopify_external_payment_ids
