# -*- coding: utf-8 -*-
"""IZONE-COMPLETE-REMEDIATION: full Bosta lifecycle through the real
authenticated controller with the mock outbound client.

Outbound created by Odoo (mock) → businessReference/tracking stored on the
mapping → authenticated webhook pickup → exactly one WH→Transit move →
delivered → duplicates / out-of-order / forged / unlinked change nothing.
"""
import json

from odoo.tests import HttpCase, tagged

from odoo.addons.izone_shipping_workflow.services import webhook_security

URL = "/izone/bosta/webhook/outbound"
SECRET = "remed-bosta-test-secret"


@tagged("post_install", "-at_install", "remed")
class TestRemedBostaE2E(HttpCase):
    def setUp(self):
        super().setUp()
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param("izone_shipping_workflow.use_transit", "True")
        ICP.set_param("izone_shipping_workflow.bosta_use_mock_client", "True")
        ICP.set_param("izone_shipping_workflow.bosta_outbound_create_enabled", "True")
        ICP.set_param("izone_shipping_workflow.bosta_outbound_webhook_secret", "")
        for company in self.env["res.company"].sudo().search([]):
            ICP.set_param(webhook_security.outbound_webhook_secret_param(company.id), "")
        ICP.set_param(webhook_security.outbound_webhook_secret_param(self.env.company.id), SECRET)
        self.wh = self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)
        self.product = self.env["product.product"].create(
            {"name": "REMED Bosta Product", "type": "consu", "is_storable": True}
        )
        self.env["stock.quant"]._update_available_quantity(self.product, self.wh.lot_stock_id, 10)
        partner = self.env["res.partner"].create(
            {"name": "REMED Bosta Customer", "street": "12 Remediation Test Street, Building 4", "city": "Cairo",
             "phone": "01000000000", "bosta_city": "Cairo", "bosta_district_id": "remed-district-1"}
        )
        self.order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "warehouse_id": self.wh.id,
                "order_line": [(0, 0, {"product_id": self.product.id, "product_uom_qty": 2})],
            }
        )
        self.order.action_confirm()
        self.Shipment = self.env["izone.shipment"]
        self.Event = self.env["izone.shipment.event"].sudo()
        self.transit = self.Shipment._transit_location(self.env.company)
        # Shopify "Fulfilled" → Ready only; never pickup evidence
        self.shipment = self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.assertEqual(self.shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.Shipment.on_shopify_marked_fulfilled_ready_for_bosta(self.order)
        self.assertEqual(self._qty(self.wh.lot_stock_id), 10)
        # Outbound created by Odoo through the (mock) carrier adapter
        Outbound = self.env["izone.bosta.outbound.shipment"]
        self.outbound = self.env["izone.carrier.adapter"].create_bosta_outbound_shipment(self.shipment)
        self.assertTrue(self.outbound.tracking_number, "mock create stores tracking")
        self.assertEqual(self.outbound.api_state, "submitted")
        self.assertTrue(self.outbound.global_reconciliation_ref)
        again = self.env["izone.carrier.adapter"].create_bosta_outbound_shipment(self.shipment)
        self.assertEqual(again, self.outbound, "no duplicate carrier shipment")
        self.assertEqual(Outbound.search_count([("shipment_id", "=", self.shipment.id)]), 1)

    # helpers ----------------------------------------------------------
    def _qty(self, location):
        return self.product.with_context(location=location.id).qty_available

    def _wh_out_moves(self):
        return self.env["stock.move"].search(
            [("product_id", "=", self.product.id), ("state", "=", "done"),
             ("location_id", "child_of", self.wh.lot_stock_id.id)]
        )

    def _customer_qty(self):
        moves = self.env["stock.move"].search(
            [("product_id", "=", self.product.id), ("state", "=", "done"),
             ("location_dest_id.usage", "=", "customer")]
        )
        return sum(moves.mapped("quantity"))

    def _send(self, state_code, secret=SECRET, tracking=None, reference=None, company_header=None):
        payload = {
            "type": {"code": 10, "value": "Send"},
            "state": state_code,
            "trackingNumber": self.outbound.tracking_number if tracking is None else tracking,
            "businessReference": self.outbound.global_reconciliation_ref if reference is None else reference,
        }
        headers = {"Content-Type": "application/json"}
        if secret is not None:
            headers["X-Bosta-Secret"] = secret
        if company_header is not None:
            headers["X-Izone-Company-Id"] = str(company_header)
        res = self.url_open(URL, data=json.dumps(payload).encode(), headers=headers)
        self.env.invalidate_all()
        return res

    def _assert_untouched(self):
        self.assertEqual(self.shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 10)
        self.assertFalse(self._wh_out_moves())

    # tests --------------------------------------------------------------
    def test_full_lifecycle_duplicates(self):
        res = self._send(21)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertEqual(self.shipment.lifecycle_state, "handed_to_courier")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 2)
        moves = self._wh_out_moves()
        self.assertEqual(sum(moves.mapped("quantity")), 2)
        key = "bosta:outbound:%s:%s:21:" % (self.env.company.id, self.outbound.tracking_number)
        self.assertEqual(self.Event.search_count([("event_key", "=", key)]), 1)
        # duplicate pickup + a second pickup code → no new WH move
        self.assertEqual(self._send(21).status_code, 200)
        self.assertEqual(self._send(22).status_code, 200)
        self.assertEqual(self.Event.search_count([("event_key", "=", key)]), 1)
        self.assertEqual(self._wh_out_moves(), moves)
        self.assertEqual(self._send(24).status_code, 200)
        self.assertEqual(self.shipment.lifecycle_state, "in_transit")
        self.assertEqual(self._send(45).status_code, 200)
        self.assertEqual(self.shipment.lifecycle_state, "delivered_to_customer")
        self.assertTrue(self.shipment.customer_delivered)
        self.assertEqual(self._qty(self.transit), 0)
        self.assertEqual(self._customer_qty(), 2)
        # duplicates + late out-of-order events after delivery
        for code in (45, 21, 24, 41):
            self.assertEqual(self._send(code).status_code, 200)
        self.Shipment.on_shopify_shipment_status(self.order, "delivered")
        self.assertEqual(self.shipment.lifecycle_state, "delivered_to_customer")
        self.assertEqual(self._wh_out_moves(), moves)
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._customer_qty(), 2, "exactly one customer delivery")

    def test_delivered_before_pickup_single_deduction(self):
        self.assertEqual(self._send(45).status_code, 200)
        self.assertEqual(self.shipment.lifecycle_state, "delivered_to_customer")
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 0)
        moves = self._wh_out_moves()
        self.assertEqual(self._send(21).status_code, 200)  # late pickup
        self.assertEqual(self._send(45).status_code, 200)
        self.assertEqual(self._wh_out_moves(), moves)
        self.assertEqual(self._qty(self.wh.lot_stock_id), 8)
        self.assertEqual(self._qty(self.transit), 0)
        self.assertEqual(self._customer_qty(), 2)

    def test_unauthenticated_and_forged_rejected(self):
        self.assertEqual(self._send(21, secret=None).status_code, 401)
        self.assertEqual(self._send(21, secret="").status_code, 401)
        self.assertEqual(self._send(21, secret="wrong").status_code, 401)
        other = self.env["res.company"].sudo().search([("id", "!=", self.env.company.id)], limit=1)
        if other:
            self.assertEqual(self._send(21, company_header=other.id).status_code, 403)
        # Shopify / Posta claims of pickup never move stock
        self.Shipment.apply_carrier_status(self.order, "handed_to_courier", carrier="shopify", event_key="remed:s")
        self.Shipment.on_shopify_shipment_status(self.order, "in_transit")
        self._assert_untouched()
        self.assertFalse(self.Event.search_count([("event_key", "like", "bosta:outbound:%")]))

    def test_unlinked_event_goes_to_review(self):
        res = self._send(21, tracking="UNKNOWN-TRK-1", reference="")
        self.assertEqual(res.status_code, 422)
        review = self.Event.search([("event_key", "like", "bosta:outbound-review:%UNKNOWN-TRK-1%")])
        self.assertEqual(len(review), 1)
        self.assertEqual(review.state, "needs_review")
        res = self._send(21, tracking="", reference="")
        self.assertEqual(res.status_code, 422, "missing identifiers")
        self._assert_untouched()
        # conflicting tracking for a known businessReference → review, no stock
        res = self._send(21, tracking="OTHER-TRK-2")
        self.assertEqual(res.status_code, 422)
        self._assert_untouched()
