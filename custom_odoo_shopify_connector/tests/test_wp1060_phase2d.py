# -*- coding: utf-8 -*-
"""WP1060 Phase 2D audit regression (cross-workflow, batch UI, lifecycle)."""
from odoo.tests import tagged

from ..services import posta_shipping_fee_batch_core as batch_core
from .test_izone_finance import IzoneFinanceCommon
from .test_wp1060_posta_shipping_fee import TestWp1060PostaShippingFee


@tagged("post_install", "-at_install", "izone_finance", "wp1060_posta", "wp1060_phase2d")
class TestWp1060Phase2D(TestWp1060PostaShippingFee):
    def test_reconcile_on_posta_line_no_shipping_duplicate(self):
        self._order(
            "WP1060-D1A",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-D1-POSTA",
        )
        posta = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "WP1060-D1-POSTA", "actual_fee": 50.0}
        )
        self.assertTrue(posta.is_posta_fee_line)
        posta.action_reconcile()
        keys = self.env["shopify.financial.adjustment"].search(
            [("external_ref", "=", "WP1060-D1-POSTA")]
        ).mapped("idempotency_key")
        self.assertEqual(len(keys), 1)
        self.assertTrue(keys[0].startswith("posta:fee:"))
        self.assertFalse(any(k.startswith("shipping:bosta:") for k in keys))

    def test_legacy_reconcile_blocked_when_posta_fee_exists(self):
        self._order(
            "WP1060-D1B",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-D1-BOTH",
        )
        Ship = self.env["shopify.shipping.cost.line"]
        Ship.record_posta_shipping_fee({"shipment_ref": "WP1060-D1-BOTH", "actual_fee": 50.0})
        legacy = Ship.record_actual_shipping_cost(
            {"shipment_ref": "WP1060-D1-BOTH", "actual_fee": 45.0, "expected_fee": 40.0}
        )
        legacy.action_reconcile()
        self.assertFalse(legacy.adjustment_id)
        self.assertEqual(
            self.env["shopify.financial.adjustment"].search_count(
                [
                    ("external_ref", "=", "WP1060-D1-BOTH"),
                    ("category", "=", "shipping_diff"),
                ]
            ),
            0,
        )

    def test_shipping_variance_still_allowed_without_posta_fee(self):
        self._order("WP1060-D1C", posta_tracking_ref="WP1060-D1-VAR")
        line = self.env["shopify.shipping.cost.line"].record_actual_shipping_cost(
            {"shipment_ref": "WP1060-D1-VAR", "actual_fee": 55.0, "expected_fee": 50.0}
        )
        line.action_reconcile()
        self.assertEqual(line.adjustment_id.category, "shipping_diff")

    def test_batch_create_auto_idempotency_key(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        batch = Batch.create(
            {
                "name": "Manual UI batch",
                "settlement_ref": "UI-SET-001",
                "total_fees": 100,
                "allocation_mode": batch_core.ALLOC_EQUAL,
            }
        )
        self.assertTrue(batch.idempotency_key)
        self.assertIn("posta:settlement:", batch.idempotency_key)

    def test_batch_equal_split_distribution(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "Equal split",
                "settlement_ref": "UI-EQ-001",
                "total_fees": 80.0,
                "allocation_mode": batch_core.ALLOC_EQUAL,
            }
        )
        BatchLine.create({"batch_id": batch.id, "shipment_ref": "EQ-A", "gross_collected": 100})
        BatchLine.create({"batch_id": batch.id, "shipment_ref": "EQ-B", "gross_collected": 300})
        batch.action_distribute_allocations()
        fees = sorted(batch.line_ids.mapped("allocated_fee"))
        self.assertEqual(fees, [40.0, 40.0])

    def test_batch_weighted_distribution(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "Weighted",
                "settlement_ref": "UI-WT-001",
                "total_fees": 90.0,
                "allocation_mode": batch_core.ALLOC_WEIGHTED,
            }
        )
        BatchLine.create({"batch_id": batch.id, "shipment_ref": "WT-A", "gross_collected": 100})
        BatchLine.create({"batch_id": batch.id, "shipment_ref": "WT-B", "gross_collected": 200})
        batch.action_distribute_allocations()
        by_ref = {l.shipment_ref: l.allocated_fee for l in batch.line_ids}
        self.assertAlmostEqual(by_ref["WT-A"], 30.0)
        self.assertAlmostEqual(by_ref["WT-B"], 60.0)

    def test_posta_fee_sets_source_invoice_on_adjustment(self):
        order = self._order(
            "WP1060-D4-INV",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-D4-INV-T",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "WP1060-D4-INV-T", "actual_fee": 50.0}
        )
        inv = order.invoice_ids[:1]
        self.assertTrue(inv)
        self.assertEqual(line.posta_fee_adjustment_id.invoice_id, inv)
        self.assertEqual(line.invoice_id, inv)

    def test_scenario_b_dr_payable_cr_cod_clearing(self):
        self._order(
            "WP1060-D5-ACC",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-D5-ACC-T",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {
                "shipment_ref": "WP1060-D5-ACC-T",
                "actual_fee": 45.0,
                "expense_accrued": True,
            }
        )
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        move = adj.move_id
        debit = move.line_ids.filtered(lambda l: l.debit > 0)
        credit = move.line_ids.filtered(lambda l: l.credit > 0)
        self.assertEqual(debit.account_id, self.config.shipping_payable_account_id)
        self.assertEqual(credit.account_id, self.acc_cod)