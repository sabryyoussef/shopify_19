# -*- coding: utf-8 -*-
"""WP7 Odoo — Bosta outbound webhook correlation via shopify_bosta_correlation."""

from odoo.tests import TransactionCase, tagged

from odoo.addons.izone_shipping_workflow.services import shopify_bosta_correlation as sbc


@tagged("post_install", "-at_install", "wp3_qualification", "wp7_correlation")
class TestWp7WebhookCorrelation(TransactionCase):
    def _sale_with_outbound(self, tracking=None, global_ref=None):
        product = self.env["product.product"].create(
            {"name": "WP7 Product", "type": "consu", "is_storable": True}
        )
        partner = self.env["res.partner"].create({"name": "WP7 Customer"})
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].for_order(order)
        outbound = self.env["izone.bosta.outbound.shipment"].create_for_shipment(shipment)
        if tracking:
            outbound.tracking_number = tracking
        if global_ref:
            outbound.global_reconciliation_ref = global_ref
        return order, shipment, outbound

    def _send_payload(self, outbound, **extra):
        payload = {
            "type": {"code": 10, "value": "Send"},
            "state": 21,
            "trackingNumber": outbound.tracking_number,
            "businessReference": outbound.global_reconciliation_ref,
        }
        payload.update(extra)
        return payload

    def test_tracking_correlation_applies_lifecycle(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        _order, shipment, outbound = self._sale_with_outbound(tracking="WP7-TRK-OK")
        shipment.lifecycle_state = "ready_for_bosta_pickup"
        payload = self._send_payload(outbound)
        payload["state"] = 24
        ok, _detail = Outbound.ingest_outbound_webhook(payload)
        self.assertTrue(ok)
        self.assertEqual(shipment.lifecycle_state, "in_transit")

    def test_global_ref_correlation_without_tracking(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        ref = "550e8400-e29b-41d4-a716-446655440099"
        _order, shipment, outbound = self._sale_with_outbound(global_ref=ref)
        shipment.lifecycle_state = "ready_for_bosta_pickup"
        payload = {
            "type": {"code": 10, "value": "Send"},
            "state": 21,
            "businessReference": ref,
        }
        ok, _detail = Outbound.ingest_outbound_webhook(payload)
        self.assertTrue(ok)

    def test_missing_identifiers_needs_review_no_stock(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        _order, shipment, _outbound = self._sale_with_outbound()
        before = shipment.lifecycle_state
        ok, _detail = Outbound.ingest_outbound_webhook({"type": {"code": 10, "value": "Send"}, "state": 21})
        self.assertFalse(ok)
        self.assertEqual(shipment.lifecycle_state, before)
        review = self.env["izone.shipment.event"].search(
            [("state", "=", "needs_review"), ("carrier", "=", "bosta")], limit=1
        )
        self.assertTrue(review)

    def test_ambiguous_business_reference_needs_review(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        product = self.env["product.product"].create({"name": "WP7 Amb", "type": "consu"})
        partner = self.env["res.partner"].create({"name": "WP7 Amb Customer"})
        for _i in range(2):
            order = self.env["sale.order"].create(
                {
                    "partner_id": partner.id,
                    "client_order_ref": "#WP7-AMB#",
                    "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
                }
            )
            order.action_confirm()
            self.env["izone.bosta.outbound.shipment"].create_for_shipment(
                self.env["izone.shipment"].for_order(order)
            )
        ok, _detail = Outbound.ingest_outbound_webhook(
            {
                "type": {"code": 10, "value": "Send"},
                "state": 24,
                "businessReference": "#WP7-AMB#",
            }
        )
        self.assertFalse(ok)
        self.assertIn("Ambiguous", _detail)
        review = self.env["izone.shipment.event"].search(
            [("event_key", "like", "bosta:outbound-review:%"), ("carrier", "=", "bosta")], limit=1
        )
        self.assertEqual(review.state, "needs_review")

    def test_exactly_once_duplicate_event_key(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        _order, shipment, outbound = self._sale_with_outbound(tracking="WP7-IDEM")
        shipment.lifecycle_state = "ready_for_bosta_pickup"
        payload = self._send_payload(outbound)
        payload["state"] = 24
        self.assertTrue(Outbound.ingest_outbound_webhook(payload)[0])
        before = shipment.lifecycle_state
        self.assertTrue(Outbound.ingest_outbound_webhook(payload)[0])
        self.assertEqual(shipment.lifecycle_state, before)
        dup = self.env["izone.shipment.event"].search([("state", "=", "duplicate")], limit=1)
        self.assertTrue(dup)

    def test_weak_sale_order_id_on_event_not_used(self):
        """Sale-order-only evidence must not match when strong identifiers are disabled."""
        event = sbc.CarrierEventIdentity(company_id=1, odoo_sale_order_id=99)
        candidate = sbc.ShipmentCorrelationCandidate(
            company_id=1,
            shipment_id=1,
            sale_order_id=99,
        )
        result = sbc.correlate_carrier_event(event, [candidate], allow_weak_identifiers=False)
        self.assertEqual(result.outcome, sbc.OUTCOME_NEEDS_REVIEW)
        self.assertEqual(result.reason, sbc.REASON_UNMATCHED)
