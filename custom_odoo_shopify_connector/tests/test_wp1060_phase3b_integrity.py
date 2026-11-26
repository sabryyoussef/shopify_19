# -*- coding: utf-8 -*-
"""WP1060 Phase 3B — accounting integrity."""
from odoo.tests import tagged

from ..services import posta_shipping_fee_batch_core as batch_core
from .test_wp1060_posta_shipping_fee import TestWp1060PostaShippingFee


@tagged("post_install", "-at_install", "wp1060_phase3b", "wp1060_posta", "izone_finance")
class TestWp1060Phase3BIntegrity(TestWp1060PostaShippingFee):
    def test_allocation_syncs_draft_journal_amount(self):
        self._order("P3B-COD", posta_tracking_ref="P3B-TRK-1", shopify_payment_gateway="cash_on_delivery")
        Ship = self.env["shopify.shipping.cost.line"]
        line = Ship.record_posta_shipping_fee({"shipment_ref": "P3B-TRK-1", "actual_fee": 50.0})
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        self.assertTrue(adj.move_id)
        self.assertEqual(adj.move_id.state, "draft")
        sync = line._align_posta_fee_to_allocation(60.0, settlement_ref="P3B-SET", batch_id=None)
        self.assertEqual(sync, "ok")
        self.assertEqual(adj.amount, 60.0)
        self.assertEqual(line.actual_shipping, 60.0)
        move_total = sum(adj.move_id.line_ids.mapped("debit"))
        self.assertEqual(move_total, 60.0)

    def test_posted_mismatch_blocks_silent_complete(self):
        self._order("P3B-POSTED", posta_tracking_ref="P3B-TRK-2", shopify_payment_gateway="cash_on_delivery")
        Ship = self.env["shopify.shipping.cost.line"]
        line = Ship.record_posta_shipping_fee({"shipment_ref": "P3B-TRK-2", "actual_fee": 50.0})
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        adj.move_id.action_post()
        sync = line._align_posta_fee_to_allocation(60.0, settlement_ref="P3B-SET", batch_id=None)
        self.assertEqual(sync, "posted_mismatch")

    def test_empty_batch_cannot_be_done(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        batch = Batch.create(
            {
                "name": "Empty",
                "settlement_ref": "P3B-EMPTY",
                "total_fees": 10,
                "membership_verified": True,
            }
        )
        batch._auto_reconcile_batch_state()
        self.assertEqual(batch.state, "review")
        self.assertIn(batch.accounting_state, ("n/a", "pending"))

    def test_weighted_batch_integrity_after_process(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "Weighted integrity",
                "settlement_ref": "P3B-WEIGHT",
                "total_fees": 60,
                "allocation_mode": batch_core.ALLOC_EXPLICIT,
                "membership_verified": True,
            }
        )
        self._order("P3B-W1", posta_tracking_ref="P3B-W1", shopify_payment_gateway="cash_on_delivery")
        BatchLine.create(
            {"batch_id": batch.id, "shipment_ref": "P3B-W1", "allocated_fee": 60.0}
        )
        batch.action_process_allocations()
        batch._auto_reconcile_batch_state()
        line = self.env["shopify.shipping.cost.line"].search(
            [("shipment_ref", "=", "P3B-W1")], limit=1
        )
        self.assertEqual(line.actual_shipping, 60.0)
        self.assertEqual(line.posta_fee_adjustment_id.amount, 60.0)
        if not batch._allocation_accounting_pending():
            self.assertEqual(batch.accounting_state, "complete")