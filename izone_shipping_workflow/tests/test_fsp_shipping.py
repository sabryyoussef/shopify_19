# -*- coding: utf-8 -*-
"""FIX-SHIPPING-PAYMOB: courier pickup only from a trusted (authenticated Bosta)
event; Shopify statuses never prove collection; stock leaves the warehouse
exactly once whatever the order/duplication of events."""
from odoo.tests import TransactionCase, tagged

from .bosta_trusted import trusted_bosta_ingest


@tagged("post_install", "-at_install", "fsp_shipping")
class TestFspShipping(TransactionCase):
    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        self.wh = self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)
        self.product = self.env["product.product"].create(
            {"name": "FSP TEST Product", "type": "consu", "is_storable": True}
        )
        self.env["stock.quant"]._update_available_quantity(self.product, self.wh.lot_stock_id, 10)
        partner = self.env["res.partner"].create({"name": "FSP TEST Customer"})
        self.order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "warehouse_id": self.wh.id,
                "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 2})],
            }
        )
        self.order.action_confirm()
        self.Shipment = self.env["izone.shipment"]
        self.Event = self.env["izone.shipment.event"]
        self.transit = self.Shipment._transit_location(self.env.company)

    # helpers ---------------------------------------------------------
    def _qty(self, location):
        return self.product.with_context(location=location.id).qty_available

    def _wh_out_moves(self):
        return self.env["stock.move"].search(
            [
                ("product_id", "=", self.product.id),
                ("state", "=", "done"),
                ("location_id", "child_of", self.wh.lot_stock_id.id),
            ]
        )

    def _customer_qty(self):
        moves = self.env["stock.move"].search(
            [("product_id", "=", self.product.id), ("state", "=", "done"), ("location_dest_id.usage", "=", "customer")]
        )
        return sum(moves.mapped("quantity"))

    def _ev(self, key):
        return self.Event.search([("event_key", "=", key)])

    def _ready(self):
        shipment = self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        return shipment

    # tests -------------------------------------------------------------
    def test_fulfilled_stays_ready_and_shopify_statuses_skipped(self):
        shipment = self._ready()
        for i, status in enumerate(("picked_up", "in_transit", "out_for_delivery", "attempted_delivery")):
            key = "fsp:shp:%s" % i
            self.Shipment.apply_carrier_status(self.order, status, carrier="shopify", event_key=key)
            self.assertEqual(self._ev(key).state, "skipped", status)
            self.assertEqual(self._ev(key).result_message, "shopify_status_before_courier_collection")
        # hardened direct entry point uses the same guarded path
        self.Shipment.on_shopify_shipment_status(self.order, "in_transit")
        self.assertEqual(self._ev("shopify:shipment_status:%s:in_transit" % self.order.id).state, "skipped")
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 10, "no stock move without courier collection")
        self.assertFalse(self._wh_out_moves())

    def test_untrusted_pickup_claims_never_move_stock(self):
        shipment = self._ready()
        # Shopify / Posta / unauthenticated "bosta" claiming collection
        self.Shipment.apply_carrier_status(self.order, "handed_to_courier", carrier="shopify", event_key="fsp:u:1")
        self.Shipment.apply_carrier_status(self.order, "handed_to_courier", carrier="posta", event_key="fsp:u:2")
        forged = self.Shipment.bosta_pickup_provenance_payload("forged", physical_pickup=True)
        self.Shipment.apply_carrier_status(
            self.order, "handed_to_courier", carrier="bosta", event_key="fsp:u:3", payload=forged
        )
        for key in ("fsp:u:1", "fsp:u:2", "fsp:u:3"):
            self.assertEqual(self._ev(key).state, "needs_review", key)
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 10)
        self.assertFalse(self._wh_out_moves())

    def test_trusted_pickup_one_move_and_duplicate(self):
        shipment = self._ready()
        trusted_bosta_ingest(shipment, "fsp:b:h1")
        self.assertEqual(shipment.lifecycle_state, "handed_to_courier")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 2)
        moves = self._wh_out_moves()
        self.assertEqual(sum(moves.mapped("quantity")), 2)
        dup = trusted_bosta_ingest(shipment, "fsp:b:h1")
        self.assertEqual(dup.state, "duplicate")
        trusted_bosta_ingest(shipment, "fsp:b:h2")  # second distinct pickup event
        self.assertEqual(self._wh_out_moves(), moves, "no second WH move")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        # Shopify in_transit after collection is accepted as status only
        self.Shipment.apply_carrier_status(self.order, "in_transit", carrier="shopify", event_key="fsp:b:t")
        self.assertEqual(shipment.lifecycle_state, "in_transit")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)

    def test_pickup_then_delivered_then_duplicates(self):
        shipment = self._ready()
        trusted_bosta_ingest(shipment, "fsp:f:h")
        trusted_bosta_ingest(shipment, "fsp:f:d", raw="delivered", state="delivered_to_customer")
        self.assertTrue(shipment.customer_delivered)
        self.Shipment.on_shopify_shipment_status(self.order, "delivered")
        self.Shipment.on_shopify_shipment_status(self.order, "delivered")
        trusted_bosta_ingest(shipment, "fsp:f:d", raw="delivered", state="delivered_to_customer")
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 0)
        self.assertEqual(self._customer_qty(), 2, "exactly one customer delivery")

    def test_ready_to_shopify_delivered_direct_single_deduction(self):
        """Delivered without pickup: WH -> Customer once; transit untouched."""
        shipment = self._ready()
        self.Shipment.on_shopify_shipment_status(self.order, "delivered")
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        self.assertFalse(shipment.handover_picking_ids)
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 0)
        self.assertEqual(self._customer_qty(), 2)
        moves = self._wh_out_moves()
        # duplicates and a late (out-of-order) trusted pickup change nothing
        self.Shipment.on_shopify_shipment_status(self.order, "delivered")
        late = trusted_bosta_ingest(shipment, "fsp:late:h")
        self.assertEqual(late.state, "skipped")
        self.assertEqual(late.result_message, "monotonic_regress")
        self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.Shipment.on_shopify_shipment_status(self.order, "in_transit")
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer", "no regression")
        self.assertEqual(self._wh_out_moves(), moves)
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 0)
        self.assertEqual(self._customer_qty(), 2)
