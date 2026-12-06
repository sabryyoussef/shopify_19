# -*- coding: utf-8 -*-
"""Post-delivery return workflow. Synthetic orders only."""
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.fulfillment_service import ShopifyFulfillmentService
from ..services.order_import_service import OrderImportService
from ..services.refund_sync_service import RefundSyncService
from odoo.addons.izone_shipping_workflow.tests.bosta_trusted import trusted_bosta_ingest

from .shopify_fulfillment_test_support import set_go_live_cutoff, stamp_fulfillment


@tagged("post_install", "-at_install", "izone_shipping_phase2")
class TestPostDeliveryPhase2(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        cls.env["ir.config_parameter"].sudo().set_param("shopify.auto_heal_workflow", "False")
        set_go_live_cutoff(cls.env)
        cls.company = cls.env.company
        cls.stock_location = cls.env.ref("stock.stock_location_stock")
        cls.customer_location = cls.env.ref("stock.stock_location_customers")
        cls.sales_journal = cls.env["account.journal"].create(
            {
                "name": "Phase2 Shopify Sales",
                "code": "ZPH2",
                "type": "sale",
                "company_id": cls.company.id,
            }
        )
        cls.cash_journal = cls.env["account.journal"].search(
            [("type", "=", "cash"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Phase2 Store",
                "shop_url": "https://phase2-cod.myshopify.com",
                "access_token": "dummy",
                "webhook_secret": "shh",
                "manage_orders_webhook": True,
                "active": True,
                "auto_create_product_if_not_found": True,
                "shopify_fulfillment_means_customer_delivery": False,
                "refund_sync_mode": "line_level",
                "refund_restock_mode": "credit_note_only",
            }
        )
        cls.delivery_product = cls.env["product.product"].create(
            {"name": "Phase2 Delivery", "type": "service", "list_price": 70.0, "invoice_policy": "order"}
        )
        cls.store.delivery_product_id = cls.delivery_product.id
        workflow = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "Phase2 COD",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": True,
                "invoice_timing": "on_delivery",
                "require_payment_evidence": True,
                "sales_journal_id": cls.sales_journal.id,
            }
        )
        cls.store.sale_auto_workflow_id = workflow.id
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
                "workflow_id": workflow.id,
                "active": True,
            }
        )
        cls.svc = OrderImportService(cls.env)
        cls.fs = ShopifyFulfillmentService(cls.env)
        cls.refunds = RefundSyncService(cls.env)
        cls._seq = 992000

    def _next(self):
        self._seq += 1
        return self._seq

    def _product(self, name, price=100.0):
        vid = self._next()
        product = self.env["product.product"].create(
            {
                "name": name,
                "type": "consu",
                "is_storable": True,
                "invoice_policy": "order",
                "list_price": price,
                "default_code": "PH2-%s" % vid,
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
        if not hasattr(self, "_variants"):
            self._variants = {}
        self._variants[product.id] = vid
        self.env["stock.quant"]._update_available_quantity(product, self.stock_location, 30)
        return product

    def _import_lines(self, products_qty, shipping=70.0):
        oid = self._next()
        line_items = []
        total = shipping
        for product, qty, price in products_qty:
            line_id = self._next()
            total += price * qty
            line_items.append(
                {
                    "id": line_id,
                    "variant_id": self._variants[product.id],
                    "sku": product.default_code,
                    "name": product.name,
                    "price": "%.2f" % price,
                    "quantity": qty,
                    "current_quantity": qty,
                    "total_discount": "0.00",
                    "taxable": False,
                    "tax_lines": [],
                }
            )
        payload = {
            "id": oid,
            "name": "#PH2-%s" % oid,
            "customer": {
                "id": oid,
                "email": "phase2-%s@example.invalid" % oid,
                "first_name": "Phase",
                "last_name": "Two",
            },
            "financial_status": "pending",
            "payment_gateway_names": ["Cash on Delivery (COD)"],
            "taxes_included": False,
            "total_price": "%.2f" % total,
            "total_tax": "0.00",
            "total_discounts": "0.00",
            "updated_at": "2026-09-30T11:00:00Z",
            "line_items": line_items,
            "shipping_lines": [{"title": "Standard", "price": "%.2f" % shipping}],
            "transactions": [],
        }
        ok, err = self.svc.import_shopify_order(self.store, payload)
        self.assertTrue(ok, err)
        return self.env["sale.order"].search([("shopify_order_id", "=", str(oid))], limit=1)

    def _line(self, order, product):
        return order.order_line.filtered(lambda line: line.product_id == product and not line.display_type)[:1]

    def _handover(self, order):
        groups = []
        for line in order.order_line.filtered(lambda item: not item.display_type and item.product_id.type == "consu"):
            groups.append(
                {
                    "variant_id": self._variants[line.product_id.id],
                    "sku": line.product_id.default_code,
                    "quantity": line.product_uom_qty,
                }
            )
        return self.fs.handle_fulfillment(
            order,
            self.store,
            {
                "fulfillments": [
                    stamp_fulfillment(
                        {"id": self._next(), "location_id": 1, "line_items": groups}
                    )
                ],
                "fulfillment_status": "fulfilled",
            },
        )

    def _courier_collect(self, order, key=None):
        shipment = self.env["izone.shipment"].for_order(order)
        trusted_bosta_ingest(shipment, key or "ph2-bosta-handover-%s" % order.id)

    def _deliver(self, products_qty):
        order = self._import_lines(products_qty)
        self._handover(order)
        self.env["posta.cod.event"].ingest_event(
            {
                "event_key": "ph2-deliver-%s" % order.id,
                "shipment_status": "delivered",
                "shopify_order_id": order.shopify_order_id,
                "order_name": order.name,
            }
        )
        order.invalidate_recordset()
        return order

    def _refund(self, order, product_qty, refund_id=None, shipping=0.0):
        refund_id = refund_id or self._next()
        items = []
        for product, qty in product_qty:
            line = self._line(order, product)
            items.append(
                {
                    "line_item_id": line.shopify_line_item_id,
                    "quantity": qty,
                    "subtotal": line.price_unit * qty,
                    "restock_type": "no_restock",
                }
            )
        payload = {"id": refund_id, "refund_line_items": items}
        if shipping:
            payload["shipping"] = {"amount": shipping}
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        return self.env["izone.return.order"].search([("shopify_refund_id", "=", str(refund_id))], limit=1)

    def _qty(self, product, location):
        quants = self.env["stock.quant"].search(
            [("product_id", "=", product.id), ("location_id", "=", location.id)]
        )
        return sum(quants.mapped("quantity"))

    def _transit(self, order):
        return self.env["izone.return.order"]._return_transit_location(order.warehouse_id)

    def _credits(self, order):
        return self.env["account.move"].search(
            [
                ("move_type", "=", "out_refund"),
                ("invoice_origin", "=", order.name),
                ("state", "=", "posted"),
            ]
        )

    def _shipment(self, order):
        return self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)

    def test_01_full_delivered_return(self):
        product = self._product("PH2 Full")
        order = self._deliver([(product, 1, 100.0)])
        self.assertEqual(len(order.invoice_ids.filtered(lambda move: move.state == "posted")), 1)
        ret = self._refund(order, [(product, 1)])
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-full-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-full-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        ret.invalidate_recordset()
        self._line(order, product).invalidate_recordset()
        self.assertEqual(ret.state, "completed")
        self.assertEqual(self._line(order, product).qty_delivered, 0.0)
        self.assertEqual(len(self._credits(order)), 1)
        self.assertEqual(self._credits(order).amount_total, 100.0)
        self.assertEqual(self._shipment(order).lifecycle_state, "delivered_to_customer")
        self.assertTrue(self._shipment(order).customer_delivered)
        self.assertFalse(self._shipment(order).returned_to_stock)

    def test_02_partial_product_return(self):
        product_a = self._product("PH2 PartA")
        product_b = self._product("PH2 PartB")
        order = self._deliver([(product_a, 1, 100.0), (product_b, 2, 50.0)])
        ret = self._refund(order, [(product_a, 1)])
        self.assertEqual(len(ret.line_ids), 1)
        self.assertEqual(ret.line_ids.product_id, product_a)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-pa-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-pa-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        self._line(order, product_a).invalidate_recordset()
        self._line(order, product_b).invalidate_recordset()
        self.assertEqual(self._line(order, product_a).qty_delivered, 0.0)
        self.assertEqual(self._line(order, product_b).qty_delivered, 2.0)
        self.assertEqual(self._qty(product_b, self.customer_location), 2.0)

    def test_03_partial_quantity_return(self):
        product = self._product("PH2 Qty")
        order = self._deliver([(product, 3, 100.0)])
        ret = self._refund(order, [(product, 1)])
        self.assertEqual(ret.line_ids.qty_requested, 1.0)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-qty-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-qty-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        self._line(order, product).invalidate_recordset()
        self.assertEqual(self._line(order, product).qty_delivered, 2.0)

    def test_04_no_stock_movement_at_request(self):
        product = self._product("PH2 Hold")
        order = self._deliver([(product, 1, 100.0)])
        customer_before = self._qty(product, self.customer_location)
        wh_before = self._qty(product, self.stock_location)
        ret = self._refund(order, [(product, 1)])
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.picking_ids)
        self.assertFalse(self._credits(order))
        self.assertEqual(self._qty(product, self.customer_location), customer_before)
        self.assertEqual(self._qty(product, self.stock_location), wh_before)
        self._line(order, product).invalidate_recordset()
        self.assertEqual(self._line(order, product).qty_delivered, 1.0)

    def test_05_pickup_moves_customer_to_return_transit(self):
        product = self._product("PH2 Pick")
        order = self._deliver([(product, 1, 100.0)])
        ret = self._refund(order, [(product, 1)])
        transit = self._transit(order)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-pick-%s" % ret.id)
        picking = ret.picking_ids
        self.assertTrue(picking.izone_return_pickup)
        self.assertEqual(picking.location_id, self.customer_location)
        self.assertEqual(picking.location_dest_id, transit)
        self.assertEqual(picking.state, "done")
        self.assertEqual(self._qty(product, self.customer_location), 0.0)
        self.assertEqual(self._qty(product, transit), 1.0)
        self._line(order, product).invalidate_recordset()
        self.assertEqual(self._line(order, product).qty_delivered, 1.0)
        self.assertIn(ret.state, ("picked_up", "return_in_transit"))

    def test_06_receipt_moves_return_transit_to_stock(self):
        product = self._product("PH2 Rec")
        order = self._deliver([(product, 1, 100.0)])
        ret = self._refund(order, [(product, 1)])
        transit = self._transit(order)
        wh_before = self._qty(product, self.stock_location)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-rec-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-rec-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        receipt = ret.picking_ids.filtered("izone_return_receipt")
        self.assertEqual(receipt.location_id, transit)
        self.assertEqual(receipt.location_dest_id, order.warehouse_id.lot_stock_id)
        self.assertEqual(self._qty(product, transit), 0.0)
        self.assertEqual(self._qty(product, self.stock_location), wh_before + 1)

    def test_07_partial_receipt_moves_only_actual_quantity(self):
        product = self._product("PH2 Short")
        order = self._deliver([(product, 2, 100.0)])
        ret = self._refund(order, [(product, 2)])
        transit = self._transit(order)
        wh_before = self._qty(product, self.stock_location)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-short-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-short-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        ret.invalidate_recordset()
        self.assertEqual(ret.state, "partially_received")
        self.assertEqual(ret.line_ids.qty_received, 1.0)
        self.assertEqual(self._qty(product, transit), 1.0)
        self.assertEqual(self._qty(product, self.stock_location), wh_before + 1)
        self.assertEqual(sum(receipt.quantity for receipt in ret.picking_ids.move_ids.filtered("izone_post_delivery_receipt")), 1.0)

    def test_08_credit_note_only_for_received_quantity(self):
        product = self._product("PH2 Credit")
        order = self._deliver([(product, 2, 100.0)])
        ret = self._refund(order, [(product, 2)])
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-cr-pick-%s" % ret.id)
        self.assertFalse(self._credits(order))
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-cr-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        notes = self._credits(order)
        self.assertEqual(len(notes), 1)
        self.assertEqual(notes.amount_total, 100.0)
        self.assertEqual(notes.izone_return_order_id, ret)
        self.assertEqual(notes.shopify_refund_id, ret.shopify_refund_id)
        self.assertEqual(ret.line_ids.qty_credited, 1.0)
        self.assertEqual(notes.reversed_entry_id.state, "posted")

    def test_09_duplicate_refund_webhook(self):
        product = self._product("PH2 DupRef")
        order = self._deliver([(product, 1, 100.0)])
        line = self._line(order, product)
        payload = {
            "id": 880091,
            "refund_line_items": [
                {"line_item_id": line.shopify_line_item_id, "quantity": 1, "subtotal": 100.0, "restock_type": "return"}
            ],
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        returns = self.env["izone.return.order"].search([("shopify_refund_id", "=", "880091")])
        self.assertEqual(len(returns), 1)
        self.assertEqual(returns.line_ids.qty_requested, 1.0)
        self.assertFalse(returns.picking_ids)
        self.assertFalse(self._credits(order))

    def test_10_duplicate_pickup_event(self):
        product = self._product("PH2 DupPick")
        order = self._deliver([(product, 1, 100.0)])
        ret = self._refund(order, [(product, 1)])
        key = "ph2-dup-pick-%s" % ret.id
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", key)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", key)
        self.assertEqual(len(ret.picking_ids), 1)
        self.assertEqual(self._qty(product, self._transit(order)), 1.0)
        self.assertEqual(
            self.env["izone.return.event"].search_count([("event_key", "=", key)]),
            1,
        )

    def test_11_duplicate_warehouse_receipt_event(self):
        product = self._product("PH2 DupRec")
        order = self._deliver([(product, 1, 100.0)])
        ret = self._refund(order, [(product, 1)])
        wh_before = self._qty(product, self.stock_location)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-duprec-pick-%s" % ret.id)
        key = "ph2-duprec-recv-%s" % ret.id
        self.env["izone.return.order"].apply_return_event(ret, "return_received", key, {ret.line_ids.id: 1})
        self.env["izone.return.order"].apply_return_event(ret, "return_received", key, {ret.line_ids.id: 1})
        ret.action_confirm_receipt({ret.line_ids.id: 1})
        self.assertEqual(len(ret.picking_ids.filtered("izone_return_receipt")), 1)
        self.assertEqual(self._qty(product, self.stock_location), wh_before + 1)
        self.assertEqual(len(self._credits(order)), 1)

    def test_12_multiple_returns_same_sale_order(self):
        product_a = self._product("PH2 MultiA")
        product_b = self._product("PH2 MultiB")
        order = self._deliver([(product_a, 3, 100.0), (product_b, 2, 40.0)])
        first = self._refund(order, [(product_a, 1)], refund_id=880121)
        self.env["izone.return.order"].apply_return_event(first, "return_pickup", "ph2-m1-pick")
        self.env["izone.return.order"].apply_return_event(first, "return_received", "ph2-m1-recv", {first.line_ids.id: 1})
        second = self._refund(order, [(product_a, 1), (product_b, 1)], refund_id=880122)
        self.env["izone.return.order"].apply_return_event(second, "return_pickup", "ph2-m2-pick")
        quantities = {line.id: line.qty_picked for line in second.line_ids}
        self.env["izone.return.order"].apply_return_event(second, "return_received", "ph2-m2-recv", quantities)
        self._line(order, product_a).invalidate_recordset()
        self._line(order, product_b).invalidate_recordset()
        self.assertEqual(self._line(order, product_a).qty_delivered, 1.0)
        self.assertEqual(self._line(order, product_b).qty_delivered, 1.0)
        self.assertEqual(self._qty(product_a, self.stock_location), 29.0)
        self.assertEqual(self._qty(product_b, self.stock_location), 29.0)
        self.assertNotEqual(first.shopify_refund_id, second.shopify_refund_id)
        self.assertEqual(len(first.credit_note_ids), 1)
        self.assertEqual(len(second.credit_note_ids), 1)
        self.assertEqual(self._shipment(order).lifecycle_state, "delivered_to_customer")

    def test_13_returned_quantity_cannot_exceed_delivered(self):
        product = self._product("PH2 Cap")
        order = self._deliver([(product, 1, 100.0)])
        with self.assertRaises(UserError):
            self._refund(order, [(product, 2)])
        first = self._refund(order, [(product, 1)], refund_id=880131)
        with self.assertRaises(UserError):
            self._refund(order, [(product, 1)], refund_id=880132)
        self.assertEqual(len(self.env["izone.return.order"].search([("sale_order_id", "=", order.id)])), 1)
        self.assertEqual(first.line_ids.qty_requested, 1.0)

    def test_14_cancel_before_pickup(self):
        product = self._product("PH2 Cancel")
        order = self._deliver([(product, 1, 100.0)])
        customer = self._qty(product, self.customer_location)
        ret = self._refund(order, [(product, 1)])
        ret.action_cancel()
        self.assertEqual(ret.state, "cancelled")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self._qty(product, self.customer_location), customer)

    def test_15_cancel_after_pickup_is_exception(self):
        product = self._product("PH2 Ex")
        order = self._deliver([(product, 1, 100.0)])
        ret = self._refund(order, [(product, 1)])
        transit = self._transit(order)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-ex-pick-%s" % ret.id)
        ret.action_cancel()
        self.assertEqual(ret.state, "exception")
        self.assertTrue(ret.exception_reason)
        self.assertEqual(ret.picking_ids.state, "done")
        self.assertEqual(self._qty(product, transit), 1.0)
        self.assertEqual(self._qty(product, self.stock_location), 29.0)

    def test_16_outbound_shipment_stays_delivered(self):
        product = self._product("PH2 Out")
        order = self._deliver([(product, 1, 100.0)])
        shipment = self._shipment(order)
        ret = self._refund(order, [(product, 1)])
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-out-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-out-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        shipment.invalidate_recordset()
        self.assertEqual(shipment.lifecycle_state, "delivered_to_customer")
        self.assertTrue(shipment.customer_delivered)
        self.assertFalse(shipment.returned_to_stock)

    def test_17_pre_delivery_return_still_works(self):
        product = self._product("PH2 Pre")
        order = self._import_lines([(product, 1, 100.0)])
        self._handover(order)
        self._courier_collect(order)
        self.env["izone.shipment"].apply_carrier_status(
            order, "returned", carrier="posta", event_key="ph2-pre-%s" % order.id
        )
        shipment = self._shipment(order)
        self.assertTrue(shipment.returned_to_stock)
        self.assertFalse(shipment.customer_delivered)
        self.assertEqual(shipment.lifecycle_state, "returned_to_stock")
        self.assertFalse(self.env["izone.return.order"].search([("sale_order_id", "=", order.id)]))
        self.assertTrue(shipment.return_picking_ids.filtered(lambda picking: picking.state == "done"))

    def test_18_credit_note_only_remains_configured(self):
        self.assertEqual(self.store.refund_restock_mode, "credit_note_only")
        product = self._product("PH2 Mode")
        order = self._deliver([(product, 1, 100.0)])
        line = self._line(order, product)
        self.refunds.sync_refund_from_webhook(
            self.store,
            order,
            {
                "id": 880181,
                "refund_line_items": [
                    {
                        "line_item_id": line.shopify_line_item_id,
                        "quantity": 1,
                        "subtotal": 100.0,
                        "restock_type": "return",
                    }
                ],
            },
        )
        ret = self.env["izone.return.order"].search([("shopify_refund_id", "=", "880181")])
        self.assertEqual(ret.line_ids.restock_disposition, "return")
        self.assertFalse(ret.picking_ids)
        self.assertEqual(self.store.refund_restock_mode, "credit_note_only")

    def test_19_shipping_refund_only_when_explicit(self):
        product = self._product("PH2 Ship")
        with_shipping = self._deliver([(product, 1, 100.0)])
        ret = self._refund(with_shipping, [(product, 1)], shipping=70.0)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "ph2-ship-pick-%s" % ret.id)
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "ph2-ship-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        self.assertEqual(self._credits(with_shipping).amount_total, 170.0)
        other = self._product("PH2 NoShip")
        plain = self._deliver([(other, 1, 100.0)])
        plain_return = self._refund(plain, [(other, 1)])
        self.assertEqual(plain_return.shipping_refund_amount, 0.0)
        self.env["izone.return.order"].apply_return_event(plain_return, "return_pickup", "ph2-noship-pick")
        self.env["izone.return.order"].apply_return_event(
            plain_return, "return_received", "ph2-noship-recv", {plain_return.line_ids.id: 1}
        )
        self.assertEqual(self._credits(plain).amount_total, 100.0)

    def test_20_no_production_database(self):
        self.assertNotIn(self.env.cr.dbname, ("izone_fresh", "izone_live", "production"))
        self.assertIn("izone.return.order", self.env)
