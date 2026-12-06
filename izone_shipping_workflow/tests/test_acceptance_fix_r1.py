# -*- coding: utf-8 -*-
"""FINAL-ACCEPTANCE-FIX-R1 — Bosta-only WH→Transit handover + tracking conflict."""

import json

from odoo.tests import TransactionCase, tagged

from odoo.addons.izone_shipping_workflow.services import lifecycle_core as lc
from odoo.addons.izone_shipping_workflow.services import webhook_security


@tagged("post_install", "-at_install", "wp3_qualification", "izone_wp6b2", "acceptance_r1")
class TestAcceptanceFixR1(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        cls.Shipment = cls.env["izone.shipment"]
        cls.Outbound = cls.env["izone.bosta.outbound.shipment"]
        cls.wh = cls.env["stock.warehouse"].search([], limit=1)
        cls.stock = cls.wh.lot_stock_id

    def _product(self):
        return self.env["product.product"].create(
            {"name": "R1 Product", "type": "consu", "is_storable": True}
        )

    def _stock(self, product, qty):
        self.env["stock.quant"]._update_available_quantity(product, self.stock, qty)

    def _order(self, product):
        partner = self.env["res.partner"].create({"name": "R1 Customer"})
        so = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 2})],
            }
        )
        so.action_confirm()
        return so

    def _moves_count(self, so):
        return self.env["stock.move"].search_count([("sale_line_id", "in", so.order_line.ids)])

    def _outbound(self, so, tracking=None):
        sh = self.Shipment.for_order(so)
        outbound = self.Outbound.create_for_shipment(sh)
        if tracking:
            outbound.tracking_number = tracking
        return sh, outbound

    def _bosta_webhook(self, outbound, state_code=21, tracking=None):
        tracking = tracking or outbound.tracking_number
        param = webhook_security.outbound_webhook_secret_param(self.env.company.id)
        self.env["ir.config_parameter"].sudo().set_param(param, "r1-secret")
        payload = {
            "type": {"code": 10, "value": "Send"},
            "state": state_code,
            "trackingNumber": tracking,
            "businessReference": outbound.global_reconciliation_ref,
        }
        return self.Outbound.accept_bosta_outbound_webhook(payload, "r1-secret", None)

    def test_r1_shopify_picked_up_no_stock(self):
        product = self._product()
        self._stock(product, 10)
        so = self._order(product)
        sh = self.Shipment.for_order(so)
        moves_before = self._moves_count(so)
        self.Shipment.apply_carrier_status(so, "picked_up", carrier="shopify", event_key="r1:shopify:pickup")
        self.assertEqual(self._moves_count(so), moves_before)
        self.assertNotEqual(sh.lifecycle_state, "handed_to_courier")

    def test_r1_posta_picked_up_no_stock(self):
        product = self._product()
        self._stock(product, 10)
        so = self._order(product)
        moves_before = self._moves_count(so)
        self.Shipment.apply_carrier_status(so, "picked_up", carrier="posta", event_key="r1:posta:pickup")
        self.assertEqual(self._moves_count(so), moves_before)

    def test_r1_generic_transit_no_stock(self):
        product = self._product()
        self._stock(product, 10)
        so = self._order(product)
        moves_before = self._moves_count(so)
        self.Shipment.apply_carrier_status(so, "in_transit", carrier="posta", event_key="r1:transit")
        self.assertEqual(self._moves_count(so), moves_before)

    def test_r1_fake_bosta_handover_no_stock(self):
        product = self._product()
        self._stock(product, 10)
        so = self._order(product)
        sh = self.Shipment.for_order(so)
        out = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        moves_before = self._moves_count(so)
        ev = self.Shipment.ingest_event(
            "r1:fake:bosta",
            "bosta",
            "handed_to_courier",
            "handed_to_courier",
            order=so,
            shipment=sh,
            payload={"trackingNumber": "FAKE"},
        )
        self.assertEqual(ev.state, "needs_review")
        self.assertEqual(out.state, "assigned")
        self.assertEqual(self._moves_count(so), moves_before)

    def test_r1_authenticated_bosta_pickup_one_handover(self):
        product = self._product()
        self._stock(product, 10)
        so = self._order(product)
        sh, outbound = self._outbound(so, tracking="R1-BOSTA-OK")
        out = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        error, applied, _detail = self._bosta_webhook(outbound, state_code=21)
        self.assertFalse(error)
        self.assertTrue(applied)
        self.assertEqual(out.state, "done")
        self.assertEqual(sh.lifecycle_state, "handed_to_courier")
        self.assertEqual(len(sh.handover_picking_ids), 1)

    def test_r1_duplicate_bosta_pickup_no_duplicate_move(self):
        product = self._product()
        self._stock(product, 10)
        so = self._order(product)
        sh, outbound = self._outbound(so, tracking="R1-BOSTA-DUP")
        self._bosta_webhook(outbound, state_code=21)
        moves = self._moves_count(so)
        handovers = len(sh.handover_picking_ids)
        self._bosta_webhook(outbound, state_code=21)
        self.assertEqual(self._moves_count(so), moves)
        self.assertEqual(len(sh.handover_picking_ids), handovers)

    def test_r1_tracking_conflict_needs_review(self):
        product = self._product()
        so = self._order(product)
        sh, outbound = self._outbound(so, tracking="R1-KNOWN")
        ok, message = self.Outbound.ingest_outbound_webhook(
            {
                "type": {"code": 10, "value": "Send"},
                "state": 24,
                "trackingNumber": "R1-OTHER",
                "businessReference": outbound.global_reconciliation_ref,
            }
        )
        self.assertFalse(ok)
        self.assertIn("Tracking", message)
        review = self.env["izone.shipment.event"].search(
            [("state", "=", "needs_review"), ("carrier", "=", "bosta")], limit=1
        )
        self.assertTrue(review)
        out = so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        self.assertNotIn(out.state, ("done", "cancel"))

    def test_r1_picked_up_normalizes_to_in_transit(self):
        self.assertEqual(lc.normalize_status("picked_up"), lc.STATE_IN_TRANSIT)
