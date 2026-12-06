# -*- coding: utf-8 -*-
"""IZONE-BOSTA-CRP-COMPLETION-014 — Bosta CRP creation from Odoo."""
from odoo.exceptions import UserError

from odoo.tests import tagged

from odoo.addons.izone_shipping_workflow.services import bosta_api_client

from .test_return_remediation_013 import TestReturnRemediation013


@tagged("post_install", "-at_install", "bosta_crp_create", "return_remediation_013", "izone_shipping_phase3")
class TestBostaCrpCreate014(TestReturnRemediation013):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        icp = cls.env["ir.config_parameter"].sudo()
        icp.set_param("izone_shipping_workflow.bosta_crp_create_enabled", "True")
        icp.set_param("izone_shipping_workflow.bosta_use_mock_client", "True")

    @classmethod
    def tearDownClass(cls):
        cls.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.bosta_crp_create_enabled", "False"
        )
        bosta_api_client.reset_shared_mock_client()
        super().tearDownClass()

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.bosta_crp_create_enabled", "True"
        )
        bosta_api_client.reset_shared_mock_client()

    def _stamp_bosta_address(self, order):
        partner = order.partner_shipping_id or order.partner_id
        partner.write(
            {
                "street": "12 Bosta Test Street Long Enough",
                "phone": "01012345678",
                "bosta_city": "Cairo",
                "bosta_district_id": "crp-test-district",
            }
        )

    def test_01_crp_create_binds_tracking(self):
        order, product, _sh = self._delivered_order("crp-c1")
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-create-01")
        self.assertTrue(ret.bosta_crp_can_create)
        ret.action_create_bosta_return_pickup()
        ret.invalidate_recordset()
        self.assertTrue(ret.bosta_return_tracking_number)
        self.assertTrue(ret.bosta_return_tracking_number.startswith("MOCK-"))
        self.assertEqual(ret.bosta_crp_api_state, "submitted")
        self.assertEqual(ret.state, "pickup_pending")

    def test_02_duplicate_crp_blocked(self):
        order, product, _sh = self._delivered_order("crp-c2")
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-create-02")
        ret.action_create_bosta_return_pickup()
        tracking = ret.bosta_return_tracking_number
        ret.invalidate_recordset()
        self.assertFalse(ret.bosta_crp_can_create)
        ret.action_create_bosta_return_pickup()
        self.assertEqual(ret.bosta_return_tracking_number, tracking)
        self.assertEqual(
            self.env["izone.bosta.crp.shipment"].search_count([("return_order_id", "=", ret.id)]),
            1,
        )

    def test_03_financial_only_cannot_create(self):
        order, _product, _sh = self._delivered_order("crp-c3")
        payload = {"id": "crp-fin-03", "refund_line_items": [], "note": "goodwill"}
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "crp-fin-03")], limit=1)
        self.assertFalse(ret.physical_return_required)
        with self.assertRaises(UserError):
            ret.action_create_bosta_return_pickup()

    def test_04_multiple_refunds_distinct_provider_refs(self):
        p1 = self._product("CRP multi A")
        p2 = self._product("CRP multi B")
        order = self._deliver([(p1, 1, 100.0), (p2, 1, 50.0)])
        self._stamp_bosta_address(order)
        r1 = self._refund(order, [(p1, 1)], refund_id="crp-m-1")
        r2 = self._refund(order, [(p2, 1)], refund_id="crp-m-2")
        r1.action_create_bosta_return_pickup()
        r2.action_create_bosta_return_pickup()
        self.assertNotEqual(r1.bosta_crp_provider_ref, r2.bosta_crp_provider_ref)
        self.assertNotEqual(r1.bosta_return_tracking_number, r2.bosta_return_tracking_number)

    def test_05_partial_return_items_count(self):
        product = self._product("CRP partial")
        order = self._deliver([(product, 2, 100.0)])
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-part-05")
        from odoo.addons.izone_shipping_workflow.services import bosta_crp_payload

        mapping = self.env["izone.bosta.crp.shipment"].create_for_return(ret)
        specs = bosta_crp_payload.build_return_specs(ret)
        self.assertEqual(specs["packageDetails"]["itemsCount"], 1)
        ret.action_create_bosta_return_pickup()

    def test_06_api_timeout_auto_reconciles_via_search(self):
        order, product, _sh = self._delivered_order("crp-c6")
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-create-06")
        mapping = self.env["izone.bosta.crp.shipment"].create_for_return(ret)
        client = bosta_api_client.shared_mock_client()
        client.drop_response_next = True
        tracking = mapping.action_submit_to_bosta()
        self.assertTrue(tracking)
        mapping.invalidate_recordset()
        self.assertEqual(mapping.api_state, "submitted")
        ret.invalidate_recordset()
        self.assertEqual(ret.bosta_return_tracking_number, tracking)

    def test_06b_operator_retry_from_reconcile_pending(self):
        order, product, _sh = self._delivered_order("crp-c6b")
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-create-06b")
        mapping = self.env["izone.bosta.crp.shipment"].create_for_return(ret)
        ref = mapping.global_reconciliation_ref
        client = bosta_api_client.shared_mock_client()
        client._deliveries_by_reference[ref] = [
            {
                "_id": "mock-retry-1",
                "trackingNumber": "MOCK-RETRY-06B",
                "businessReference": ref,
                "state": {"code": 10, "value": "Pickup requested"},
            }
        ]
        mapping.write({"api_state": "reconcile_pending", "last_error": "timeout after create"})
        ret.action_retry_bosta_crp_pickup()
        mapping.invalidate_recordset()
        ret.invalidate_recordset()
        self.assertEqual(mapping.api_state, "submitted")
        self.assertEqual(ret.bosta_return_tracking_number, "MOCK-RETRY-06B")

    def test_07_create_disabled_blocks_operator(self):
        self.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.bosta_crp_create_enabled", "False"
        )
        order, product, _sh = self._delivered_order("crp-c7")
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-create-07")
        with self.assertRaises(UserError):
            ret.action_create_bosta_return_pickup()
        self.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.bosta_crp_create_enabled", "True"
        )

    def test_08_e2e_create_then_webhook_pickup(self):
        order, product, _sh = self._delivered_order("crp-c8")
        self._stamp_bosta_address(order)
        ret = self._refund(order, [(product, 1)], refund_id="crp-create-08")
        ret.action_create_bosta_return_pickup()
        tracking = ret.bosta_return_tracking_number
        canonical = self._canonical_order_ref(order)
        self.env["izone.return.order"].ingest_bosta_crp(
            {
                "type": {"code": 25, "value": "Customer Return Pickup"},
                "trackingNumber": tracking,
                "businessReference": "izone-eg:%s" % canonical,
                "state": {"code": 23, "value": "Picked up"},
            }
        )
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "picked_up")
        self.assertTrue(ret.picking_ids)