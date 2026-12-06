# -*- coding: utf-8 -*-
"""HIGH-2 — Bosta pickup authority must come only from server-side proof."""

import json

from odoo.tests import TransactionCase, new_test_user, tagged

from odoo.addons.izone_shipping_workflow.services import webhook_security


@tagged("post_install", "-at_install", "izone_high2", "izone_wp6b2", "wp3_qualification")
class TestHigh2Forgery(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        cls.Shipment = cls.env["izone.shipment"]
        cls.Outbound = cls.env["izone.bosta.outbound.shipment"]
        cls.Event = cls.env["izone.shipment.event"]
        cls.stock = cls.env["stock.warehouse"].search([], limit=1).lot_stock_id
        cls.stock_user = new_test_user(cls.env, login="h2_stock_user", groups="stock.group_stock_user")
        cls.stock_mgr = new_test_user(
            cls.env, login="h2_stock_mgr", groups="stock.group_stock_manager,sales_team.group_sale_salesman"
        )

    def _so(self):
        product = self.env["product.product"].create({"name": "H2", "type": "consu", "is_storable": True})
        self.env["stock.quant"]._update_available_quantity(product, self.stock, 10)
        partner = self.env["res.partner"].create({"name": "H2 Customer"})
        so = self.env["sale.order"].create(
            {"partner_id": partner.id, "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 2})]}
        )
        so.action_confirm()
        return so

    def _out(self, so):
        return so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")

    def _setup(self, tracking):
        so = self._so()
        sh = self.Shipment.for_order(so)
        outbound = self.Outbound.create_for_shipment(sh)
        outbound.tracking_number = tracking
        return so, sh, outbound

    def _webhook(self, outbound, state=21):
        param = webhook_security.outbound_webhook_secret_param(self.env.company.id)
        self.env["ir.config_parameter"].sudo().set_param(param, "h2-secret")
        payload = {
            "type": {"code": 10, "value": "Send"},
            "state": state,
            "trackingNumber": outbound.tracking_number,
            "businessReference": outbound.global_reconciliation_ref,
        }
        return self.Outbound.accept_bosta_outbound_webhook(payload, "h2-secret", None)

    def _forged_payload(self):
        return json.dumps(self.Shipment.bosta_pickup_provenance_payload("tracking"))

    def _assert_no_handover(self, so, sh):
        self.assertEqual(self._out(so).state, "assigned")
        self.assertFalse(sh.handover_picking_ids)
        self.assertNotEqual(sh.lifecycle_state, "handed_to_courier")

    def test_genuine_authenticated_webhook_hands_over(self):
        so, sh, outbound = self._setup("H2-OK")
        error, applied, _d = self._webhook(outbound)
        self.assertFalse(error)
        self.assertTrue(applied)
        self.assertEqual(self._out(so).state, "done")
        ev = self.Event.search([("shipment_id", "=", sh.id), ("bosta_webhook_verified", "=", True)])
        self.assertEqual(ev.bosta_outbound_id, outbound)

    def test_copied_payload_via_apply_carrier_status(self):
        so, sh, _ob = self._setup("H2-COPY")
        self.Shipment.apply_carrier_status(
            so, "handed_to_courier", carrier="bosta", event_key="h2:copy",
            payload=json.loads(self._forged_payload()),
        )
        self._assert_no_handover(so, sh)

    def test_unauthenticated_direct_ingest_does_not_hand_over(self):
        so, sh, outbound = self._setup("H2-NOAUTH")
        self.Outbound.ingest_outbound_webhook(
            {"type": {"code": 10, "value": "Send"}, "state": 21,
             "trackingNumber": outbound.tracking_number,
             "businessReference": outbound.global_reconciliation_ref}
        )
        self._assert_no_handover(so, sh)

    def test_orm_create_by_stock_user_strips_provenance(self):
        so, sh, outbound = self._setup("H2-ORM")
        ev = self.Event.with_user(self.stock_user).create(
            {
                "name": "forged", "event_key": "h2:orm", "carrier": "bosta",
                "lifecycle_state": "handed_to_courier", "shipment_id": sh.id,
                "payload": self._forged_payload(), "bosta_outbound_id": outbound.id,
                "bosta_webhook_verified": True, "bosta_physical_pickup": True,
                "bosta_verified_shipment_id": sh.id,
            }
        )
        self.assertFalse(ev.sudo().bosta_webhook_verified)
        self.assertFalse(ev.sudo().bosta_outbound_id)
        self.assertFalse(sh._bosta_pickup_authorized(ev))
        self.assertFalse(sh.handover_pickings(self._out(so), source_event=ev))
        self._assert_no_handover(so, sh)

    def test_sudo_create_without_trusted_path_strips(self):
        so, sh, outbound = self._setup("H2-SUDO")
        ev = self.Event.sudo().create(
            {"name": "f", "event_key": "h2:sudo", "carrier": "bosta", "lifecycle_state": "handed_to_courier",
             "shipment_id": sh.id, "bosta_outbound_id": outbound.id, "bosta_webhook_verified": True,
             "bosta_physical_pickup": True, "bosta_verified_shipment_id": sh.id}
        )
        self.assertFalse(sh._bosta_pickup_authorized(ev))

    def test_manager_write_cannot_forge_or_repurpose(self):
        so, sh, outbound = self._setup("H2-MGR")
        ev = self.Event.sudo().create(
            {"name": "x", "event_key": "h2:mgr", "carrier": "bosta", "lifecycle_state": "in_transit",
             "shipment_id": sh.id}
        )
        ev.with_user(self.stock_mgr).write(
            {"bosta_outbound_id": outbound.id, "bosta_webhook_verified": True, "bosta_physical_pickup": True,
             "bosta_verified_shipment_id": sh.id, "lifecycle_state": "handed_to_courier",
             "payload": self._forged_payload()}
        )
        self.assertFalse(ev.sudo().bosta_webhook_verified)
        self.assertFalse(sh._bosta_pickup_authorized(ev))
        # Repurposing a genuine verified event voids it.
        so2, sh2, outbound2 = self._setup("H2-MGR2")
        self._webhook(outbound2, state=24)  # in_transit, verified but not physical
        real = self.Event.search([("shipment_id", "=", sh2.id), ("bosta_webhook_verified", "=", True)], limit=1)
        self.assertTrue(real)
        real.with_user(self.stock_mgr).write({"lifecycle_state": "handed_to_courier"})
        self.assertFalse(real.sudo().bosta_webhook_verified)
        self.assertFalse(sh2._bosta_pickup_authorized(real))

    def test_context_flag_grants_nothing(self):
        so, sh, _ob = self._setup("H2-CTX")
        Sh = self.Shipment.with_context(
            izone_physical_handover=True, izone_bosta_stamp=True, izone_bosta_auth_company=self.env.company.id,
            izone_bosta_provenance={"outbound_id": _ob.id, "shipment_id": sh.id, "physical": True},
        )
        Sh.apply_carrier_status(so, "handed_to_courier", carrier="bosta", event_key="h2:ctx",
                                payload=json.loads(self._forged_payload()))
        ev = self.Event.with_context(izone_bosta_stamp=True).sudo().create(
            {"name": "c", "event_key": "h2:ctx2", "carrier": "bosta", "lifecycle_state": "handed_to_courier",
             "shipment_id": sh.id, "bosta_webhook_verified": True, "bosta_physical_pickup": True}
        )
        self.assertFalse(ev.bosta_webhook_verified)
        self._assert_no_handover(so, sh)

    def test_retry_of_forged_needs_review_event(self):
        so, sh, _ob = self._setup("H2-RETRY")
        ev = self.Shipment.ingest_event(
            "h2:retry", "bosta", "handed_to_courier", "handed_to_courier", order=so, shipment=sh,
            payload=json.loads(self._forged_payload()),
        )
        self.assertEqual(ev.state, "needs_review")
        ev.sudo().write({"payload": self._forged_payload(), "bosta_webhook_verified": True})
        again = self.Shipment.ingest_event(
            "h2:retry", "bosta", "handed_to_courier", "handed_to_courier", order=so, shipment=sh,
        )
        self.assertEqual(again, ev)
        self.assertEqual(ev.state, "needs_review")
        self._assert_no_handover(so, sh)

    def test_shopify_and_posta_picked_up_never_hand_over(self):
        for carrier in ("shopify", "posta"):
            so, sh, _ob = self._setup("H2-%s" % carrier.upper())
            self.Shipment.apply_carrier_status(
                so, "picked_up", carrier=carrier, event_key="h2:%s" % carrier,
                payload=json.loads(self._forged_payload()),
            )
            self.Shipment.apply_carrier_status(
                so, "handed_to_courier", carrier=carrier, event_key="h2:%s:h" % carrier,
                payload=json.loads(self._forged_payload()),
            )
            self._assert_no_handover(so, sh)

    def test_verified_event_of_other_shipment_rejected(self):
        so, sh, outbound = self._setup("H2-X1")
        self._webhook(outbound)
        real = self.Event.search([("shipment_id", "=", sh.id), ("bosta_physical_pickup", "=", True)], limit=1)
        self.assertTrue(real)
        so2, sh2, _o2 = self._setup("H2-X2")
        self.assertFalse(sh2._bosta_pickup_authorized(real))
        self.assertFalse(sh2.handover_pickings(self._out(so2), source_event=real))
