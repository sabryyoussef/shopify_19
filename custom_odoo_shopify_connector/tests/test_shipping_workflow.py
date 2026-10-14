# -*- coding: utf-8 -*-
"""iZone shipping workflow (Courier/Transit) integration tests — Training only."""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.fulfillment_service import ShopifyFulfillmentService
from ..services.order_import_service import OrderImportService
from ..services.order_service import OrderService
from ..services.order_update_service import OrderUpdateService

from odoo.addons.izone_shipping_workflow.tests.bosta_trusted import trusted_bosta_ingest

from .shopify_fulfillment_test_support import set_go_live_cutoff, stamp_fulfillment


@tagged("post_install", "-at_install", "izone_shipping_workflow")
class TestIzoneShippingWorkflow(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.use_transit", "True"
        )
        cls.env["ir.config_parameter"].sudo().set_param("shopify.auto_heal_workflow", "False")
        set_go_live_cutoff(cls.env)
        cls.env.company.write(
            {
                "stock_confirmation_type": "sms",
                "stock_text_confirmation": True,
                "has_received_warning_stock_sms": False,
            }
        )
        cls.stock_location = cls.env.ref("stock.stock_location_stock")
        cls.transit = cls.env.ref("izone_shipping_workflow.stock_location_courier_transit")

        cls.store = cls.env["shopify.store"].create(
            {
                "name": "SWF Store",
                "shop_url": "https://swf.myshopify.com",
                "access_token": "dummy",
                "webhook_secret": "shh",
                "manage_orders_webhook": True,
                "active": True,
                "auto_create_product_if_not_found": True,
                "shopify_fulfillment_means_customer_delivery": False,
                "order_edit_sync_mode": "confirmed",
            }
        )
        cls.delivery_product = cls.env["product.product"].create(
            {
                "name": "SWF Delivery",
                "type": "service",
                "list_price": 70.0,
            }
        )
        cls.store.delivery_product_id = cls.delivery_product.id

        wf = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "SWF Confirm",
                "confirm_quotation": True,
                "create_invoice": False,
            }
        )
        cls.store.sale_auto_workflow_id = wf.id
        gw = cls.env["shopify.payment.gateway"].create(
            {
                "name": "COD SWF",
                "instance_id": cls.store.id,
                "payment_code": "cash_on_delivery",
                "gateway_type": "cod",
            }
        )
        cls.env["shopify.financial.status"].create(
            {
                "instance_id": cls.store.id,
                "payment_gateway_id": gw.id,
                "shopify_financial_status": "pending",
                "workflow_id": wf.id,
                "active": True,
            }
        )

        cls.svc = OrderImportService(cls.env)
        cls.fs = ShopifyFulfillmentService(cls.env)
        cls.upd = OrderUpdateService(cls.env, import_service=cls.svc)
        cls._variant_of = {}

    @classmethod
    def _product(cls, name, sku, vid):
        p = cls.env["product.product"].create(
            {
                "name": name,
                "type": "consu",
                "is_storable": True,
                "list_price": 100.0,
                "default_code": sku,
            }
        )
        cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": p.id,
                "shopify_product_id": str(vid * 10),
                "shopify_variant_id": str(vid),
            }
        )
        cls._variant_of[p.id] = vid
        return p

    def _vid(self, product):
        return self._variant_of[product.id]

    def _stock(self, product, qty=10):
        self.env["stock.quant"]._update_available_quantity(product, self.stock_location, qty)

    def _import_cod_order(self, oid, product, qty=1, shipping=70.0, line_id=990001):
        self._stock(product, 50)
        payload = {
            "id": oid,
            "name": "#%s" % oid,
            "customer": {"id": 1, "email": "swf@test.com", "first_name": "S", "last_name": "W"},
            "financial_status": "pending",
            "payment_gateway_names": ["Cash on Delivery"],
            "taxes_included": False,
            "total_price": "%.2f" % (100.0 * qty + shipping),
            "total_tax": "0.00",
            "total_discounts": "0.00",
            "updated_at": "2026-09-29T12:00:00Z",
            "line_items": [
                {
                    "id": line_id,
                    "variant_id": self._vid(product),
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
            "shipping_lines": [{"title": "Standard", "price": "%.2f" % shipping}],
            "transactions": [],
        }
        ok, err = self.svc.import_shopify_order(self.store, payload)
        self.assertTrue(ok, err)
        return self.env["sale.order"].search([("shopify_order_id", "=", str(oid))], limit=1)

    def _fulfill(self, order, product, qty=1, fid=6001):
        payload = {
            "fulfillments": [
                stamp_fulfillment(
                    {
                        "id": fid,
                        "location_id": 1,
                        "line_items": [
                            {
                                "variant_id": self._vid(product),
                                "sku": product.default_code,
                                "quantity": qty,
                            }
                        ],
                    }
                )
            ],
            "fulfillment_status": "fulfilled",
        }
        return self.fs.handle_fulfillment(order, self.store, payload)

    def _bosta_handover(self, order, key=None):
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment)
        key = key or "test:bosta:handover:%s" % shipment.id
        return trusted_bosta_ingest(shipment, key)

    def _product_line(self, order, product):
        return order.order_line.filtered(
            lambda l: l.product_id == product and not l.display_type
        )[:1]

    def _shipping_amount(self, order):
        lines = order.order_line.filtered(
            lambda l: l.is_delivery or l.product_id == self.delivery_product
        )
        if lines:
            return sum(lines.mapped("price_unit"))
        return float(order.shopify_order_total or 0.0)

    def test_01_shopify_fulfill_moves_to_transit_qty_delivered_zero(self):
        product = self._product("SWF-A", "SWF-A", 9101)
        order = self._import_cod_order("swf01", product)
        line = self._product_line(order, product)
        self._fulfill(order, product)
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 0.0)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment)
        self.assertEqual(shipment.lifecycle_state, "ready_for_bosta_pickup")
        self.assertFalse(order.picking_ids.filtered(lambda p: p.state == "done"))

    def test_02_courier_delivered_increases_qty_delivered(self):
        product = self._product("SWF-B", "SWF-B", 9102)
        order = self._import_cod_order("swf02", product)
        line = self._product_line(order, product)
        self._fulfill(order, product)
        self._bosta_handover(order, key="swf02-handover")
        Shipment = self.env["izone.shipment"]
        Shipment.on_shopify_shipment_status(order, "delivered")
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 1.0)
        shipment = Shipment.search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment.customer_delivered)

    def test_03_refused_return_transit_to_wh(self):
        product = self._product("SWF-C", "SWF-C", 9103)
        order = self._import_cod_order("swf03", product)
        line = self._product_line(order, product)
        self._fulfill(order, product)
        self._bosta_handover(order, key="swf03-handover")
        Shipment = self.env["izone.shipment"]
        Shipment.apply_carrier_status(
            order, "refused", carrier="posta", event_key="test:refused:swf03"
        )
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 0.0)
        shipment = Shipment.search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment.returned_to_stock)

    def test_04_unreachable_does_not_return_prematurely(self):
        product = self._product("SWF-D", "SWF-D", 9104)
        order = self._import_cod_order("swf04", product)
        self._fulfill(order, product)
        Shipment = self.env["izone.shipment"]
        Shipment.apply_carrier_status(
            order, "unreachable", carrier="posta", event_key="test:unreachable:swf04"
        )
        shipment = Shipment.search([("sale_order_id", "=", order.id)], limit=1)
        self.assertEqual(shipment.lifecycle_state, "unreachable")
        self.assertFalse(shipment.returned_to_stock)

    def test_05_duplicate_delivered_webhook_idempotent(self):
        product = self._product("SWF-E", "SWF-E", 9105)
        order = self._import_cod_order("swf05", product)
        line = self._product_line(order, product)
        self._fulfill(order, product)
        self._bosta_handover(order, key="swf05-handover")
        Shipment = self.env["izone.shipment"]
        key = "shopify:shipment_status:%s:delivered" % order.id
        Shipment.ingest_event(key, "shopify", "delivered", "delivered_to_customer", order=order)
        Shipment.ingest_event(key, "shopify", "delivered", "delivered_to_customer", order=order)
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 1.0)
        self.assertEqual(
            self.env["izone.shipment.event"].search_count([("event_key", "=", key)]), 1
        )

    def test_06_shopify_qty_zero_after_return_no_illegal_write(self):
        product = self._product("SWF-F", "SWF-F", 9106)
        order = self._import_cod_order("swf06", product, line_id=990006)
        line = self._product_line(order, product)
        self._fulfill(order, product)
        self._bosta_handover(order, key="swf06-handover")
        self.env["izone.shipment"].apply_carrier_status(
            order, "returned", carrier="posta", event_key="test:rts:swf06"
        )
        payload = {
            "id": order.shopify_order_id,
            "updated_at": "2026-09-29T13:00:00Z",
            "financial_status": "pending",
            "payment_gateway_names": ["Cash on Delivery"],
            "total_price": "70.00",
            "line_items": [
                {
                    "id": 990006,
                    "variant_id": self._vid(product),
                    "sku": product.default_code,
                    "price": "0.00",
                    "quantity": 0,
                    "current_quantity": 0,
                    "total_discount": "0.00",
                }
            ],
            "shipping_lines": [{"title": "Standard", "price": "70.00"}],
            "fulfillments": [],
            "fulfillment_status": "unfulfilled",
        }
        self.upd.update_order_from_payload(order, payload, self.store)
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 0.0)
        self.assertEqual(line.product_uom_qty, 0.0)
        self.assertAlmostEqual(self._shipping_amount(order), 70.0, places=2)

    def test_07_order_22829_training_repro(self):
        """Training equivalent of production order 22829# failure mode."""
        product = self._product("SWF-22829", "SWF-22829", 922829)
        order = self._import_cod_order("22829train", product, shipping=70.0, line_id=22829001)
        line = self._product_line(order, product)
        self.assertEqual(line.product_uom_qty, 1.0)

        self._fulfill(order, product, fid=22829001)
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 0.0)
        self._bosta_handover(order, key="swf22829-handover")

        self.env["izone.shipment"].apply_carrier_status(
            order,
            "returned",
            carrier="posta",
            event_key="test:22829:return",
            tracking_ref="TRK-22829",
        )
        line.invalidate_recordset()
        self.assertEqual(line.qty_delivered, 0.0)

        payload = {
            "id": order.shopify_order_id,
            "updated_at": "2026-09-29T14:00:00Z",
            "financial_status": "pending",
            "payment_gateway_names": ["Cash on Delivery"],
            "total_price": "70.00",
            "line_items": [
                {
                    "id": 22829001,
                    "variant_id": self._vid(product),
                    "sku": product.default_code,
                    "price": "0.00",
                    "quantity": 0,
                    "current_quantity": 0,
                    "total_discount": "0.00",
                }
            ],
            "shipping_lines": [{"title": "Standard", "price": "70.00"}],
            "fulfillments": [],
            "fulfillment_status": "unfulfilled",
        }
        self.upd.update_order_from_payload(order, payload, self.store)
        line.invalidate_recordset()
        self.assertEqual(line.product_uom_qty, 0.0)
        self.assertEqual(line.qty_delivered, 0.0)
        self.assertAlmostEqual(self._shipping_amount(order), 70.0, places=2)

    def test_08_fulfillment_reversal_before_customer_delivery(self):
        product = self._product("SWF-G", "SWF-G", 9107)
        order = self._import_cod_order("swf08", product)
        self._fulfill(order, product, fid=8081)
        payload = {
            "fulfillments": [{"id": 8081, "status": "cancelled", "line_items": []}],
            "fulfillment_status": "unfulfilled",
        }
        res = self.fs.handle_fulfillment(order, self.store, payload)
        self.assertTrue(res.get("reversal"))
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment.returned_to_stock or shipment.lifecycle_state == "returned_to_stock")
