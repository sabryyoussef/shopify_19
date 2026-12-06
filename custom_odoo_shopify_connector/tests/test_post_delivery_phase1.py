# -*- coding: utf-8 -*-
"""Phase 1 foundation: delivery invoice, pre-delivery return guard, refund retry.

Synthetic orders only. Does not create izone.return.order and does not enable
odoo_restock.
"""
import json

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.fulfillment_service import ShopifyFulfillmentService
from ..services.order_import_service import OrderImportService
from ..services.refund_sync_service import RefundSyncService
from odoo.addons.izone_shipping_workflow.tests.bosta_trusted import trusted_bosta_ingest

from .shopify_fulfillment_test_support import set_go_live_cutoff, stamp_fulfillment


@tagged("post_install", "-at_install", "izone_shipping_phase1")
class TestPostDeliveryPhase1(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.use_transit", "True"
        )
        cls.env["ir.config_parameter"].sudo().set_param("shopify.auto_heal_workflow", "False")
        set_go_live_cutoff(cls.env)
        cls.company = cls.env.company
        cls.stock_location = cls.env.ref("stock.stock_location_stock")
        cls.customer_location = cls.env.ref("stock.stock_location_customers")
        cls.transit = cls.env.ref("izone_shipping_workflow.stock_location_courier_transit")
        cls.sales_journal = cls.env["account.journal"].create(
            {
                "name": "Phase1 Shopify Sales",
                "code": "ZPH1",
                "type": "sale",
                "company_id": cls.company.id,
            }
        )
        cls.cash_journal = cls.env["account.journal"].search(
            [("type", "=", "cash"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Phase1 Store",
                "shop_url": "https://phase1-cod.myshopify.com",
                "access_token": "dummy",
                "webhook_secret": "shh",
                "manage_orders_webhook": True,
                "active": True,
                "auto_create_product_if_not_found": True,
                "shopify_fulfillment_means_customer_delivery": False,
                "order_edit_sync_mode": "confirmed",
                "refund_sync_mode": "line_level",
                "refund_restock_mode": "credit_note_only",
            }
        )
        cls.delivery_product = cls.env["product.product"].create(
            {
                "name": "Phase1 Delivery",
                "type": "service",
                "list_price": 70.0,
                "invoice_policy": "order",
            }
        )
        cls.store.delivery_product_id = cls.delivery_product.id
        cls.workflow = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "Phase1 COD",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": True,
                "invoice_timing": "on_delivery",
                "require_payment_evidence": True,
                "sales_journal_id": cls.sales_journal.id,
            }
        )
        cls.store.sale_auto_workflow_id = cls.workflow.id
        gateway = cls.env["shopify.payment.gateway"].create(
            {
                "name": "Cash on Delivery (COD)",
                "instance_id": cls.store.id,
                "payment_code": "Cash on Delivery (COD)",
                "gateway_type": "cod",
                "odoo_journal_id": cls.cash_journal.id,
            }
        )
        cls.env["shopify.financial.status"].create(
            {
                "instance_id": cls.store.id,
                "payment_gateway_id": gateway.id,
                "shopify_financial_status": "pending",
                "workflow_id": cls.workflow.id,
                "active": True,
            }
        )
        cls.svc = OrderImportService(cls.env)
        cls.fs = ShopifyFulfillmentService(cls.env)
        cls.refunds = RefundSyncService(cls.env)
        cls._variant_of = {}
        cls._seq = 991000

    def _next(self):
        self._seq += 1
        return self._seq

    def _product(self, name):
        vid = self._next()
        product = self.env["product.product"].create(
            {
                "name": name,
                "type": "consu",
                "is_storable": True,
                "invoice_policy": "order",
                "list_price": 100.0,
                "default_code": "PH1-%s" % vid,
            }
        )
        self.env["shopify.variant.map"].create(
            {
                "store_id": self.store.id,
                "product_id": product.id,
                "shopify_product_id": str(vid * 10),
                "shopify_variant_id": str(vid),
            }
        )
        self._variant_of[product.id] = vid
        self.env["stock.quant"]._update_available_quantity(product, self.stock_location, 20)
        return product

    def _import_cod(self, product, qty=1):
        oid = self._next()
        line_id = self._next()
        payload = {
            "id": oid,
            "name": "#PH1-%s" % oid,
            "customer": {
                "id": oid,
                "email": "phase1-%s@example.invalid" % oid,
                "first_name": "Phase",
                "last_name": "One",
            },
            "financial_status": "pending",
            "payment_gateway_names": ["Cash on Delivery (COD)"],
            "taxes_included": False,
            "total_price": "%.2f" % (100.0 * qty + 70.0),
            "total_tax": "0.00",
            "total_discounts": "0.00",
            "updated_at": "2026-09-30T09:00:00Z",
            "line_items": [
                {
                    "id": line_id,
                    "variant_id": self._variant_of[product.id],
                    "sku": product.default_code,
                    "name": product.name,
                    "price": "100.00",
                    "quantity": qty,
                    "current_quantity": qty,
                    "total_discount": "0.00",
                    "taxable": False,
                    "tax_lines": [],
                }
            ],
            "shipping_lines": [{"title": "Standard", "price": "70.00"}],
            "transactions": [],
        }
        ok, err = self.svc.import_shopify_order(self.store, payload)
        self.assertTrue(ok, err)
        order = self.env["sale.order"].search([("shopify_order_id", "=", str(oid))], limit=1)
        self.assertEqual(order.state, "sale")
        return order

    def _product_line(self, order, product):
        return order.order_line.filtered(
            lambda line: line.product_id == product and not line.display_type
        )[:1]

    def _handover(self, order, product, qty=1):
        fid = self._next()
        return self.fs.handle_fulfillment(
            order,
            self.store,
            {
                "fulfillments": [
                    stamp_fulfillment(
                        {
                            "id": fid,
                            "location_id": 1,
                            "line_items": [
                                {
                                    "variant_id": self._variant_of[product.id],
                                    "sku": product.default_code,
                                    "quantity": qty,
                                }
                            ],
                        }
                    )
                ],
                "fulfillment_status": "fulfilled",
            },
        )

    def _courier_collect(self, order, key=None):
        """Physical handover requires authenticated Bosta pickup provenance (HIGH-2)."""
        shipment = self.env["izone.shipment"].for_order(order)
        trusted_bosta_ingest(shipment, key or "ph1-bosta-handover-%s" % order.id)

    def _posta(self, order, status, key):
        return self.env["posta.cod.event"].ingest_event(
            {
                "event_key": key,
                "shipment_status": status,
                "shopify_order_id": order.shopify_order_id,
                "order_name": order.name,
            }
        )

    def _posted_invoices(self, order):
        return order.invoice_ids.filtered(
            lambda move: move.move_type == "out_invoice" and move.state == "posted"
        )

    def _credit_notes(self, order):
        return self.env["account.move"].search(
            [
                ("move_type", "=", "out_refund"),
                ("invoice_origin", "=", order.name),
                ("state", "!=", "cancel"),
            ]
        )

    def _return_pickings(self, order):
        return order.picking_ids.filtered(
            lambda picking: picking.state != "cancel"
            and (
                picking.picking_type_code == "incoming"
                or picking.izone_return_leg
            )
        )

    def test_01_posta_delivered_posts_one_cod_invoice(self):
        product = self._product("PH1 Deliver")
        order = self._import_cod(product)
        handover = self._handover(order, product)
        self.assertFalse(handover.get("delivery_completed"))
        self.assertFalse(self._posted_invoices(order))
        self.assertFalse(self.svc._delivery_completed(order))

        event = self._posta(order, "delivered", "ph1-delivered-%s" % order.id)
        self.assertNotEqual(event.state, "failed")
        line = self._product_line(order, product)
        line.invalidate_recordset()
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)])
        self.assertTrue(shipment.customer_delivered)
        self.assertEqual(line.qty_delivered, 1.0)
        invoices = self._posted_invoices(order)
        self.assertEqual(len(invoices), 1)
        self.assertFalse(
            self.env["account.payment"].search([("partner_id", "=", order.partner_id.id)])
        )

    def test_02_repeated_delivered_does_not_duplicate_invoice(self):
        product = self._product("PH1 Replay")
        order = self._import_cod(product)
        self._handover(order, product)
        self._posta(order, "delivered", "ph1-replay-a-%s" % order.id)
        self._posta(order, "delivered", "ph1-replay-b-%s" % order.id)
        self._posta(order, "delivered", "ph1-replay-a-%s" % order.id)
        self.assertEqual(len(self._posted_invoices(order)), 1)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)])
        self.assertEqual(len(shipment.customer_picking_ids), 1)

    def test_03_handover_does_not_create_invoice(self):
        product = self._product("PH1 Handover")
        order = self._import_cod(product)
        self._handover(order, product)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)])
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertFalse(shipment.customer_delivered)
        self.assertFalse(self.svc.trigger_invoice_on_delivery(order, self.store))
        self.assertFalse(self._posted_invoices(order))
        self.assertFalse(order.invoice_ids.filtered(lambda move: move.state != "cancel"))

    def test_04_refused_and_unreachable_do_not_invoice(self):
        refused_product = self._product("PH1 Refused")
        refused = self._import_cod(refused_product)
        self._handover(refused, refused_product)
        self._courier_collect(refused, "ph1-courier-refused-%s" % refused.id)
        self._posta(refused, "refused", "ph1-refused-%s" % refused.id)
        refused_shipment = self.env["izone.shipment"].search(
            [("sale_order_id", "=", refused.id)]
        )
        self.assertTrue(refused_shipment.returned_to_stock)
        self.assertFalse(refused_shipment.customer_delivered)
        self.assertFalse(self._posted_invoices(refused))

        unreachable_product = self._product("PH1 Unreachable")
        unreachable = self._import_cod(unreachable_product)
        self._handover(unreachable, unreachable_product)
        self._courier_collect(unreachable, "ph1-courier-unreach-%s" % unreachable.id)
        self._posta(unreachable, "unreachable", "ph1-unreach-%s" % unreachable.id)
        unreachable_shipment = self.env["izone.shipment"].search(
            [("sale_order_id", "=", unreachable.id)]
        )
        self.assertEqual(unreachable_shipment.lifecycle_state, "unreachable")
        self.assertFalse(unreachable_shipment.returned_to_stock)
        self.assertFalse(self._posted_invoices(unreachable))

    def test_05_pre_delivery_returned_still_uses_current_return_path(self):
        product = self._product("PH1 PreReturn")
        order = self._import_cod(product)
        self._handover(order, product)
        self._courier_collect(order, "ph1-courier-pre-%s" % order.id)
        self._posta(order, "returned", "ph1-pre-return-%s" % order.id)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)])
        line = self._product_line(order, product)
        line.invalidate_recordset()
        self.assertTrue(shipment.returned_to_stock)
        self.assertFalse(shipment.customer_delivered)
        self.assertEqual(line.qty_delivered, 0.0)
        self.assertEqual(shipment.lifecycle_state, "returned_to_stock")
        self.assertTrue(shipment.return_picking_ids.filtered(lambda picking: picking.state == "done"))
        self.assertFalse(self._posted_invoices(order))

    def test_06_customer_delivered_blocks_return_transit_to_stock(self):
        product = self._product("PH1 Guard")
        order = self._import_cod(product)
        self._handover(order, product)
        self._posta(order, "delivered", "ph1-guard-%s" % order.id)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)])
        pickings_before = set(order.picking_ids.ids)
        customer_qty = self._product_line(order, product).qty_delivered

        returned = shipment.return_transit_to_stock()
        self.assertFalse(returned)
        shipment.apply_carrier_status(
            order, "returned", carrier="posta", event_key="ph1-guard-returned-%s" % order.id
        )
        shipment.apply_carrier_status(
            order, "returning", carrier="posta", event_key="ph1-guard-returning-%s" % order.id
        )
        reversal = shipment.handle_fulfillment_reversal(order, [1])

        shipment.invalidate_recordset()
        order.invalidate_recordset()
        self.assertEqual(reversal.get("mode"), "customer_return_required")
        self.assertTrue(shipment.customer_delivered)
        self.assertFalse(shipment.returned_to_stock)
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        self.assertEqual(self._product_line(order, product).qty_delivered, customer_qty)
        self.assertFalse(set(order.picking_ids.ids) - pickings_before)

    def test_07_refund_before_invoice_stays_pending(self):
        product = self._product("PH1 Pending")
        order = self._import_cod(product)
        self._handover(order, product)
        line = self._product_line(order, product)
        payload = {
            "id": 77001,
            "refund_line_items": [
                {
                    "line_item_id": line.shopify_line_item_id,
                    "quantity": 1,
                    "subtotal": 100.0,
                    "restock_type": "no_restock",
                }
            ],
            "note": "before invoice",
        }
        credit = self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.assertFalse(credit)
        pending = json.loads(order.shopify_pending_refund_payloads or "{}")
        self.assertIn("77001", pending)
        self.assertEqual(pending["77001"]["id"], 77001)
        self.assertFalse(json.loads(order.shopify_refund_terminal_ids or "[]"))
        self.assertFalse(self._credit_notes(order))
        self.assertFalse(self._return_pickings(order))
        self.assertFalse(self._posted_invoices(order))

    def test_08_pending_refund_becomes_one_credit_note_after_invoice(self):
        product = self._product("PH1 Retry")
        order = self._import_cod(product)
        self._handover(order, product)
        line = self._product_line(order, product)
        payload = {
            "id": 77002,
            "refund_line_items": [
                {
                    "line_item_id": line.shopify_line_item_id,
                    "quantity": 1,
                    "subtotal": 100.0,
                    "restock_type": "no_restock",
                }
            ],
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.assertFalse(self._credit_notes(order))

        self._posta(order, "delivered", "ph1-refund-deliver-%s" % order.id)
        # Phase 2: a delivered order keeps the refund as a return request.
        # The credit note waits for warehouse receipt.
        returns = self.env["izone.return.order"].search([("shopify_refund_id", "=", "77002")])
        self.assertEqual(len(returns), 1)
        self.assertEqual(returns.state, "requested")
        self.assertFalse(self._credit_notes(order))
        self.assertEqual(len(self._posted_invoices(order)), 1)
        self.assertFalse(json.loads(order.shopify_pending_refund_payloads or "{}"))
        self.assertEqual(self._product_line(order, product).qty_delivered, 1.0)
        self.refunds.process_pending_refunds(self.store, order)
        self.assertEqual(len(self.env["izone.return.order"].search([("shopify_refund_id", "=", "77002")])), 1)
        self.assertFalse(self._credit_notes(order))

    def test_09_duplicate_refund_webhook_is_idempotent(self):
        product = self._product("PH1 DupRefund")
        order = self._import_cod(product)
        self._handover(order, product)
        line = self._product_line(order, product)
        payload = {
            "id": 77003,
            "refund_line_items": [
                {
                    "line_item_id": line.shopify_line_item_id,
                    "quantity": 1,
                    "subtotal": 100.0,
                    "restock_type": "no_restock",
                }
            ],
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self._posta(order, "delivered", "ph1-dup-deliver-%s" % order.id)
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        returns = self.env["izone.return.order"].search([("shopify_refund_id", "=", "77003")])
        self.assertEqual(len(returns), 1)
        self.assertEqual(sum(returns.line_ids.mapped("qty_requested")), 1.0)
        self.assertFalse(self._credit_notes(order))
        self.assertEqual(
            self.env["account.move"].search_count([("shopify_refund_id", "=", "77003")]),
            0,
        )

    def test_10_credit_note_only_creates_no_return_picking(self):
        self.assertEqual(self.store.refund_restock_mode, "credit_note_only")
        product = self._product("PH1 NoRestock")
        order = self._import_cod(product)
        self._handover(order, product)
        line = self._product_line(order, product)
        payload = {
            "id": 77004,
            "refund_line_items": [
                {
                    "line_item_id": line.shopify_line_item_id,
                    "quantity": 1,
                    "subtotal": 100.0,
                    "restock_type": "return",
                }
            ],
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self._posta(order, "delivered", "ph1-norest-deliver-%s" % order.id)
        returns = self.env["izone.return.order"].search([("shopify_refund_id", "=", "77004")])
        self.assertEqual(len(returns), 1)
        self.assertFalse(self._credit_notes(order))
        self.assertFalse(self._return_pickings(order))
        self.assertFalse(returns.picking_ids)
        self.assertEqual(self._product_line(order, product).qty_delivered, 1.0)
        self.assertEqual(self.store.refund_restock_mode, "credit_note_only")
