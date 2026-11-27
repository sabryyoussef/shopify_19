# -*- coding: utf-8 -*-
"""WP1060 Phase 3C — cross-batch transaction integrity."""
from odoo.tests import tagged

from ..services import posta_shipping_fee_batch_core as batch_core
from .test_wp1060_posta_shipping_fee import TestWp1060PostaShippingFee


@tagged("post_install", "-at_install", "wp1060_phase3c", "wp1060_posta", "izone_finance")
class TestWp1060Phase3CCrossBatch(TestWp1060PostaShippingFee):
    def test_batch_91_defect_no_cross_batch_mutation(self):
        """Reproduce Instinct batch 91: second settlement must not change the first JE."""
        uid = str(self.id())
        ship = "P3C-EQ-%s" % uid
        set_a = "P3C-SET-A-%s" % uid
        set_b = "P3C-BAD-1-%s" % uid
        self.env["shopify.shipping.cost.line"].sudo().search(
            [("shipment_ref", "=", ship)]
        ).unlink()
        self._order("P3C-EQ", posta_tracking_ref=ship, shopify_payment_gateway="cash_on_delivery")
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch_a = Batch.create(
            {
                "name": "Batch A",
                "settlement_ref": set_a,
                "total_fees": 50,
                "allocation_mode": batch_core.ALLOC_EXPLICIT,
                "membership_verified": True,
            }
        )
        BatchLine.create(
            {"batch_id": batch_a.id, "shipment_ref": ship, "allocated_fee": 50.0}
        )
        batch_a.action_process_allocations()
        cost = self.env["shopify.shipping.cost.line"].search(
            [("shipment_ref", "=", ship)], limit=1
        )
        adj = cost.posta_fee_adjustment_id
        adj.action_generate_document()
        self.assertEqual(adj.amount, 50.0)
        self.assertEqual(cost.posta_settlement_owner, set_a)

        batch_b = Batch.create(
            {
                "name": "Batch B",
                "settlement_ref": set_b,
                "total_fees": 30,
                "allocation_mode": batch_core.ALLOC_EXPLICIT,
                "membership_verified": True,
            }
        )
        BatchLine.create(
            {"batch_id": batch_b.id, "shipment_ref": ship, "allocated_fee": 30.0}
        )
        batch_b.action_process_allocations()
        adj.invalidate_recordset()
        cost.invalidate_recordset()
        self.assertEqual(adj.amount, 50.0)
        self.assertEqual(cost.actual_shipping, 50.0)
        self.assertEqual(batch_b.state, "review")

    def test_live_unverified_blocks_process_and_generate(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "Live unverified",
                "settlement_ref": "bosta-cash-cycle:test",
                "total_fees": 50,
                "settlement_source": "live_bosta",
                "mock_adapter_label": "WP1060_LIVE_BOSTA_API_V2_READONLY",
                "membership_verified": False,
            }
        )
        BatchLine.create(
            {"batch_id": batch.id, "shipment_ref": "P3C-LIVE-1", "allocated_fee": 50.0}
        )
        batch.action_process_allocations()
        self.assertEqual(batch.state, "review")
        self.assertIn("membership", (batch.message or "").lower())