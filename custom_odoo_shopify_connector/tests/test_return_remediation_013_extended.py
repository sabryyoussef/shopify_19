# -*- coding: utf-8 -*-
"""IZONE-RETURN-REMEDIATION-013 extended acceptance (maps to task spec items)."""
from odoo.exceptions import UserError

from odoo.tests import tagged

from .test_return_remediation_013 import TestReturnRemediation013


@tagged("post_install", "-at_install", "return_remediation_013", "izone_shipping_phase2")
class TestReturnRemediation013Extended(TestReturnRemediation013):
    def test_12_shipping_only_no_stock_moves(self):
        order, _product, _sh = self._delivered_order("12")
        self.store.refund_restock_mode = "credit_note_only"
        payload = {
            "id": "rem-013-12",
            "refund_line_items": [],
            "shipping": {"amount": 50.0},
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "rem-013-12")], limit=1)
        self.assertEqual(ret.return_classification, "shipping_only")
        self.assertFalse(ret.physical_return_required)
        self.assertFalse(ret.picking_ids)

    def test_13_multiple_refunds_same_order_distinct_binding(self):
        p1 = self._product("REM 13a")
        p2 = self._product("REM 13b")
        order = self._deliver([(p1, 1, 100.0), (p2, 1, 80.0)])
        r1 = self._refund(order, [(p1, 1)], refund_id="so-multi-1")
        r2 = self._refund(order, [(p2, 1)], refund_id="so-multi-2")
        self.assertNotEqual(r1.id, r2.id)
        a, ra = self.env["izone.return.order"]._resolve_crp_return(False, False, shopify_refund_id="so-multi-1")
        b, rb = self.env["izone.return.order"]._resolve_crp_return(False, False, shopify_refund_id="so-multi-2")
        self.assertEqual(a, r1)
        self.assertEqual(b, r2)
        self.assertFalse(ra)
        self.assertFalse(rb)

    def test_14_over_return_quantity_blocked(self):
        product = self._product("REM 14")
        order = self._deliver([(product, 1, 100.0)])
        self._refund(order, [(product, 1)], refund_id="or-1")
        with self.assertRaises(UserError):
            self._refund(order, [(product, 1)], refund_id="or-2")

    def test_15_unmapped_refund_is_exception(self):
        order, product, _sh = self._delivered_order("15")
        payload = {
            "id": "rem-15-bad",
            "refund_line_items": [
                {
                    "line_item_id": "999999999",
                    "quantity": 1,
                    "subtotal": 100.0,
                    "restock_type": "no_restock",
                }
            ],
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "rem-15-bad")], limit=1)
        self.assertEqual(ret.state, "exception")

    def test_16_financial_close_without_stock(self):
        order, _product, _sh = self._delivered_order("16")
        payload = {"id": "rem-16-fin", "refund_line_items": [], "note": "goodwill"}
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "rem-16-fin")], limit=1)
        self.assertFalse(ret.physical_return_required)
        ret.action_complete_financial_refund()
        self.assertEqual(ret.state, "completed")
        self.assertFalse(ret.picking_ids)

    def test_17_missing_webhook_secret_rejects(self):
        Return = self.env["izone.return.order"]
        self.env["ir.config_parameter"].sudo().set_param("bosta.return_webhook_secret", "")
        ok, _event, err = Return.accept_bosta_return_webhook(
            {
                "type": {"code": 25},
                "trackingNumber": "SEC-MISS",
                "businessReference": "#REM-17#",
                "state": {"code": 23},
            },
            "anything",
        )
        self.assertFalse(ok)
        self.assertEqual(err, "unauthorized")

    def test_18_valid_webhook_secret_accepts(self):
        Return = self.env["izone.return.order"]
        order, product, _sh = self._delivered_order("18")
        ret = self._refund(order, [(product, 1)], refund_id="rem-18")
        self.env["ir.config_parameter"].sudo().set_param("bosta.return_webhook_secret", "test-secret-18")
        canonical = self._canonical_order_ref(order)
        ok, event, err = Return.accept_bosta_return_webhook(
            {
                "type": {"code": 25, "value": "Customer Return Pickup"},
                "trackingNumber": "CRP-18-OK",
                "businessReference": "izone-eg:%s" % canonical,
                "state": {"code": 23, "value": "Picked up"},
            },
            "test-secret-18",
        )
        self.assertTrue(ok)
        self.assertFalse(err)
        self.assertTrue(event)
        ret.invalidate_recordset()
        self.assertEqual(ret.bosta_return_tracking_number, "CRP-18-OK")

    def test_19_out_of_order_transit_before_pickup_still_progresses(self):
        order, product, _sh = self._delivered_order("19")
        ret = self._refund(order, [(product, 1)], refund_id="rem-19")
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_in_transit", "rem19-transit-first")
        Return.apply_return_event(ret, "return_pickup", "rem19-pickup-second")
        ret.invalidate_recordset()
        self.assertIn(ret.state, ("picked_up", "return_in_transit", "partially_received"))

    def test_20_cron_enabled_writes_sync_log(self):
        icp = self.env["ir.config_parameter"].sudo()
        icp.set_param("izone_shipping_workflow.return_bosta_sync_enabled", "True")
        order, product, _sh = self._delivered_order("20")
        self._refund(order, [(product, 1)], refund_id="rem-20")
        self.env["izone.return.order"].cron_sync_pending_returns()
        logs = self.env["izone.return.sync.log"].search([])
        self.assertTrue(logs)
        self.assertGreaterEqual(logs[0].records_processed, 0)
        icp.set_param("izone_shipping_workflow.return_bosta_sync_enabled", "False")

    def test_21_monitoring_counts_shape(self):
        order, product, _sh = self._delivered_order("21")
        self._refund(order, [(product, 1)], refund_id="rem-21")
        counts = self.env["izone.return.order"].return_monitoring_counts()
        self.assertIn("total", counts)
        self.assertIn("by_state", counts)
        self.assertIn("missing_tracking", counts)
        self.assertGreaterEqual(counts["total"], 1)

    def test_22_return_cancellation(self):
        order, product, _sh = self._delivered_order("22")
        ret = self._refund(order, [(product, 1)], refund_id="rem-22")
        ret.action_cancel()
        self.assertEqual(ret.state, "cancelled")

    def test_23_existing_credit_note_linked_to_return(self):
        order, product, _sh = self._delivered_order("23")
        ret = self._refund(order, [(product, 1)], refund_id="rem-23")
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "rem23-p")
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "rem23-r", {ret.line_ids.id: 1}
        )
        ret.invalidate_recordset()
        self.assertTrue(ret.credit_note_ids or ret.credit_note_id)

    def test_24_duplicate_receipt_event_no_double_stock(self):
        order, product, _sh = self._delivered_order("24")
        ret = self._refund(order, [(product, 1)], refund_id="rem-24")
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "rem24-p")
        stock_loc = self.stock_location
        before = self._qty(product, stock_loc)
        Return.apply_return_event(ret, "return_received", "rem24-r1", {ret.line_ids.id: 1})
        mid = self._qty(product, stock_loc)
        Return.apply_return_event(ret, "return_received", "rem24-r1", {ret.line_ids.id: 1})
        after = self._qty(product, stock_loc)
        self.assertEqual(mid - before, 1.0)
        self.assertEqual(after, mid)

    def test_25_carrier_delivered_does_not_validate_stock_alone(self):
        order, product, shipment = self._delivered_order("25")
        ret = self._refund(order, [(product, 1)], refund_id="rem-25")
        stock_before = self._qty(product, self.stock_location)
        payload = {
            "type": {"code": 25},
            "trackingNumber": "CRP-25-ARR",
            "businessReference": "izone-eg:%s" % self._canonical_order_ref(order),
            "state": {"code": 45, "value": "Returned to business"},
            "timeline": {"value": "arrived_business"},
        }
        self.env["izone.return.order"].ingest_bosta_crp(payload)
        ret.invalidate_recordset()
        shipment.invalidate_recordset()
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(self._qty(product, self.stock_location), stock_before)
        self.assertFalse(ret.picking_ids.filtered(lambda p: p.state == "done"))

    def test_26_recovery_dry_run_idempotent(self):
        order, product, _sh = self._delivered_order("26")
        self._refund(order, [(product, 1)], refund_id="rem-26")
        from odoo.addons.custom_odoo_shopify_connector.scripts.izone_post_delivery_return_recovery import run

        a = run(self.env, dry_run=True, sale_order_name=order.name)
        b = run(self.env, dry_run=True, sale_order_name=order.name)
        self.assertEqual(a["totals"], b["totals"])
        self.assertEqual(len(a["rows"]), len(b["rows"]))

    def test_27_sla_breached_flag_for_old_requested(self):
        order, product, _sh = self._delivered_order("27")
        ret = self._refund(order, [(product, 1)], refund_id="rem-27")
        ret.write({"requested_at": "2025-01-01 08:00:00"})
        ret.invalidate_recordset()
        self.assertTrue(ret.sla_breached)

    def test_28_crp_transit_event_updates_state(self):
        order, product, _sh = self._delivered_order("28")
        ret = self._refund(order, [(product, 1)], refund_id="rem-28")
        canonical = self._canonical_order_ref(order)
        self.env["izone.return.order"].ingest_bosta_crp(
            {
                "type": {"code": 25},
                "trackingNumber": "CRP-28-T",
                "businessReference": "izone-eg:%s" % canonical,
                "state": {"code": 23, "value": "Picked up"},
            }
        )
        self.env["izone.return.order"].ingest_bosta_crp(
            {
                "type": {"code": 25},
                "trackingNumber": "CRP-28-T",
                "businessReference": "izone-eg:%s" % canonical,
                "state": {"code": 30, "value": "In transit"},
            }
        )
        ret.invalidate_recordset()
        self.assertIn(ret.state, ("picked_up", "return_in_transit"))

    def test_29_business_reference_stored_on_create(self):
        order, product, _sh = self._delivered_order("29")
        ret = self._refund(order, [(product, 1)], refund_id="rem-29")
        self.assertTrue(ret.business_reference)
        self.assertEqual(ret.business_reference[0], "#")
        self.assertEqual(ret.business_reference[-1], "#")

    def test_30_duplicate_financial_close_is_idempotent(self):
        order, _product, _sh = self._delivered_order("30")
        payload = {"id": "rem-30", "refund_line_items": [], "note": "discount refund"}
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "rem-30")], limit=1)
        ret.action_complete_financial_refund()
        self.assertEqual(ret.state, "completed")
        credits_count = self.env["account.move"].search_count([("izone_return_order_id", "=", ret.id)])
        ret.action_complete_financial_refund()
        self.assertEqual(
            self.env["account.move"].search_count([("izone_return_order_id", "=", ret.id)]),
            credits_count,
        )