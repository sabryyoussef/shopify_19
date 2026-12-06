# -*- coding: utf-8 -*-
from unittest.mock import patch

from odoo.exceptions import UserError
from odoo.tests import HttpCase, TransactionCase, tagged

from odoo.addons.izone_shipping_workflow.services import bosta_api_client, bosta_outbox_durable, webhook_security


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3StockMonotonic(TransactionCase):
    def test_delivered_after_return_does_not_deliver(self):
        product = self.env["product.product"].create(
            {"name": "WP3 T1 Product", "type": "consu", "is_storable": True}
        )
        warehouse = self.env["stock.warehouse"].search([], limit=1)
        partner = self.env["res.partner"].create({"name": "WP3 T1 Customer"})
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].for_order(order)
        shipment.write(
            {
                "lifecycle_state": "returned_to_stock",
                "returned_to_stock": True,
                "customer_delivered": False,
            }
        )
        before_pickings = len(shipment.customer_picking_ids)
        self.env["izone.shipment"].ingest_event(
            "wp3:t1:delivered-after-return",
            "bosta",
            "delivered",
            "delivered_to_customer",
            order=order,
            shipment=shipment,
        )
        event = self.env["izone.shipment.event"].search(
            [("event_key", "=", "wp3:t1:delivered-after-return")], limit=1
        )
        self.assertEqual(event.state, "skipped")
        self.assertEqual(len(shipment.customer_picking_ids), before_pickings)
        self.assertFalse(shipment.customer_delivered)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3WebhookAuth(TransactionCase):
    def _set_company_webhook_secret(self, company, secret):
        param = webhook_security.outbound_webhook_secret_param(company.id)
        self.env["ir.config_parameter"].sudo().set_param(param, secret)

    def test_outbound_webhook_unauthorized(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        self._set_company_webhook_secret(self.env.company, "expected-secret")
        error, applied, _detail = Outbound.accept_bosta_outbound_webhook(
            {"type": "SEND", "state": 45},
            "wrong-secret",
            None,
        )
        self.assertEqual(error, "unauthorized")
        self.assertFalse(applied)

    def test_outbound_webhook_company_from_secret_not_header(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        self._set_company_webhook_secret(self.env.company, "expected-secret")
        error, applied, _detail = Outbound.accept_bosta_outbound_webhook(
            {"type": "SEND", "state": 45},
            "expected-secret",
            None,
        )
        self.assertNotEqual(error, "unauthorized")
        self.assertEqual(error, "unmapped")
        self.assertFalse(applied)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3MultiCompanyRouting(TransactionCase):
    def test_webhook_cross_company_header_impersonation_blocked(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        company_a = self.env.company
        company_b = self.env["res.company"].create({"name": "WP3 Company B"})
        param_a = webhook_security.outbound_webhook_secret_param(company_a.id)
        self.env["ir.config_parameter"].sudo().set_param(param_a, "secret-a")
        error, applied, _detail = Outbound.accept_bosta_outbound_webhook(
            {"type": "SEND", "state": 45},
            "secret-a",
            company_b.id,
        )
        self.assertEqual(error, "company_mismatch")
        self.assertFalse(applied)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3Reconciliation(TransactionCase):
    def test_direct_create_disabled_by_default(self):
        Outbound = self.env["izone.bosta.outbound.shipment"]
        self.assertFalse(Outbound._outbound_create_enabled())
        product = self.env["product.product"].create({"name": "WP3 T1 P2", "type": "consu"})
        partner = self.env["res.partner"].create({"name": "WP3 T2"})
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].for_order(order)
        mapping = Outbound.create_for_shipment(shipment)
        with self.assertRaises(UserError):
            mapping.action_create_on_carrier()


@tagged("post_install", "-at_install", "wp3_qualification", "wp3_webhook_http")
class TestWp3OutboundWebhookHttp(HttpCase):
    def test_http_unauthorized_returns_401(self):
        response = self.url_open(
            "/izone/bosta/webhook/outbound",
            data=b"{}",
            headers={"Content-Type": "application/json"},
        )
        self.assertEqual(response.status_code, 401)
        self.assertIn(b"unauthorized", response.content)

    def test_http_authenticated_without_company_header(self):
        param = webhook_security.outbound_webhook_secret_param(self.env.company.id)
        self.env["ir.config_parameter"].sudo().set_param(param, "t1-secret")
        response = self.url_open(
            "/izone/bosta/webhook/outbound",
            data=b'{"type":"SEND","state":45}',
            headers={
                "Content-Type": "application/json",
                "X-Bosta-Secret": "t1-secret",
            },
        )
        self.assertEqual(response.status_code, 422)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3CrpCompatibility(TransactionCase):
    def test_crp_payload_not_outbound_send(self):
        from odoo.addons.izone_shipping_workflow.services import bosta_outbound_contract as contract

        self.assertFalse(contract.payload_is_outbound_send(25, "Customer Return Pickup"))

    def test_crp_webhook_rejected_by_outbound_ingest(self):
        ReturnOrder = self.env["izone.return.order"]
        payload = {"type": "CUSTOMER_RETURN_PICKUP", "state": 10}
        self.assertTrue(ReturnOrder._payload_is_customer_return_pickup(payload))
        Outbound = self.env["izone.bosta.outbound.shipment"]
        ok, message = Outbound.ingest_outbound_webhook(payload)
        self.assertFalse(ok)
        self.assertIn("Customer Return Pickup", message)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3ShopifyFulfilledReady(TransactionCase):
    def test_fulfilled_sets_ready_for_bosta_pickup_not_delivered(self):
        product = self.env["product.product"].create({"name": "WP3 F3 Product", "type": "consu"})
        partner = self.env["res.partner"].create({"name": "WP3 F3 Customer"})
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].on_shopify_marked_fulfilled_ready_for_bosta(order)
        self.assertTrue(shipment)
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertFalse(shipment.customer_delivered)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3DurableIdempotency(TransactionCase):
    def test_lost_response_rollback_retry_no_second_delivery(self):
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param("izone_shipping_workflow.bosta_outbound_create_enabled", "True")
        product = self.env["product.product"].create(
            {"name": "WP3 F3 Idem", "type": "consu", "is_storable": True}
        )
        partner = self.env["res.partner"].create(
            {
                "name": "WP3 Idem Customer",
                "phone": "01099998888",
                "street": "100 Test Street",
                "bosta_city": "Cairo",
                "bosta_district_id": "dist-test",
            }
        )
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "partner_shipping_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].for_order(order)
        Outbound = self.env["izone.bosta.outbound.shipment"]
        mock_client = bosta_api_client.MockBostaApiClient()
        path = "odoo.addons.izone_shipping_workflow.models.izone_bosta_outbound.IzoneBostaOutboundShipment._api_client"

        with patch(path, return_value=mock_client):
            mapping = Outbound.create_for_shipment(shipment)
            global_ref = mapping.global_reconciliation_ref
            mock_client.drop_response_next = True
            tracking1 = mapping.action_create_on_carrier()
            self.assertTrue(tracking1)
            self.assertEqual(mock_client._create_count, 1)

            mapping.unlink()

            mapping2 = Outbound.create_for_shipment(shipment)
            self.assertEqual(mapping2.global_reconciliation_ref, global_ref)
            tracking2 = mapping2.action_create_on_carrier()
            self.assertEqual(tracking2, tracking1)
            self.assertEqual(mock_client._create_count, 1)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3DelayedSearchVisibility(TransactionCase):
    def test_locked_outbox_waits_for_delayed_search(self):
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param("izone_shipping_workflow.bosta_outbound_create_enabled", "True")
        partner = self.env["res.partner"].create(
            {
                "name": "WP3 F4 Delay",
                "phone": "01088887777",
                "street": "200 Delay Street",
                "bosta_city": "Cairo",
                "bosta_district_id": "dist-maadi",
            }
        )
        product = self.env["product.product"].create({"name": "WP3 F4 P", "type": "consu"})
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "partner_shipping_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].for_order(order)
        Outbound = self.env["izone.bosta.outbound.shipment"]
        mock_client = bosta_api_client.MockBostaApiClient()
        path = "odoo.addons.izone_shipping_workflow.models.izone_bosta_outbound.IzoneBostaOutboundShipment._api_client"
        with patch(path, return_value=mock_client):
            mapping = Outbound.create_for_shipment(shipment)
            global_ref = mapping.global_reconciliation_ref
            mock_client.drop_response_next = True
            mock_client.hide_search_for_reference(global_ref, empty_responses=1)
            with self.assertRaises(UserError):
                mapping.action_create_on_carrier()
            self.assertEqual(mock_client._create_count, 1)
            tracking = mapping.action_create_on_carrier()
            self.assertTrue(tracking)
            self.assertEqual(mock_client._create_count, 1)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3OutboxConcurrentIdentity(TransactionCase):
    def test_two_independent_cursors_allocate_same_identity(self):
        registry = self.env.registry
        company_id = self.env.company.id
        key = "wp3:f5:concurrent:%s" % company_id
        ref_a = bosta_outbox_durable.allocate_identity(registry, company_id, key)
        ref_b = bosta_outbox_durable.allocate_identity(registry, company_id, key)
        self.assertEqual(ref_a, ref_b)
        snap = bosta_outbox_durable.read_outbox_snapshot(registry, company_id, key, ref_a)
        self.assertTrue(snap)
        self.assertEqual(snap["global_reconciliation_ref"], ref_a)


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3OutboxProductionPath(TransactionCase):
    def test_isolated_outbox_does_not_reference_uncommitted_outbound(self):
        product = self.env["product.product"].create({"name": "WP3 F5 Outbox", "type": "consu"})
        partner = self.env["res.partner"].create(
            {
                "name": "WP3 F5 Partner",
                "phone": "01077776666",
                "street": "300 Isolation Road",
                "bosta_city": "Giza",
                "bosta_city_id": "city-giza-1",
                "bosta_district": "Dokki",
            }
        )
        order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "partner_shipping_id": partner.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        order.action_confirm()
        shipment = self.env["izone.shipment"].for_order(order)
        mapping = self.env["izone.bosta.outbound.shipment"].create_for_shipment(shipment)
        snap = bosta_outbox_durable.read_outbox_snapshot(
            self.env.registry,
            mapping.company_id.id,
            mapping.reconciliation_key,
            mapping.global_reconciliation_ref,
        )
        self.assertTrue(snap)
        self.assertFalse(snap["outbound_id"])


@tagged("post_install", "-at_install", "wp3_qualification")
class TestWp3OutboxCompanyRules(TransactionCase):
    def test_outbox_not_visible_across_companies(self):
        company_b = self.env["res.company"].create({"name": "WP3 Outbox Co B"})
        Outbox = self.env["izone.bosta.outbound.outbox"]
        ref = Outbox.allocate_identity(self.env.company.id, "wp3:cross:company:key")
        row = Outbox.sudo().search([("global_reconciliation_ref", "=", ref)], limit=1)
        user_b = self.env["res.users"].create(
            {
                "name": "WP3 Outbox User B",
                "login": "wp3_outbox_user_b_%s" % company_b.id,
                "company_id": company_b.id,
                "company_ids": [(6, 0, [company_b.id])],
                "group_ids": [(6, 0, [self.env.ref("stock.group_stock_user").id])],
            }
        )
        # During a same-process ``--init`` qualification run, the global-rule
        # cache can predate this module's data load.  Clear it exactly as the
        # Odoo access-rule test suite does before asserting the installed rule.
        self.env.registry.clear_cache()
        # Force a SQL search from a non-sudo, company-B-only environment.
        # ``read`` is unsuitable here because values cached by the preceding
        # sudo lookup are shared across environments during same-process
        # module installation.
        visible = Outbox.with_user(user_b).with_context(
            allowed_company_ids=[company_b.id]
        ).search([("id", "=", row.id)])
        self.assertFalse(visible)
