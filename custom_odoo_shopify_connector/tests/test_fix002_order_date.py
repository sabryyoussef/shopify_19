# -*- coding: utf-8 -*-
"""IZONE-TRAINING-FIX-002: Shopify order date survives confirmation."""
from datetime import datetime

from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install", "fix002")
class TestFix002OrderDate(TransactionCase):
    def _order(self, shopify_id):
        partner = self.env["res.partner"].create({"name": "FIX002 TEST Date Customer"})
        product = self.env["product.product"].create({"name": "FIX002 TEST Date Product", "type": "consu"})
        vals = {
            "partner_id": partner.id,
            "date_order": datetime(2026, 9, 30, 10, 15, 0),
            "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
        }
        if shopify_id:
            vals["shopify_order_id"] = shopify_id
        return self.env["sale.order"].create(vals)

    def test_shopify_order_date_preserved_on_confirm(self):
        order = self._order("FIX002-TEST-930001")
        order.action_confirm()
        self.assertEqual(order.state, "sale")
        self.assertEqual(order.date_order, datetime(2026, 9, 30, 10, 15, 0))

    def test_non_shopify_order_keeps_odoo_behaviour(self):
        order = self._order(False)
        order.action_confirm()
        self.assertNotEqual(order.date_order, datetime(2026, 9, 30, 10, 15, 0))
