# -*- coding: utf-8 -*-
import unittest

from odoo.addons.custom_odoo_shopify_connector.services import izone_finance_core as core


class TestPaymobOrderAggregation(unittest.TestCase):
    def test_baseline_prefers_odoo_when_shopify_stale_high(self):
        self.assertEqual(
            core.paymob_payment_baseline(970.0, 1960.0, 0.0),
            970.0,
        )

    def test_baseline_uses_invoice_when_present(self):
        self.assertEqual(
            core.paymob_payment_baseline(970.0, 1960.0, 965.0),
            965.0,
        )

    def test_two_partials_match_order_23480_pattern(self):
        packed = core.reconcile_paymob_order_transactions(970.0, [921.50, 85.50])
        self.assertEqual(len(packed["transactions"]), 2)
        self.assertAlmostEqual(packed["transactions"][0]["difference"], 0.0)
        self.assertAlmostEqual(packed["transactions"][1]["difference"], -37.0)
        self.assertEqual(packed["order"]["status"], core.RECON_OVER)

    def test_two_partials_exact_match(self):
        packed = core.reconcile_paymob_order_transactions(200.0, [120.0, 80.0])
        self.assertEqual(packed["order"]["status"], core.RECON_MATCH)
        self.assertEqual(packed["transactions"][0]["difference"], 0.0)
        self.assertEqual(packed["transactions"][1]["difference"], 0.0)

    def test_single_transaction_unchanged(self):
        packed = core.reconcile_paymob_order_transactions(100.0, [95.0])
        self.assertAlmostEqual(packed["transactions"][0]["difference"], 5.0)


if __name__ == "__main__":
    unittest.main()