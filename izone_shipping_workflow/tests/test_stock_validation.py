# -*- coding: utf-8 -*-
"""WP6-B2: stock validation safety with stock_sms SMS confirmation enabled."""
from unittest.mock import patch

import odoo
from odoo.tests import TransactionCase, tagged

from odoo.addons.izone_shipping_workflow.models import izone_shipment as shipment_mod
from odoo.addons.izone_shipping_workflow.tests.bosta_trusted import trusted_bosta_ingest


@tagged("post_install", "-at_install", "izone_wp6b2")
class TestStockValidationSafety(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        cls.company = cls.env.company
        cls.company.write({"stock_confirmation_type": "sms", "stock_text_confirmation": True,
                           "has_received_warning_stock_sms": False})
        cls.wh = cls.env["stock.warehouse"].search([("company_id", "=", cls.company.id)], limit=1)
        cls.stock = cls.wh.lot_stock_id
        cls.customers = cls.env.ref("stock.stock_location_customers")
        cls.partner = cls.env["res.partner"].create({"name": "WP6B2 Test Customer", "phone": "+20100000000"})
        cls.product = cls.env["product.product"].create(
            {"name": "WP6B2 Widget", "type": "consu", "is_storable": True}
        )
        cls.Shipment = cls.env["izone.shipment"]

    def setUp(self):
        super().setUp()
        # stock_sms disables its wizard while modules.module.current_test is set;
        # force production behaviour so the interception really happens.
        p = patch.object(odoo.modules.module, "current_test", False)
        p.start()
        self.addCleanup(p.stop)

    # helpers ---------------------------------------------------------
    def _stock(self, qty, product=None):
        self.env["stock.quant"]._update_available_quantity(product or self.product, self.stock, qty)

    def _order(self, qty=2.0, product=None):
        so = self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "warehouse_id": self.wh.id,
            "order_line": [(0, 0, {"product_id": (product or self.product).id, "product_uom_qty": qty})],
        })
        so.action_confirm()
        out = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        self.assertEqual(len(out), 1)
        return so, out

    def _delivered(self, shipment, key="k-delivered"):
        return self.Shipment.ingest_event(key, "shopify", "delivered", "delivered_to_customer",
                                          order=shipment.sale_order_id, shipment=shipment)

    def _moves(self, so):
        return self.env["stock.move"].search_count([("sale_line_id", "in", so.order_line.ids)])

    def _bosta_handover(self, sh, key=None):
        key = key or "test:bosta:handover:%s" % sh.id
        return trusted_bosta_ingest(sh, key)

    # tests -----------------------------------------------------------
    def test_00_sms_wizard_intercepts_raw_validate(self):
        self._stock(10)
        so, out = self._order()
        res = out.button_validate()
        self.assertIsInstance(res, dict)
        self.assertEqual(res.get("res_model"), "confirm.stock.sms")
        self.assertEqual(out.state, "assigned")

    def test_01_physical_handover_done_and_advances(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        ev = self._bosta_handover(sh, key="b2-handover-01")
        self.assertEqual(ev.state, "processed")
        self.assertEqual(out.state, "done")
        self.assertEqual(out.location_dest_id, sh.transit_location_id)
        self.assertEqual(sh.lifecycle_state, "handed_to_courier")
        self.assertIn(out, sh.handover_picking_ids)

    def test_02_delivery_after_handover_done(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        self._bosta_handover(sh, key="b2-handover-02")
        ev = self._delivered(sh)
        self.assertEqual(ev.state, "processed")
        self.assertTrue(sh.customer_delivered)
        self.assertEqual(sh.lifecycle_state, "delivered_to_customer")
        self.assertTrue(sh.customer_picking_ids)
        self.assertTrue(all(p.state == "done" for p in sh.customer_picking_ids))
        self.assertEqual(sh.customer_picking_ids.location_id, sh.transit_location_id)
        self.assertEqual(so.order_line.qty_delivered, 2.0)

    def test_03_fulfilled_does_not_handover(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        sh.write({"lifecycle_state": "draft"})
        validated = sh.handover_pickings(out)  # connector fulfillment_service.py:535 call shape
        self.assertFalse(validated)
        self.assertEqual(out.state, "assigned")
        self.assertEqual(out.location_dest_id, self.customers)
        self.assertEqual(sh.lifecycle_state, "ready_to_ship")
        self.assertFalse(sh.handover_picking_ids)

    def test_04_delivery_without_handover_validates_out(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        sh.handover_pickings(out)  # fulfilled: ready only
        ev = self._delivered(sh)
        self.assertEqual(ev.state, "processed")
        self.assertEqual(out.state, "done")
        self.assertEqual(out.location_dest_id, self.customers)
        self.assertTrue(sh.customer_delivered)
        self.assertEqual(so.order_line.qty_delivered, 2.0)

    def test_05_forced_wizard_keeps_event_for_retry(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        self._bosta_handover(sh, key="b2-handover-05")
        pickings_before = self.env["stock.picking"].search_count([])
        moves_before = self._moves(so)
        fake = {"type": "ir.actions.act_window", "res_model": "confirm.stock.sms", "res_id": 1}
        Picking = type(self.env["stock.picking"])
        with patch.object(Picking, "button_validate", lambda self: fake):
            ev = self._delivered(sh, key="k-retry")
        self.assertEqual(ev.state, "needs_review")
        self.assertIn("confirm.stock.sms", ev.result_message)
        self.assertFalse(sh.customer_delivered)
        self.assertEqual(sh.lifecycle_state, "handed_to_courier")
        self.assertFalse(sh.customer_picking_ids)
        self.assertEqual(self.env["stock.picking"].search_count([]), pickings_before)
        self.assertEqual(self._moves(so), moves_before)
        self.assertEqual(so.order_line.qty_delivered, 0.0)
        # same event again once validation works -> retried, no second row
        ev2 = self._delivered(sh, key="k-retry")
        self.assertEqual(ev2, ev)
        self.assertEqual(ev.state, "processed")
        self.assertTrue(sh.customer_delivered)
        self.assertEqual(self.env["izone.shipment.event"].search_count([("event_key", "=", "k-retry")]), 1)

    def test_06_forced_wizard_on_handover_no_partial_state(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        fake = {"type": "ir.actions.act_window", "res_model": "confirm.stock.sms", "res_id": 1}
        Picking = type(self.env["stock.picking"])
        with patch.object(Picking, "button_validate", lambda self: fake):
            ev = self._bosta_handover(sh, key="b2-handover-06")
        self.assertEqual(ev.state, "needs_review")
        self.assertEqual(out.state, "assigned")
        self.assertEqual(out.location_dest_id, self.customers)
        self.assertFalse(out.izone_transit_handover)
        self.assertFalse(sh.handover_picking_ids)
        self.assertNotEqual(sh.lifecycle_state, "handed_to_courier")

    def test_07_not_reserved_delivery_needs_review(self):
        product = self.env["product.product"].create({"name": "WP6B2 Short", "type": "consu", "is_storable": True})
        self._stock(1, product)
        so, out = self._order(qty=3.0, product=product)
        sh = self.Shipment.for_order(so)
        ev = self._delivered(sh, key="k-short")
        self.assertEqual(ev.state, "needs_review")
        self.assertFalse(sh.customer_delivered)
        self.assertNotEqual(out.state, "done")
        self.assertEqual(so.order_line.qty_delivered, 0.0)

    def test_08_partial_handover_creates_backorder(self):
        product = self.env["product.product"].create({"name": "WP6B2 Partial", "type": "consu", "is_storable": True})
        self._stock(3, product)
        so, out = self._order(qty=5.0, product=product)
        sh = self.Shipment.for_order(so)
        self._bosta_handover(sh, key="b2-handover-08")
        self.assertEqual(out.state, "done")
        self.assertEqual(sum(out.move_ids.mapped("quantity")), 3.0)
        backorder = so.picking_ids.filtered(lambda p: p.backorder_id == out)
        self.assertEqual(len(backorder), 1)
        self.assertEqual(sum(backorder.move_ids.mapped("product_uom_qty")), 2.0)
        self.assertNotIn(backorder.state, ("done", "cancel"))
        self.assertEqual(sh.lifecycle_state, "handed_to_courier")

    def test_09_duplicate_delivered_event_no_extra_moves(self):
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        self._bosta_handover(sh, key="b2-handover-09")
        self._delivered(sh, key="k-dup")
        moves = self._moves(so)
        pickings = len(so.picking_ids)
        ev = self._delivered(sh, key="k-dup")
        self.assertEqual(ev.state, "duplicate")
        ev3 = self._delivered(sh, key="k-dup-other-key")
        self.assertEqual(ev3.state, "processed")
        self.assertEqual(self._moves(so), moves)
        self.assertEqual(len(so.picking_ids), pickings)
        self.assertEqual(so.order_line.qty_delivered, 2.0)

    def test_10_reuses_open_customer_leg(self):
        """An open customer leg from the old code path is reused, not duplicated."""
        self._stock(10)
        so, out = self._order()
        sh = self.Shipment.for_order(so)
        self._bosta_handover(sh, key="b2-handover-10")
        leg = sh._izone_customer_leg_from_transit(so)
        sh.write({"customer_picking_ids": [(4, leg.id)]})
        count = len(so.picking_ids)
        self._delivered(sh, key="k-reuse")
        self.assertTrue(sh.customer_delivered)
        self.assertEqual(sh.customer_picking_ids, leg)
        self.assertEqual(leg.state, "done")
        self.assertEqual(len(so.picking_ids), count)
