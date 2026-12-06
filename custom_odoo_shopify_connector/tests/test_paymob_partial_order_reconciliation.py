# -*- coding: utf-8 -*-
from odoo.tests import tagged

from .test_izone_finance import IzoneFinanceCommon, TestIzonePaymobReconciliation


@tagged("post_install", "-at_install", "izone_finance", "paymob_partial")
class TestPaymobPartialOrderReconciliation(TestIzonePaymobReconciliation):
    def test_inflated_shopify_total_not_used_as_baseline(self):
        order = self._order("PM23480", price=970.0)
        order.write({"shopify_order_total": 1960.0})
        order._sync_shopify_external_payments(
            [
                {"id": 1, "kind": "sale", "status": "success", "amount": "921.50", "payment_id": "pm23480-a"},
                {"id": 2, "kind": "sale", "status": "success", "amount": "85.50", "payment_id": "pm23480-b"},
            ]
        )
        first = self._ingest("pm23480-a", "547279534", 921.50, fee=1.0)
        second = self._ingest("pm23480-b", "548298733", 85.50, fee=1.0)
        self.assertEqual(first.sale_order_id, order)
        self.assertEqual(second.sale_order_id, order)
        self.assertAlmostEqual(first.original_amount, 970.0)
        self.assertAlmostEqual(second.original_amount, 970.0)
        self.assertAlmostEqual(first.difference_amount, 0.0)
        self.assertAlmostEqual(second.difference_amount, -37.0)
        self.assertEqual(first.sync_status, "mismatch")
        self.assertEqual(second.sync_status, "mismatch")

    def test_two_partial_payments_match_full_order(self):
        order = self._order("PMPART200", price=200.0)
        order._sync_shopify_external_payments(
            [
                {"id": 21, "kind": "sale", "status": "success", "amount": "120.00", "payment_id": "pp-a"},
                {"id": 22, "kind": "sale", "status": "success", "amount": "80.00", "payment_id": "pp-b"},
            ]
        )
        first = self._ingest("pp-a", 88001, 120.0)
        second = self._ingest("pp-b", 88002, 80.0)
        self.assertEqual(first.sale_order_id, order)
        self.assertEqual(second.sale_order_id, order)
        self.assertEqual(first.sync_status, "matched")
        self.assertEqual(second.sync_status, "matched")