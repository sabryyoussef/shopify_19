# -*- coding: utf-8 -*-
"""WP1060 Phase 3D — lifecycle, membership source, dashboard, import."""
import json

from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services import posta_shipping_fee_batch_core as batch_core
from .test_wp1060_posta_shipping_fee import TestWp1060PostaShippingFee


@tagged("post_install", "-at_install", "wp1060_phase3d", "wp1060_posta", "izone_finance")
class TestWp1060Phase3DClosure(TestWp1060PostaShippingFee):
    def test_review_never_shows_accounting_complete(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "P3D-BAD-2",
                "settlement_ref": "P3D-REVIEW-ACCT",
                "total_fees": 50,
                "allocation_mode": batch_core.ALLOC_EXPLICIT,
                "state": "review",
            }
        )
        BatchLine.create(
            {"batch_id": batch.id, "shipment_ref": "P3D-S1", "allocated_fee": 50.0}
        )
        batch.flush_recordset()
        self.assertEqual(batch.accounting_state, "pending")

    def test_valid_batch_auto_done_without_repair(self):
        self._order("P3D-DONE", posta_tracking_ref="P3D-DONE-1", shopify_payment_gateway="cash_on_delivery")
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "P3D auto done",
                "settlement_ref": "P3D-AUTO-DONE",
                "total_fees": 50,
                "allocation_mode": batch_core.ALLOC_EXPLICIT,
            }
        )
        BatchLine.create(
            {"batch_id": batch.id, "shipment_ref": "P3D-DONE-1", "allocated_fee": 50.0}
        )
        batch.action_process_allocations()
        cost = self.env["shopify.shipping.cost.line"].search(
            [("shipment_ref", "=", "P3D-DONE-1")], limit=1
        )
        cost.posta_fee_adjustment_id.action_generate_document()
        batch.invalidate_recordset()
        self.assertEqual(batch.state, "done")
        self.assertEqual(batch.accounting_state, "complete")

    def test_live_source_blocks_until_verified_import(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "Live QA fixture",
                "settlement_ref": "bosta-live:P3D-GATE",
                "total_fees": 50,
                "settlement_source": "live_bosta",
                "mock_adapter_label": "WP1060_LIVE_BOSTA_API_V2_READONLY",
                "membership_verified": False,
            }
        )
        BatchLine.create(
            {"batch_id": batch.id, "shipment_ref": "P3D-LIVE-G", "allocated_fee": 50.0}
        )
        with self.assertRaises(UserError):
            batch.write({"settlement_source": "synthetic_mock"})
        with self.assertRaises(UserError):
            batch.write({"membership_verified": True})
        report = {
            "settlement_ref": batch.settlement_ref,
            "shipments": [{"shipment_ref": "P3D-LIVE-G", "allocated_fee": 50.0}],
        }
        batch.apply_verified_settlement_report(report)
        self.assertTrue(batch.membership_verified)
        self.assertEqual(batch.settlement_source, "imported_verified")

    def test_posta_generate_hidden_after_move(self):
        self._order("P3D-GEN", posta_tracking_ref="P3D-GEN-1", shopify_payment_gateway="cash_on_delivery")
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        batch = Batch.create(
            {
                "name": "P3D generate",
                "settlement_ref": "P3D-GEN",
                "total_fees": 40,
            }
        )
        BatchLine.create(
            {"batch_id": batch.id, "shipment_ref": "P3D-GEN-1", "allocated_fee": 40.0}
        )
        batch.action_process_allocations()
        cost = self.env["shopify.shipping.cost.line"].search(
            [("shipment_ref", "=", "P3D-GEN-1")], limit=1
        )
        self.assertTrue(cost.posta_can_generate_entry)
        cost.posta_fee_adjustment_id.action_generate_document()
        cost.invalidate_recordset()
        self.assertFalse(cost.posta_can_generate_entry)

    def test_import_wizard_json(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        batch = Batch.create(
            {
                "name": "Import wizard",
                "settlement_ref": "P3D-WIZ",
                "total_fees": 25,
                "settlement_source": "live_bosta",
                "membership_verified": False,
            }
        )
        wiz = self.env["shopify.posta.settlement.import.wizard"].create(
            {
                "batch_id": batch.id,
                "report_json": json.dumps(
                    {
                        "settlement_ref": "P3D-WIZ",
                        "shipments": [{"shipment_ref": "P3D-W1", "allocated_fee": 25}],
                    }
                ),
            }
        )
        wiz.action_apply()
        self.assertEqual(len(batch.line_ids), 1)
        self.assertTrue(batch.membership_verified)

    def test_import_rejects_duplicate_shipments(self):
        batch = self.env["shopify.posta.shipping.fee.batch"].create(
            {
                "name": "Dup",
                "settlement_ref": "P3D-DUP2",
                "total_fees": 50,
                "settlement_source": "live_bosta",
            }
        )
        with self.assertRaises(UserError):
            batch.apply_verified_settlement_report(
                {
                    "settlement_ref": "P3D-DUP2",
                    "shipments": [
                        {"shipment_ref": "A", "allocated_fee": 25},
                        {"shipment_ref": "A", "allocated_fee": 25},
                    ],
                }
            )


@tagged("post_install", "-at_install", "wp1060_phase3d")
class TestWp1060Phase3DDashboard(TransactionCase):
    def test_carrier_counter_includes_posta_diff(self):
        Dashboard = self.env["izone.bosta.operations.dashboard"]
        Ship = self.env["shopify.shipping.cost.line"].sudo()
        company = self.env.company
        rec = Dashboard.create({"company_id": company.id})
        domain = Dashboard._domain_carrier_costs_pending(company.id)
        diff_posta = Ship.search_count(
            domain
            + [("is_posta_fee_line", "=", True), ("state", "=", "diff")]
        )
        self.assertEqual(rec.count_carrier_cost_pending, Ship.search_count(domain))
        if diff_posta:
            self.assertGreaterEqual(rec.count_carrier_cost_pending, diff_posta)