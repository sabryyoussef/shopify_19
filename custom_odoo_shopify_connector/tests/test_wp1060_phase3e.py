# -*- coding: utf-8 -*-
"""WP1060 Phase 3E — messages, lifecycle, import, dashboard."""
import json

from odoo.exceptions import UserError
from odoo.tests import tagged

from ..services import izone_finance_core as core
from ..services import posta_shipping_fee_batch_core as batch_core
from .test_wp1060_posta_shipping_fee import TestWp1060PostaShippingFee


@tagged("post_install", "-at_install", "wp1060_phase3e", "wp1060_posta", "izone_finance")
class TestWp1060Phase3E(TestWp1060PostaShippingFee):
    def test_posted_move_syncs_adjustment_message(self):
        self._order("P3E-MSG", posta_tracking_ref="P3E-MSG-1", shopify_payment_gateway="cash_on_delivery")
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "P3E-MSG-1", "actual_fee": 40.0}
        )
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        self.assertIn("draft", (adj.message or "").lower())
        adj.move_id.action_post()
        adj.invalidate_recordset()
        self.assertIn("posted", (adj.message or "").lower())
        self.assertNotIn("(draft)", adj.message or "")

    def test_import_rejects_duplicate_shipments(self):
        batch = self.env["shopify.posta.shipping.fee.batch"].create(
            {
                "name": "Dup import",
                "settlement_ref": "P3E-DUP",
                "total_fees": 50,
                "settlement_source": "live_bosta",
            }
        )
        with self.assertRaises(UserError):
            batch.apply_verified_settlement_report(
                {
                    "settlement_ref": "P3E-DUP",
                    "shipments": [
                        {"shipment_ref": "S1", "allocated_fee": 25},
                        {"shipment_ref": "S1", "allocated_fee": 25},
                    ],
                }
            )

    def test_conflict_batch_stays_review_not_done(self):
        batch = self.env["shopify.posta.shipping.fee.batch"].create(
            {
                "name": "Conflict",
                "settlement_ref": "P3E-CONFLICT",
                "total_fees": 80,
            }
        )
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        BatchLine.create({"batch_id": batch.id, "shipment_ref": "P3E-X", "allocated_fee": 30})
        batch._auto_reconcile_batch_state()
        self.assertNotEqual(batch.total_fees, sum(batch.line_ids.mapped("allocated_fee")))
        self.assertEqual(batch.state, "review")

    def test_repair_raises_when_consistent(self):
        self._order("P3E-RPR", posta_tracking_ref="P3E-RPR-1", shopify_payment_gateway="cash_on_delivery")
        batch = self.env["shopify.posta.shipping.fee.batch"].create(
            {
                "name": "OK batch",
                "settlement_ref": "P3E-OK",
                "total_fees": 50,
                "allocation_mode": batch_core.ALLOC_EXPLICIT,
            }
        )
        self.env["shopify.posta.shipping.fee.batch.line"].create(
            {"batch_id": batch.id, "shipment_ref": "P3E-RPR-1", "allocated_fee": 50}
        )
        batch.action_process_allocations()
        cost = self.env["shopify.shipping.cost.line"].search(
            [("shipment_ref", "=", "P3E-RPR-1")], limit=1
        )
        cost.posta_fee_adjustment_id.action_generate_document()
        cost.posta_fee_adjustment_id.move_id.action_post()
        batch.invalidate_recordset()
        self.assertEqual(batch.state, "done")
        with self.assertRaises(UserError):
            batch.action_repair_inconsistent_state()

    def test_negative_fee_actionable_message(self):
        self._order(
            "P3E-NEG",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="P3E-NEG-1",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "P3E-NEG-1", "actual_fee": -10.0}
        )
        self.assertIn("negative", (line.posta_fee_adjustment_id.message or "").lower())
        self.assertNotEqual(line.posta_fee_adjustment_id.message, "negative_fee_correction")

    def test_generate_entry_idempotent(self):
        self._order("P3E-IDEM", posta_tracking_ref="P3E-IDEM-1", shopify_payment_gateway="cash_on_delivery")
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "P3E-IDEM-1", "actual_fee": 35.0}
        )
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        mid = adj.move_id.id
        adj.action_generate_document()
        self.assertEqual(adj.move_id.id, mid)


from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "wp1060_phase3e")
class TestWp1060Phase3EDashboard(TransactionCase):
    def test_carrier_domain_excludes_posted_posta_diff(self):
        Dashboard = self.env["izone.bosta.operations.dashboard"]
        domain = Dashboard._domain_carrier_costs_pending(self.env.company.id)
        posted_diff = self.env["shopify.shipping.cost.line"].sudo().search(
            domain
            + [
                ("is_posta_fee_line", "=", True),
                ("posta_recon_status", "=", "posted"),
            ]
        )
        self.assertFalse(posted_diff)