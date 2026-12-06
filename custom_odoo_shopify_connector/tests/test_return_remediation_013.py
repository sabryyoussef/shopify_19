# -*- coding: utf-8 -*-
"""IZONE-RETURN-REMEDIATION-013 acceptance tests (TEST only)."""
from odoo.tests import tagged

from .test_post_delivery_phase2 import TestPostDeliveryPhase2


@tagged("post_install", "-at_install", "return_remediation_013", "izone_shipping_phase2")
class TestReturnRemediation013(TestPostDeliveryPhase2):
    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.bosta_crp_create_enabled", "False"
        )

    def _canonical_order_ref(self, order):
        """Bosta canonical token (#order#) from sale order origin/name."""
        Return = self.env["izone.return.order"]
        for candidate in (order.origin, order.name, order.client_order_ref):
            token = Return.normalize_business_reference(candidate)
            if token:
                return token
        base = (order.origin or order.name or "").strip("#")
        return "#%s#" % base if base else False

    def _delivered_order(self, suffix):
        product = self._product("REM %s" % suffix)
        order = self._deliver([(product, 1, 100.0)])
        shipment = self._shipment(order)
        self.assertTrue(shipment.customer_delivered)
        return order, product, shipment

    def test_01_shopify_refund_creates_return_with_guidance(self):
        order, product, _sh = self._delivered_order("01")
        ret = self._refund(order, [(product, 1)], refund_id="rem-013-01")
        self.assertEqual(ret.state, "requested")
        self.assertEqual(ret.return_classification, "physical_product")
        self.assertTrue(ret.physical_return_required)
        self.assertEqual(ret.next_action_code, "confirm_pickup")

    def test_02_goodwill_classification_no_physical(self):
        order, _product, _sh = self._delivered_order("02")
        payload = {"id": "rem-013-02", "refund_line_items": [], "note": "goodwill gesture"}
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "rem-013-02")], limit=1)
        self.assertEqual(ret.return_classification, "goodwill")
        self.assertFalse(ret.physical_return_required)
        self.assertFalse(ret.picking_ids)

    def test_03_full_physical_lifecycle(self):
        order, product, _sh = self._delivered_order("03")
        ret = self._refund(order, [(product, 1)], refund_id="rem-013-03")
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "rem3-pick")
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "rem3-recv", {ret.line_ids.id: 1}
        )
        ret.invalidate_recordset()
        self.assertIn(ret.state, ("warehouse_received", "completed", "partially_received"))

    def test_04_partial_receipt(self):
        product = self._product("REM 04")
        order = self._deliver([(product, 2, 100.0)])
        ret = self._refund(order, [(product, 2)], refund_id="rem-013-04")
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "rem4-pick")
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "rem4-recv", {ret.line_ids.id: 1}
        )
        self.assertEqual(ret.line_ids.qty_received, 1)
        self.assertEqual(ret.state, "partially_received")

    def test_05_multiple_active_returns_ambiguous_crp(self):
        p1 = self._product("REM 05a")
        p2 = self._product("REM 05b")
        order = self._deliver([(p1, 1, 100.0), (p2, 1, 50.0)])
        self._refund(order, [(p1, 1)], refund_id="mr-1")
        self._refund(order, [(p2, 1)], refund_id="mr-2")
        Return = self.env["izone.return.order"]
        canonical = self._canonical_order_ref(order)
        _resolved, reason = Return._resolve_crp_return(False, canonical)
        self.assertEqual(reason, "ambiguous_return")

    def test_06_shopify_refund_id_binding(self):
        order, product, _sh = self._delivered_order("06")
        ret = self._refund(order, [(product, 1)], refund_id="ref-unique-6")
        resolved, reason = self.env["izone.return.order"]._resolve_crp_return(
            "TRACK6", False, shopify_refund_id="ref-unique-6"
        )
        self.assertEqual(resolved, ret)
        self.assertFalse(reason)

    def test_07_crp_duplicate_webhook(self):
        order, product, _sh = self._delivered_order("07")
        ret = self._refund(order, [(product, 1)], refund_id="rem-07")
        payload = {
            "type": {"code": 25, "value": "Customer Return Pickup"},
            "trackingNumber": "CRP7001",
            "businessReference": "izone-eg:%s" % self._canonical_order_ref(order),
            "state": {"code": 23, "value": "Picked up"},
        }
        e1 = self.env["izone.return.order"].ingest_bosta_crp(payload)
        e2 = self.env["izone.return.order"].ingest_bosta_crp(payload)
        self.assertTrue(e1)
        self.assertEqual(e2.state, "duplicate")

    def test_08_webhook_unauthorized(self):
        Return = self.env["izone.return.order"]
        self.env["ir.config_parameter"].sudo().set_param("bosta.return_webhook_secret", "expected")
        ok, event, err = Return.accept_bosta_return_webhook(
            {
                "type": {"code": 25},
                "trackingNumber": "X1",
                "businessReference": "#REM-08#",
                "state": {"code": 23},
            },
            "",
        )
        self.assertFalse(ok)
        self.assertEqual(err, "unauthorized")
        self.assertFalse(event)

    def test_09_cron_disabled_no_log(self):
        self.env["izone.return.order"].cron_sync_pending_returns()
        self.assertFalse(self.env["izone.return.sync.log"].search_count([]))

    def test_10_recovery_dry_run(self):
        order, product, _sh = self._delivered_order("10")
        self._refund(order, [(product, 1)], refund_id="rem-010")
        from odoo.addons.custom_odoo_shopify_connector.scripts.izone_post_delivery_return_recovery import run

        out = run(self.env, dry_run=True, sale_order_name=order.name)
        self.assertTrue(out["dry_run"])
        self.assertTrue(out["rows"])

    def test_11_ret_00135_pattern(self):
        """RET/00135 / order 25975# scenario — unique refund id (TEST DB may seed 988656369860-LIKE)."""
        order, product, shipment = self._delivered_order("25975-LIKE")
        ret = self._refund(order, [(product, 1)], refund_id="rem-013-11-ret-00135")
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(ret.next_action_code, "confirm_pickup")