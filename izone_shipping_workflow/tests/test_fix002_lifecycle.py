# -*- coding: utf-8 -*-
"""IZONE-TRAINING-FIX-002: Shopify Fulfilled = Ready for Bosta Pickup,
courier collection only via the authenticated Bosta event, no double stock."""
from odoo.tests import TransactionCase, tagged

from .bosta_trusted import trusted_bosta_ingest


@tagged("post_install", "-at_install", "fix002")
class TestFix002Lifecycle(TransactionCase):
    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        self.wh = self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)
        self.product = self.env["product.product"].create(
            {"name": "FIX002 TEST Product", "type": "consu", "is_storable": True}
        )
        self.env["stock.quant"]._update_available_quantity(self.product, self.wh.lot_stock_id, 10)
        partner = self.env["res.partner"].create({"name": "FIX002 TEST Customer"})
        self.order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "warehouse_id": self.wh.id,
                "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 2})],
            }
        )
        self.order.action_confirm()
        self.Shipment = self.env["izone.shipment"]

    def _wh_qty(self):
        return self.product.with_context(location=self.wh.lot_stock_id.id).qty_available

    def _customer_qty(self):
        moves = self.env["stock.move"].search(
            [("product_id", "=", self.product.id), ("state", "=", "done"), ("location_dest_id.usage", "=", "customer")]
        )
        return sum(moves.mapped("quantity"))

    def test_fulfilled_is_ready_not_collected(self):
        shipment = self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertFalse(shipment.handover_picking_ids.filtered(lambda p: p.state == "done"))
        self.assertEqual(self._wh_qty(), 10, "Fulfilled must not move stock")

    def test_shopify_in_transit_before_collection_is_informational(self):
        shipment = self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.Shipment.apply_carrier_status(self.order, "in_transit", carrier="shopify", event_key="fix002:shp:1")
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        ev = self.env["izone.shipment.event"].search([("event_key", "=", "fix002:shp:1")])
        self.assertEqual(ev.state, "skipped")
        # later authenticated Bosta collection is still accepted
        trusted_bosta_ingest(shipment, "fix002:bosta:handed")
        self.assertEqual(shipment.lifecycle_state, "handed_to_courier")
        self.assertEqual(self._wh_qty(), 8)

    def test_full_lifecycle_and_duplicates_single_deduction(self):
        shipment = self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        trusted_bosta_ingest(shipment, "fix002:bosta:h1")
        self.assertEqual(shipment.lifecycle_state, "handed_to_courier")
        self.assertEqual(self._wh_qty(), 8)
        # duplicate collection event and duplicate Shopify fulfilled: no change
        dup = trusted_bosta_ingest(shipment, "fix002:bosta:h1")
        self.assertEqual(dup.state, "duplicate")
        self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.assertEqual(shipment.lifecycle_state, "handed_to_courier", "Fulfilled must not regress a collected shipment")
        self.assertEqual(self._wh_qty(), 8)
        trusted_bosta_ingest(shipment, "fix002:bosta:d1", raw="delivered", state="delivered_to_customer")
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        trusted_bosta_ingest(shipment, "fix002:bosta:d2", raw="delivered", state="delivered_to_customer")
        self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        self.assertEqual(self._wh_qty(), 8, "exactly one WH deduction")
        self.assertEqual(self._customer_qty(), 2, "exactly one customer delivery")
