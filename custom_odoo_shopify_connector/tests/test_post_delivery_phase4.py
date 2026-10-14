# -*- coding: utf-8 -*-
"""Damaged return disposition, fail-closed CRP webhook, and tighter CRP matching."""
from odoo.exceptions import UserError

from odoo.tests import tagged

from .test_bosta_crp_phase3 import TestBostaCrpPhase3

_WEBHOOK_FIXTURE = "phase4-webhook-fixture"


@tagged("post_install", "-at_install", "izone_shipping_phase4")
class TestPostDeliveryPhase4(TestBostaCrpPhase3):
    def _picked(self, qty=3, price=100.0):
        product, order, ret = self._ready_return(qty=qty, price=price)
        ret.action_confirm_pickup()
        ret.invalidate_recordset()
        return product, order, ret

    def _damaged_location(self, order):
        return self.env["izone.return.order"]._return_damaged_location(order.warehouse_id)

    def _stock_tree_qty(self, product, warehouse):
        quants = self.env["stock.quant"].search(
            [
                ("product_id", "=", product.id),
                ("location_id", "child_of", warehouse.lot_stock_id.id),
            ]
        )
        return sum(quants.mapped("quantity"))

    def _product_credit_qty(self, order, product):
        credits = self._credits(order)
        lines = credits.invoice_line_ids.filtered(lambda line: line.product_id == product)
        return sum(lines.mapped("quantity"))

    def test_01_good_only_receipt_enters_stock(self):
        product, order, ret = self._picked()
        warehouse = order.warehouse_id
        stock_before = self._stock_tree_qty(product, warehouse)
        damaged = self._damaged_location(order)
        damaged_before = self._qty(product, damaged)
        transit_before = self._qty(product, self._transit(order))
        line = ret.line_ids
        ret.action_confirm_receipt({line.id: {"good": 3, "damaged": 0}})
        line.invalidate_recordset()
        self.assertEqual(line.qty_received_good, 3)
        self.assertEqual(line.qty_received_damaged, 0)
        self.assertEqual(line.qty_received, 3)
        self.assertEqual(self._stock_tree_qty(product, warehouse), stock_before + 3)
        self.assertEqual(self._qty(product, damaged), damaged_before)
        self.assertEqual(self._qty(product, self._transit(order)), transit_before - 3)
        self.assertEqual(self._product_credit_qty(order, product), 3)
        self.assertEqual(ret.state, "completed")

    def test_02_damaged_only_receipt_stays_outside_stock(self):
        product, order, ret = self._picked()
        warehouse = order.warehouse_id
        stock_before = self._stock_tree_qty(product, warehouse)
        damaged = self._damaged_location(order)
        self.assertEqual(damaged.location_id.name, "%s/Returns" % warehouse.view_location_id.name)
        self.assertEqual(damaged.location_id.usage, "view")
        self.assertEqual(damaged.location_id.location_id, warehouse.view_location_id)
        self.assertEqual(
            damaged.complete_name,
            "%s/Returns/Damaged" % warehouse.view_location_id.name,
        )
        self.assertFalse((damaged.parent_path or "").startswith(warehouse.lot_stock_id.parent_path or "x"))
        self.assertNotIn("Inv Loss", damaged.complete_name)
        self.assertNotIn("Quality Control", damaged.complete_name)
        damaged_before = self._qty(product, damaged)
        transit_before = self._qty(product, self._transit(order))
        line = ret.line_ids
        ret.action_confirm_receipt(damaged_quantities={line.id: 3})
        line.invalidate_recordset()
        self.assertEqual(line.qty_received_good, 0)
        self.assertEqual(line.qty_received_damaged, 3)
        self.assertEqual(line.qty_received, 3)
        self.assertEqual(self._stock_tree_qty(product, warehouse), stock_before)
        self.assertEqual(self._qty(product, damaged), damaged_before + 3)
        self.assertEqual(self._qty(product, self._transit(order)), transit_before - 3)
        self.assertTrue(ret.picking_ids.move_ids.filtered("izone_return_damaged"))
        self.assertEqual(self._product_credit_qty(order, product), 3)
        self.assertEqual(self._credits(order).amount_total, 300.0)

    def test_03_mixed_receipt_splits_stock_and_damaged(self):
        product, order, ret = self._picked()
        warehouse = order.warehouse_id
        stock_before = self._stock_tree_qty(product, warehouse)
        exact_before = self._qty(product, warehouse.lot_stock_id)
        damaged = self._damaged_location(order)
        transit_before = self._qty(product, self._transit(order))
        line = ret.line_ids
        ret.action_confirm_receipt({line.id: {"good": 2, "damaged": 1}})
        line.invalidate_recordset()
        self.assertEqual(line.qty_received_good, 2)
        self.assertEqual(line.qty_received_damaged, 1)
        self.assertEqual(line.qty_received, 3)
        self.assertEqual(self._stock_tree_qty(product, warehouse), stock_before + 2)
        self.assertEqual(self._qty(product, warehouse.lot_stock_id), exact_before + 2)
        self.assertEqual(self._qty(product, damaged), 1)
        self.assertEqual(self._qty(product, self._transit(order)), transit_before - 3)
        self.assertEqual(self._product_credit_qty(order, product), 3)
        self.assertEqual(self._credits(order).amount_total, 300.0)
        self.assertEqual(self._shipment(order).lifecycle_state, "delivered_to_customer")
        good_moves = ret.picking_ids.move_ids.filtered(
            lambda move: move.state == "done" and move.izone_post_delivery_receipt and not move.izone_return_damaged
        )
        damaged_moves = ret.picking_ids.move_ids.filtered(
            lambda move: move.state == "done" and move.izone_return_damaged
        )
        self.assertEqual(sum(good_moves.mapped("quantity")), 2)
        self.assertEqual(good_moves.location_dest_id, warehouse.lot_stock_id)
        self.assertEqual(sum(damaged_moves.mapped("quantity")), 1)
        self.assertEqual(damaged_moves.location_dest_id, damaged)

    def test_04_short_damaged_receipt_leaves_transit(self):
        product, order, ret = self._picked()
        damaged = self._damaged_location(order)
        line = ret.line_ids
        ret.action_confirm_receipt({line.id: {"good": 0, "damaged": 1}})
        line.invalidate_recordset()
        ret.invalidate_recordset()
        self.assertEqual(line.qty_received_good, 0)
        self.assertEqual(line.qty_received_damaged, 1)
        self.assertEqual(line.qty_received, 1)
        self.assertEqual(self._qty(product, damaged), 1)
        self.assertEqual(self._qty(product, self._transit(order)), 2)
        self.assertEqual(self._product_credit_qty(order, product), 1)
        self.assertEqual(self._credits(order).amount_total, 100.0)
        self.assertEqual(ret.state, "partially_received")

    def test_05_good_plus_damaged_cannot_exceed_picked(self):
        _product, _order, ret = self._picked()
        line = ret.line_ids
        with self.assertRaises(UserError):
            ret.action_confirm_receipt({line.id: {"good": 2, "damaged": 2}})
        line.invalidate_recordset()
        self.assertEqual(line.qty_received, 0)
        self.assertFalse(ret.picking_ids.filtered("izone_return_receipt"))

    def test_06_duplicate_receipt_is_idempotent(self):
        product, order, ret = self._picked()
        warehouse = order.warehouse_id
        damaged = self._damaged_location(order)
        line = ret.line_ids
        ret.action_confirm_receipt({line.id: {"good": 2, "damaged": 1}})
        stock = self._stock_tree_qty(product, warehouse)
        damaged_qty = self._qty(product, damaged)
        transit = self._qty(product, self._transit(order))
        pickings = len(ret.picking_ids)
        credits = len(self._credits(order))
        ret.action_confirm_receipt({line.id: {"good": 2, "damaged": 1}})
        self.assertEqual(len(ret.picking_ids), pickings)
        self.assertEqual(self._stock_tree_qty(product, warehouse), stock)
        self.assertEqual(self._qty(product, damaged), damaged_qty)
        self.assertEqual(self._qty(product, self._transit(order)), transit)
        self.assertEqual(len(self._credits(order)), credits)
        self.assertEqual(self._product_credit_qty(order, product), 3)

    def test_07_state_46_does_not_receive_stock(self):
        product, order, ret = self._ready_return(qty=1)
        warehouse = order.warehouse_id
        stock_before = self._stock_tree_qty(product, warehouse)
        customer = self._qty(product, self.customer_location)
        for state, value in ((23, "picked_up"), (30, "in_transit"), (41, "out_for_return"), (46, "Returned to business")):
            self._ingest(order, state, "PH4-STATE46", state_value=value)
        ret.invalidate_recordset()
        line = ret.line_ids
        line.invalidate_recordset()
        self.assertEqual(ret.carrier_return_state, "arrived_business")
        self.assertTrue(ret.warehouse_receipt_pending)
        self.assertEqual(line.qty_received, 0)
        self.assertEqual(line.qty_received_good, 0)
        self.assertEqual(line.qty_received_damaged, 0)
        self.assertEqual(self._stock_tree_qty(product, warehouse), stock_before)
        self.assertEqual(self._qty(product, self._transit(order)), 1)
        self.assertEqual(self._qty(product, self.customer_location), customer - 1)
        self.assertFalse(self._credits(order))
        self.assertEqual(self._shipment(order).lifecycle_state, "delivered_to_customer")

    def test_08_webhook_secret_fails_closed(self):
        Return = self.env["izone.return.order"]
        payload = {
            "trackingNumber": "PH4-AUTH",
            "type": {"code": 25, "value": "Customer Return Pickup"},
            "state": {"code": 10, "value": "ready_for_pickup"},
            "businessReference": "#PH4-NO-ORDER#",
            "secret": _WEBHOOK_FIXTURE,
            "time": "2026-09-30 12:00:00",
        }
        Event = self.env["izone.return.event"]
        param = self.env["ir.config_parameter"].sudo()
        param.set_param("bosta.return_webhook_secret", "")
        before = Event.search_count([])
        accepted, _event, error = Return.accept_bosta_return_webhook(payload, _WEBHOOK_FIXTURE)
        self.assertFalse(accepted)
        self.assertEqual(error, "unauthorized")
        self.assertEqual(Event.search_count([]), before)

        param.set_param("bosta.return_webhook_secret", _WEBHOOK_FIXTURE)
        accepted, _event, error = Return.accept_bosta_return_webhook(payload, "")
        self.assertFalse(accepted)
        self.assertEqual(error, "unauthorized")
        accepted, _event, error = Return.accept_bosta_return_webhook(payload, "wrong-secret")
        self.assertFalse(accepted)
        self.assertEqual(error, "unauthorized")
        self.assertEqual(Event.search_count([]), before)

        accepted, event, error = Return.accept_bosta_return_webhook(payload, _WEBHOOK_FIXTURE)
        self.assertTrue(accepted)
        self.assertFalse(error)
        self.assertEqual(event.event_type, "crp_unmatched")
        self.assertEqual(Event.search_count([]), before + 1)
        self.assertNotIn(_WEBHOOK_FIXTURE, event.payload or "")

    def test_09_tracking_reference_disagreement_stays_unmatched(self):
        product, order, ret = self._ready_return()
        _other_product, other_order, other = self._ready_return()
        self._ingest(order, 10, "PH4-CONFLICT", state_value="ready_for_pickup")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "pickup_pending")
        stock = self._stock_tree_qty(product, order.warehouse_id)
        customer = self._qty(product, self.customer_location)
        event = self._ingest(
            other_order,
            23,
            "PH4-CONFLICT",
            state_value="picked_up",
            reference="izone-eg:%s" % self._canonical(other_order),
        )
        ret.invalidate_recordset()
        other.invalidate_recordset()
        self.assertEqual(event.event_type, "crp_unmatched")
        self.assertEqual(event.match_reason, "reference_conflict")
        self.assertFalse(event.return_order_id)
        self.assertEqual(ret.state, "pickup_pending")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(other.state, "requested")
        self.assertFalse(other.bosta_return_tracking_number)
        self.assertEqual(self._stock_tree_qty(product, order.warehouse_id), stock)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        self.assertTrue(event.tracking_number)
        self.assertTrue(event.raw_business_reference)
        self.assertTrue(event.business_reference)
        self.assertTrue(event.result_message)

    def test_10_multiple_returns_and_late_survivor_stay_unmatched(self):
        product = self._product("PH4 Many")
        order = self._deliver([(product, 2, 100.0)])
        self._stamp(order)
        first = self._refund(order, [(product, 1)])
        second = self._refund(order, [(product, 1)])
        customer = self._qty(product, self.customer_location)
        many = self._ingest(order, 23, "PH4-AMBIG", state_value="picked_up")
        self.assertEqual(many.event_type, "crp_unmatched")
        self.assertEqual(many.match_reason, "ambiguous_history")
        self.assertEqual(first.state, "requested")
        self.assertEqual(second.state, "requested")
        self.assertFalse(first.picking_ids)
        self.assertFalse(second.picking_ids)

        second.action_cancel()
        self.assertEqual(second.state, "cancelled")
        late = self._ingest(order, 23, "PH4-LATE", state_value="picked_up")
        first.invalidate_recordset()
        self.assertEqual(late.event_type, "crp_unmatched")
        self.assertEqual(late.match_reason, "ambiguous_history")
        self.assertFalse(late.return_order_id)
        self.assertEqual(first.state, "requested")
        self.assertFalse(first.bosta_return_tracking_number)
        self.assertFalse(first.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)
        with self.assertRaises(UserError):
            first.action_reconcile_bosta_events()

    def test_11_strong_unique_reference_can_bind(self):
        _product, order, ret = self._ready_return()
        event = self._ingest(order, 10, "PH4-UNIQUE", state_value="ready_for_pickup")
        ret.invalidate_recordset()
        self.assertEqual(event.event_type, "crp")
        self.assertEqual(event.return_order_id, ret)
        self.assertEqual(ret.bosta_return_tracking_number, "PH4-UNIQUE")
        self.assertEqual(ret.state, "pickup_pending")
        self.assertFalse(ret.picking_ids)

    def test_12_manual_link_cannot_steal_tracking_and_can_bind(self):
        product, order, ret = self._ready_return()
        _other_product, other_order, other = self._ready_return()
        self._ingest(order, 10, "PH4-STEAL", state_value="ready_for_pickup")
        conflict = self._ingest(
            other_order,
            23,
            "PH4-STEAL",
            state_value="picked_up",
            reference="izone-eg:%s" % self._canonical(other_order),
            timestamp="2026-09-30 12:05:00",
        )
        self.assertEqual(conflict.match_reason, "reference_conflict")
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "pickup_pending")
        self.assertFalse(ret.picking_ids)
        with self.assertRaises(UserError):
            conflict.action_link_to_return(other)
        with self.assertRaises(UserError):
            conflict.action_link_to_return(ret)
        ret.invalidate_recordset()
        other.invalidate_recordset()
        self.assertEqual(ret.bosta_return_tracking_number, "PH4-STEAL")
        self.assertFalse(other.bosta_return_tracking_number)
        self.assertEqual(conflict.event_type, "crp_unmatched")

        product_m = self._product("PH4 Manual")
        order_m = self._deliver([(product_m, 2, 100.0)])
        self._stamp(order_m)
        first = self._refund(order_m, [(product_m, 1)])
        second = self._refund(order_m, [(product_m, 1)])
        waiting = self._ingest(order_m, 10, "PH4-MANUAL", state_value="ready_for_pickup")
        self.assertEqual(waiting.match_reason, "ambiguous_history")
        wizard = self.env["izone.bosta.link.wizard"].create(
            {"event_id": waiting.id, "return_order_id": first.id}
        )
        wizard.action_link_to_return()
        waiting.invalidate_recordset()
        first.invalidate_recordset()
        second.invalidate_recordset()
        self.assertEqual(waiting.event_type, "crp")
        self.assertEqual(waiting.return_order_id, first)
        self.assertEqual(waiting.match_reason, "manual")
        self.assertEqual(first.bosta_return_tracking_number, "PH4-MANUAL")
        self.assertEqual(first.state, "pickup_pending")
        self.assertFalse(second.bosta_return_tracking_number)
        self.assertEqual(second.state, "requested")
        follow = self._ingest(order_m, 23, "PH4-MANUAL", state_value="picked_up", timestamp="2026-09-30 13:00:00")
        first.invalidate_recordset()
        second.invalidate_recordset()
        self.assertEqual(follow.return_order_id, first)
        self.assertEqual(first.state, "picked_up")
        self.assertEqual(self._qty(product_m, self._transit(order_m)), 1)
        self.assertEqual(second.state, "requested")
        self.assertFalse(second.picking_ids)

    def _bind_export_warehouse(self, order):
        self.store.write(
            {
                "shopify_location_id": "63113363652",
                "shopify_stock_type": "free_qty",
            }
        )
        self.env["shopify.location"].create(
            {
                "name": "Phase4 Export",
                "shopify_location_id": self.store.shopify_location_id,
                "shopify_store_id": self.store.id,
                "export_stock_warehouse_ids": [(6, 0, order.warehouse_id.ids)],
            }
        )

    def _export_qty(self, product):
        return self.env["shopify.stock.service"]._compute_export_quantity(self.store, product)

    def test_26_good_receipt_increases_shopify_export_qty(self):
        product, order, ret = self._picked(qty=1)
        self._bind_export_warehouse(order)
        before = self._export_qty(product)
        ret.action_confirm_receipt({ret.line_ids.id: {"good": 1, "damaged": 0}})
        self.assertEqual(self._export_qty(product), before + 1)

    def test_27_damaged_receipt_does_not_change_shopify_export_qty(self):
        product, order, ret = self._picked(qty=1)
        self._bind_export_warehouse(order)
        before = self._export_qty(product)
        ret.action_confirm_receipt(damaged_quantities={ret.line_ids.id: 1})
        self.assertEqual(self._qty(product, self._damaged_location(order)), 1)
        self.assertEqual(self._export_qty(product), before)

    def test_28_return_transit_does_not_change_shopify_export_qty(self):
        product, order, ret = self._ready_return(qty=2)
        self._bind_export_warehouse(order)
        before = self._export_qty(product)
        ret.action_confirm_pickup()
        self.assertGreater(self._qty(product, self._transit(order)), 0)
        self.assertEqual(self._export_qty(product), before)
