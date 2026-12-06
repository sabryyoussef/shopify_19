# -*- coding: utf-8 -*-
"""Bosta Customer Return Pickup on the post-delivery return workflow."""
from odoo.exceptions import ValidationError
from odoo.tests import tagged

from odoo.addons.custom_odoo_shopify_connector.controllers.bosta_return_webhook import (
    BostaReturnWebhookController,
)

from .test_post_delivery_phase2 import TestPostDeliveryPhase2


@tagged("post_install", "-at_install", "izone_shipping_phase3")
class TestBostaCrpPhase3(TestPostDeliveryPhase2):
    def _stamp(self, order):
        """Use the live Shopify shape ``#order#`` so the normalizer can read it."""
        canonical = "#PH3-%s#" % order.shopify_order_id
        if order.origin != canonical:
            order.origin = canonical
        return canonical

    def _canonical(self, order):
        return self.env["izone.return.order"].normalize_business_reference(order.origin)

    def _payload(self, order, state, tracking, type_code=25, type_label="Customer Return Pickup", webhook=False, timeline="", state_value="", reference=None, timestamp="2026-09-30 12:00:00"):
        self._stamp(order)
        canonical = self._canonical(order)
        if reference is None:
            reference = "izone-eg:%s" % canonical
        if webhook:
            type_field = "CUSTOMER_RETURN_PICKUP"
        else:
            type_field = {"code": type_code, "value": type_label}
        return {
            "trackingNumber": tracking,
            "type": type_field,
            "state": {"code": state, "value": state_value},
            "businessReference": reference,
            "timeline": {"value": timeline} if timeline else "",
            "time": timestamp,
            "maskedState": "DO_NOT_USE",
        }

    def _ingest(self, order, state, tracking, **kwargs):
        return self.env["izone.return.order"].ingest_bosta_crp(
            self._payload(order, state, tracking, **kwargs)
        )

    def _ready_return(self, qty=1, price=100.0):
        product = self._product("PH3 %s" % self._next())
        order = self._deliver([(product, qty, price)])
        self._stamp(order)
        ret = self._refund(order, [(product, qty)])
        return product, order, ret

    def test_01_crp_type_25_is_return(self):
        Return = self.env["izone.return.order"]
        self.assertTrue(
            Return._payload_is_customer_return_pickup(
                {"type": {"code": 25, "value": "Customer Return Pickup"}, "maskedState": "Delivered"}
            )
        )
        self.assertFalse(
            Return._payload_is_customer_return_pickup(
                {"type": {"code": 10, "value": "Send"}, "state": {"code": 23, "value": "picked_up"}}
            )
        )
        self.assertFalse(
            Return._payload_is_customer_return_pickup(
                {"state": {"code": 41, "value": "picked_up"}, "maskedState": "Returned to business"}
            )
        )
        _product, order, ret = self._ready_return()
        event = self._ingest(
            order,
            10,
            "PH3-TYPE-25",
            state_value="ready_for_pickup",
            timeline="ready_for_pickup",
        )
        self.assertEqual(event.bosta_type_code, 25)
        self.assertEqual(event.bosta_type, "Customer Return Pickup")
        self.assertEqual(event.bosta_state_code, 10)
        self.assertEqual(event.tracking_number, "PH3-TYPE-25")
        self.assertEqual(event.business_reference, self._canonical(order))
        self.assertTrue(event.event_timestamp)
        self.assertTrue(event.payload_hash)
        self.assertNotIn("maskedState", event.bosta_state_value or "")
        self.assertEqual(event.return_order_id, ret)
        self.assertTrue(event.event_key)

    def test_02_send_type_10_same_state_stays_outbound(self):
        product, order, ret = self._ready_return()
        customer = self._qty(product, self.customer_location)
        payload = self._payload(
            order,
            23,
            "PH3-SEND-23",
            type_code=10,
            type_label="Send",
            state_value="picked_up",
        )
        self.assertFalse(self.env["izone.carrier.adapter"].ingest_bosta_event(payload))
        event = self.env["izone.return.order"].ingest_bosta_crp(payload)
        self.assertFalse(event)
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertFalse(
            self.env["izone.return.event"].search([("tracking_number", "=", "PH3-SEND-23")])
        )

    def test_03_webhook_customer_return_pickup_type(self):
        routing = BostaReturnWebhookController.bosta_customer_return.original_routing
        self.assertIn("/bosta/webhook/customer_return", routing["routes"])
        _product, order, ret = self._ready_return()
        event = self._ingest(order, 10, "PH3-WEBHOOK-10", webhook=True, state_value="ready_for_pickup")
        self.assertTrue(event)
        self.assertEqual(event.bosta_type, "CUSTOMER_RETURN_PICKUP")
        self.assertEqual(ret.state, "pickup_pending")
        self.assertTrue(
            self.env["izone.carrier.adapter"].ingest_bosta_event(
                self._payload(order, 22, "PH3-WEBHOOK-10", webhook=True)
            )
        )

    def test_04_state_10_and_22_are_pickup_pending_without_stock(self):
        product, order, ret = self._ready_return()
        customer = self._qty(product, self.customer_location)
        wh = self._qty(product, self.stock_location)
        self._ingest(order, 10, "PH3-ST-10", state_value="ready_for_pickup")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "pickup_pending")
        self.assertEqual(ret.carrier_return_state, "pending")
        self.assertFalse(ret.picking_ids)
        self._ingest(order, 22, "PH3-ST-10", state_value="picking_up")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "pickup_pending")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertEqual(self._qty(product, self.stock_location), wh)

    def test_05_state_23_moves_customers_to_return_transit_once(self):
        product, order, ret = self._ready_return()
        customer = self._qty(product, self.customer_location)
        wh = self._qty(product, self.stock_location)
        line = self._line(order, product)
        self.assertEqual(line.qty_delivered, 1)
        event = self._ingest(order, 23, "PH3-ST-23", state_value="picked_up", timeline="picked_up")
        ret.invalidate_recordset()
        transit = self._transit(order)
        self.assertEqual(event.result_message, "picked_up")
        self.assertEqual(ret.state, "picked_up")
        self.assertEqual(ret.carrier_return_state, "picked_up")
        self.assertEqual(ret.line_ids.qty_picked, 1)
        self.assertEqual(ret.line_ids.qty_received, 0)
        self.assertEqual(self._qty(product, self.customer_location), customer - 1)
        self.assertEqual(self._qty(product, transit), 1)
        self.assertEqual(self._qty(product, self.stock_location), wh)
        self.assertEqual(len(ret.picking_ids), 1)
        picking = ret.picking_ids
        self.assertTrue(picking.izone_return_pickup)
        self.assertEqual(picking.location_id, self.customer_location)
        self.assertEqual(picking.location_dest_id, transit)
        self.assertEqual(picking.state, "done")
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 1)
        self.assertTrue(self._shipment(order).customer_delivered)

    def test_06_duplicate_state_23_is_a_noop(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-DUP-23", state_value="picked_up")
        transit = self._qty(product, self._transit(order))
        customer = self._qty(product, self.customer_location)
        again = self._ingest(order, 23, "PH3-DUP-23", timestamp="2026-09-30 13:00:00")
        self.assertEqual(again.state, "duplicate")
        self.assertEqual(len(ret.picking_ids), 1)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertEqual(
            self.env["izone.return.event"].search_count([("event_key", "=", "bosta:crp:PH3-DUP-23:23")]),
            1,
        )

    def test_07_state_30_and_24_are_return_in_transit_without_more_stock(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-ST-30", state_value="picked_up")
        customer = self._qty(product, self.customer_location)
        transit = self._qty(product, self._transit(order))
        wh = self._qty(product, self.stock_location)
        self._ingest(order, 30, "PH3-ST-30", state_value="in_transit")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "return_in_transit")
        self.assertEqual(ret.carrier_return_state, "in_transit")
        self.assertEqual(len(ret.picking_ids), 1)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertEqual(self._qty(product, self.stock_location), wh)

        product_24, order_24, ret_24 = self._ready_return()
        self._ingest(order_24, 23, "PH3-ST-24", state_value="picked_up")
        self._ingest(order_24, 24, "PH3-ST-24", state_value="received_at_warehouse")
        ret_24.invalidate_recordset()
        self.assertEqual(ret_24.state, "return_in_transit")
        self.assertEqual(ret_24.carrier_return_state, "in_transit")
        self.assertEqual(len(ret_24.picking_ids), 1)

    def test_08_state_41_crp_is_out_for_return(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-ST-41", state_value="picked_up")
        self._ingest(order, 30, "PH3-ST-41", state_value="in_transit")
        customer = self._qty(product, self.customer_location)
        transit = self._qty(product, self._transit(order))
        wh = self._qty(product, self.stock_location)
        self._ingest(order, 41, "PH3-ST-41", state_value="out_for_return", timeline="out_for_return")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "return_in_transit")
        self.assertEqual(ret.carrier_return_state, "out_for_return")
        self.assertEqual(ret.bosta_timeline_value, "out_for_return")
        self.assertEqual(len(ret.picking_ids), 1)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertEqual(self._qty(product, self.stock_location), wh)
        self.assertTrue(self._shipment(order).customer_delivered)
        self.assertNotEqual(self._shipment(order).lifecycle_state, "returned_to_stock")

    def test_09_state_41_send_does_not_modify_return(self):
        product, order, ret = self._ready_return()
        shipment = self._shipment(order)
        customer = self._qty(product, self.customer_location)
        payload = self._payload(
            order,
            41,
            "PH3-SEND-41",
            type_code=10,
            type_label="Send",
            state_value="out_for_delivery",
            timeline="out_for_delivery",
        )
        payload["maskedState"] = "Delivered"
        self.assertFalse(self.env["izone.return.order"].ingest_bosta_crp(payload))
        ret.invalidate_recordset()
        shipment.invalidate_recordset()
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.carrier_return_state)
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")

    def test_10_state_46_marks_carrier_arrived(self):
        _product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-ST-46", state_value="picked_up")
        self._ingest(order, 46, "PH3-ST-46", state_value="Returned to business")
        ret.invalidate_recordset()
        self.assertEqual(ret.carrier_return_state, "arrived_business")
        self.assertTrue(ret.warehouse_receipt_pending)
        self.assertEqual(ret.state, "return_in_transit")
        self.assertNotIn(ret.state, ("warehouse_received", "completed"))
        self.assertFalse(self._credits(order))

    def test_11_state_46_does_not_invent_received_quantities(self):
        product, order, ret = self._ready_return(qty=2)
        self._ingest(order, 23, "PH3-ST-46B", state_value="picked_up")
        wh = self._qty(product, self.stock_location)
        transit = self._qty(product, self._transit(order))
        self._ingest(order, 46, "PH3-ST-46B", state_value="Returned to business")
        ret.invalidate_recordset()
        self.assertEqual(ret.line_ids.qty_picked, 2)
        self.assertEqual(ret.line_ids.qty_received, 0)
        self.assertEqual(self._qty(product, self.stock_location), wh)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertFalse(ret.picking_ids.filtered("izone_return_receipt"))

    def test_12_warehouse_confirmation_moves_transit_to_stock(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-RECV", state_value="picked_up")
        self._ingest(order, 46, "PH3-RECV", state_value="Returned to business")
        wh = self._qty(product, self.stock_location)
        transit = self._transit(order)
        self.assertEqual(self._qty(product, transit), 1)
        ret.action_confirm_receipt({ret.line_ids.id: 1})
        ret.invalidate_recordset()
        self._line(order, product).invalidate_recordset()
        self.assertEqual(ret.line_ids.qty_received, 1)
        self.assertEqual(self._qty(product, transit), 0)
        self.assertEqual(self._qty(product, self.stock_location), wh + 1)
        receipt = ret.picking_ids.filtered("izone_return_receipt")
        self.assertEqual(receipt.state, "done")
        self.assertEqual(receipt.location_id, transit)
        self.assertEqual(receipt.location_dest_id, order.warehouse_id.lot_stock_id)
        self.assertEqual(ret.line_ids.qty_credited, 1)
        self.assertEqual(self._credits(order).amount_total, 100.0)
        self.assertEqual(ret.state, "completed")
        self.assertFalse(ret.warehouse_receipt_pending)
        self.assertEqual(self._line(order, product).qty_delivered, 0)

    def test_13_short_receipt_stays_partially_received(self):
        product, order, ret = self._ready_return(qty=2)
        self._ingest(order, 23, "PH3-SHORT", state_value="picked_up")
        self._ingest(order, 46, "PH3-SHORT", state_value="Returned to business")
        wh = self._qty(product, self.stock_location)
        ret.action_confirm_receipt({ret.line_ids.id: 1})
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "partially_received")
        self.assertEqual(ret.line_ids.qty_picked, 2)
        self.assertEqual(ret.line_ids.qty_received, 1)
        self.assertEqual(ret.line_ids.qty_credited, 1)
        self.assertEqual(self._qty(product, self._transit(order)), 1)
        self.assertEqual(self._qty(product, self.stock_location), wh + 1)
        self.assertEqual(self._credits(order).amount_total, 100.0)
        self.assertTrue(ret.warehouse_receipt_pending)
        self.assertEqual(ret.carrier_return_state, "arrived_business")

    def test_14_state_47_is_exception(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-EX-47", state_value="picked_up")
        transit = self._qty(product, self._transit(order))
        self._ingest(order, 47, "PH3-EX-47", state_value="exception")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "exception")
        self.assertEqual(ret.carrier_return_state, "exception")
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertFalse(ret.picking_ids.filtered("izone_return_receipt"))
        self.assertFalse(self._credits(order))

    def test_15_state_49_before_pickup_cancels(self):
        product, order, ret = self._ready_return()
        customer = self._qty(product, self.customer_location)
        self._ingest(order, 10, "PH3-CAN-49", state_value="ready_for_pickup")
        self._ingest(order, 49, "PH3-CAN-49", state_value="cancelled")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "cancelled")
        self.assertEqual(ret.carrier_return_state, "cancelled")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertFalse(self._credits(order))

    def test_16_state_49_after_pickup_does_not_cancel_stock(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-CAN-AFTER", state_value="picked_up")
        customer = self._qty(product, self.customer_location)
        transit = self._qty(product, self._transit(order))
        wh = self._qty(product, self.stock_location)
        self._ingest(order, 49, "PH3-CAN-AFTER", state_value="cancelled")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "exception")
        self.assertNotEqual(ret.state, "cancelled")
        self.assertEqual(ret.carrier_return_state, "exception")
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertEqual(self._qty(product, self.stock_location), wh)
        self.assertEqual(len(ret.picking_ids.filtered(lambda picking: picking.state == "done")), 1)
        self.assertFalse(self._credits(order))

    def test_17_business_reference_normalization(self):
        Return = self.env["izone.return.order"]
        self.assertEqual(Return.normalize_business_reference("#23220#"), "#23220#")
        self.assertEqual(Return.normalize_business_reference("izone-eg:#23220#"), "#23220#")
        self.assertEqual(
            Return.normalize_business_reference("#23220#"),
            Return.normalize_business_reference("izone-eg:#23220#"),
        )
        self.assertFalse(Return.normalize_business_reference("#23220# #99999#"))
        self.assertFalse(Return.normalize_business_reference("23220"))
        product, order, ret = self._ready_return()
        canonical = self._canonical(order)
        event = self._ingest(order, 10, "PH3-REF", reference="izone-eg:%s" % canonical)
        self.assertEqual(event.business_reference, canonical)
        self.assertEqual(ret.business_reference, canonical)
        self.assertNotEqual(ret.business_reference, "izone-eg:%s" % canonical)

    def test_18_ambiguous_reference_fails_closed(self):
        Return = self.env["izone.return.order"]
        product_a, order_a, ret_a = self._ready_return()
        product_b, order_b, ret_b = self._ready_return()
        order_a.origin = "#PH3-AMBIG-ORDER#"
        order_b.origin = "#PH3-AMBIG-ORDER#"
        customer_a = self._qty(product_a, self.customer_location)
        event = Return.ingest_bosta_crp(
            {
                "trackingNumber": "PH3-AMBIG",
                "type": {"code": 25, "value": "Customer Return Pickup"},
                "state": {"code": 23, "value": "picked_up"},
                "businessReference": "izone-eg:#PH3-AMBIG-ORDER#",
                "time": "2026-09-30 12:00:00",
            }
        )
        self.assertEqual(event.event_type, "crp_unmatched")
        self.assertFalse(event.return_order_id)
        self.assertEqual(ret_a.state, "requested")
        self.assertEqual(ret_b.state, "requested")
        self.assertFalse(ret_a.picking_ids)
        self.assertFalse(ret_b.picking_ids)
        self.assertEqual(self._qty(product_a, self.customer_location), customer_a)

        product = self._product("PH3 Many")
        order = self._deliver([(product, 2, 100.0)])
        self._stamp(order)
        first = self._refund(order, [(product, 1)])
        second = self._refund(order, [(product, 1)])
        customer = self._qty(product, self.customer_location)
        many = self._ingest(order, 23, "PH3-AMBIG-RET", state_value="picked_up")
        self.assertEqual(many.event_type, "crp_unmatched")
        self.assertEqual(first.state, "requested")
        self.assertEqual(second.state, "requested")
        self.assertFalse(first.picking_ids)
        self.assertFalse(second.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)

    def test_19_tracking_number_binds_uniquely(self):
        _product, order, ret = self._ready_return()
        other_product, other_order, other = self._ready_return()
        self._ingest(order, 10, "PH3-BIND-1", state_value="ready_for_pickup")
        ret.invalidate_recordset()
        self.assertEqual(ret.bosta_return_tracking_number, "PH3-BIND-1")
        self._ingest(
            other_order,
            23,
            "PH3-BIND-1",
            state_value="picked_up",
            reference="izone-eg:%s" % self._canonical(other_order),
        )
        ret.invalidate_recordset()
        other.invalidate_recordset()
        conflict = self.env["izone.return.event"].search(
            [
                ("tracking_number", "=", "PH3-BIND-1"),
                ("event_type", "=", "crp_unmatched"),
                ("match_reason", "=", "reference_conflict"),
            ],
            limit=1,
        )
        self.assertTrue(conflict)
        self.assertFalse(conflict.return_order_id)
        self.assertEqual(ret.state, "pickup_pending")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(other.state, "requested")
        self.assertFalse(other.bosta_return_tracking_number)
        self.assertFalse(other.picking_ids)
        with self.assertRaises(ValidationError):
            other.write({"bosta_return_tracking_number": "PH3-BIND-1"})

    def test_20_duplicate_webhook_event_is_idempotent(self):
        product, order, ret = self._ready_return()
        payload = self._payload(order, 23, "PH3-IDEM", webhook=True, state_value="picked_up")
        first = self.env["izone.return.order"].ingest_bosta_crp(payload)
        transit = self._qty(product, self._transit(order))
        second = self.env["izone.return.order"].ingest_bosta_crp(dict(payload))
        self.assertEqual(first.event_key, second.event_key)
        self.assertEqual(second.state, "duplicate")
        self.assertEqual(
            self.env["izone.return.event"].search_count([("event_key", "=", first.event_key)]),
            1,
        )
        self.assertEqual(len(ret.picking_ids), 1)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertFalse(self._credits(order))

    def test_21_outbound_shipment_stays_delivered(self):
        product, order, ret = self._ready_return()
        shipment = self._shipment(order)
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        for state, value, timeline in (
            (23, "picked_up", "picked_up"),
            (30, "in_transit", "in_transit"),
            (41, "out_for_return", "out_for_return"),
            (46, "Returned to business", "returned"),
        ):
            self._ingest(order, state, "PH3-OUT-STAY", state_value=value, timeline=timeline)
        shipment.invalidate_recordset()
        ret.invalidate_recordset()
        line = self._line(order, product)
        line.invalidate_recordset()
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        self.assertFalse(shipment.returned_to_stock)
        self.assertEqual(line.qty_delivered, 1)
        self.assertEqual(ret.carrier_return_state, "arrived_business")
        self.assertEqual(ret.line_ids.qty_received, 0)

    def test_22_outbound_webhook_regression(self):
        product, order, ret = self._ready_return()
        shipment = self._shipment(order)
        invoices = order.invoice_ids.filtered(
            lambda move: move.state == "posted" and move.move_type == "out_invoice"
        )
        self.assertTrue(invoices)
        self.assertTrue(shipment.customer_delivered)
        replay = self.env["posta.cod.event"].ingest_event(
            {
                "event_key": "ph3-outbound-replay-%s" % order.id,
                "shipment_status": "delivered",
                "shopify_order_id": order.shopify_order_id,
                "order_name": order.name,
            }
        )
        self.assertIn(replay.state, ("processed", "skipped", "duplicate"))
        shipment.invalidate_recordset()
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        customer = self._qty(product, self.customer_location)
        ignored = self.env["posta.cod.event"].ingest_event(
            {
                "event_key": "ph3-cod-crp-%s" % order.id,
                "type": "CUSTOMER_RETURN_PICKUP",
                "state": {"code": 23, "value": "picked_up"},
                "trackingNumber": "PH3-COD-ROUTE",
                "businessReference": order.origin,
                "shipment_status": "picked_up",
                "shopify_order_id": order.shopify_order_id,
            }
        )
        ret.invalidate_recordset()
        shipment.invalidate_recordset()
        self.assertEqual(ignored.state, "skipped")
        self.assertIn("COD webhook", ignored.result_message)
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertTrue(shipment.customer_delivered)
        self.assertFalse(shipment.returned_to_stock)

    def test_23_pre_delivery_return_regression(self):
        product = self._product("PH3 Pre")
        order = self._import_lines([(product, 1, 100.0)])
        self._stamp(order)
        self._handover(order)
        self._courier_collect(order, "ph3-courier-pre-%s" % order.id)
        wh_before = self._qty(product, self.stock_location)
        self.env["izone.shipment"].apply_carrier_status(
            order, "returned", carrier="posta", event_key="ph3-pre-%s" % order.id
        )
        shipment = self._shipment(order)
        self.assertTrue(shipment.returned_to_stock)
        self.assertFalse(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "returned_to_stock")
        self.assertFalse(self.env["izone.return.order"].search([("sale_order_id", "=", order.id)]))
        self.assertTrue(shipment.return_picking_ids.filtered(lambda picking: picking.state == "done"))
        self.assertGreaterEqual(self._qty(product, self.stock_location), wh_before)
        crp = self.env["izone.return.order"].ingest_bosta_crp(
            {
                "trackingNumber": "PH3-PRE-CRP",
                "type": {"code": 25, "value": "Customer Return Pickup"},
                "state": {"code": 23, "value": "picked_up"},
                "businessReference": order.origin,
                "time": "2026-09-30 12:00:00",
            }
        )
        self.assertEqual(crp.event_type, "crp_unmatched")
        self.assertFalse(self.env["izone.return.order"].search([("sale_order_id", "=", order.id)]))
        shipment.invalidate_recordset()
        self.assertEqual(shipment.lifecycle_state, "returned_to_stock")
        self.assertFalse(shipment.customer_delivered)

    def test_24_crp_before_refund_is_unmatched_until_reconciled(self):
        product = self._product("PH3 Early")
        order = self._deliver([(product, 1, 100.0)])
        self._stamp(order)
        customer = self._qty(product, self.customer_location)
        wh = self._qty(product, self.stock_location)
        event = self._ingest(order, 23, "PH3-EARLY", state_value="picked_up")
        self.assertEqual(event.event_type, "crp_unmatched")
        self.assertFalse(event.return_order_id)
        self.assertFalse(self.env["izone.return.order"].search([("sale_order_id", "=", order.id)]))
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertEqual(self._qty(product, self.stock_location), wh)
        self.assertFalse(self._credits(order))
        ret = self._refund(order, [(product, 1)])
        ret.invalidate_recordset()
        event.invalidate_recordset()
        self.assertEqual(ret.bosta_return_tracking_number, "PH3-EARLY")
        self.assertEqual(ret.state, "picked_up")
        self.assertEqual(event.return_order_id, ret)
        self.assertEqual(event.event_type, "crp")
        self.assertEqual(self._qty(product, self.customer_location), customer - 1)
        self.assertEqual(self._qty(product, self._transit(order)), 1)
        self.assertEqual(self._qty(product, self.stock_location), wh)
        self.assertFalse(self._credits(order))

    def test_25_state_48_is_exception_without_cancelling_stock(self):
        product, order, ret = self._ready_return()
        self._ingest(order, 23, "PH3-ST-48", state_value="picked_up")
        transit = self._qty(product, self._transit(order))
        self._ingest(order, 48, "PH3-ST-48", state_value="terminated")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "exception")
        self.assertIn("48", ret.exception_reason)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertFalse(self._credits(order))
