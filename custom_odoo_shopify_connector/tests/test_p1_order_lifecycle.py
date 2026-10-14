"""Regression coverage for rapid fulfillment and pre-delivery voids.

No live Shopify calls. The created-order scan is the only path allowed to
import an order that was fulfilled inside the checkpoint window.
"""
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.order_import_service import OrderImportService
from ..services.reconciliation_service import ShopifyReconciliationService
from ..services.refund_sync_service import RefundSyncService


class _FakeAPI:
    def __init__(self, pages):
        self.pages = pages
        self.calls = 0
        self.last_response_headers = {}
        self.params = []

    def get_orders(self, **params):
        self.calls += 1
        self.params.append(dict(params))
        idx = int(params.get("page_info", 0))
        orders = self.pages[idx] if idx < len(self.pages) else []
        self.last_response_headers = {}
        return list(orders)


@tagged("post_install", "-at_install", "shopify_p1_lifecycle")
class TestP1OrderLifecycle(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.env["ir.config_parameter"].sudo().set_param("shopify.auto_heal_workflow", "False")
        cls.env["ir.config_parameter"].sudo().set_param("shopify.go_live_cutoff", "")
        cls.income = cls.env["account.account"].search([("account_type", "=", "income")], limit=1)
        cls.bank_journal = cls.env["account.journal"].search(
            [("type", "=", "bank"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.cash_journal = cls.env["account.journal"].search(
            [("type", "=", "cash"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.sales_journal = cls.env["account.journal"].create({
            "name": "P1 Shopify Sales",
            "code": "P1S",
            "type": "sale",
            "company_id": cls.company.id,
        })
        cls.stock_location = cls.env.ref("stock.stock_location_stock")
        cls.store = cls.env["shopify.store"].create({
            "name": "P1 Lifecycle Store",
            "shop_url": "https://p1-lifecycle.myshopify.com",
            "access_token": "dummy",
            "active": True,
            "auto_create_product_if_not_found": True,
            "import_order_status": "partially_fulfilled",
            "order_edit_sync_mode": "confirmed",
            "poll_overlap_minutes": 10,
            "order_import_start_date": "2026-10-02 08:00:00",
            "cancel_sync_mode": "credit_note",
        })
        Wf = cls.env["shopify.sale.auto.workflow"]
        cls.wf_cod = Wf.create({
            "name": "P1 COD",
            "confirm_quotation": True,
            "create_invoice": True,
            "validate_invoice": True,
            "register_payment": False,
            "invoice_timing": "on_delivery",
            "require_payment_evidence": True,
            "sales_journal_id": cls.sales_journal.id,
        })
        cls.wf_online = Wf.create({
            "name": "P1 Online",
            "confirm_quotation": True,
            "create_invoice": True,
            "validate_invoice": True,
            "register_payment": False,
            "invoice_timing": "immediate",
            "require_payment_evidence": False,
            "sales_journal_id": cls.sales_journal.id,
        })
        cls.store.sale_auto_workflow_id = cls.wf_cod.id
        Gw = cls.env["shopify.payment.gateway"]
        gw_cod = Gw.create({
            "name": "Cash on Delivery (COD)",
            "instance_id": cls.store.id,
            "payment_code": "Cash on Delivery (COD)",
            "gateway_type": "cod",
            "odoo_journal_id": cls.cash_journal.id,
        })
        gw_card = Gw.create({
            "name": "Paymob",
            "instance_id": cls.store.id,
            "payment_code": "Paymob",
            "gateway_type": "online",
            "odoo_journal_id": cls.bank_journal.id,
        })
        Status = cls.env["shopify.financial.status"]
        Status.create({
            "instance_id": cls.store.id,
            "payment_gateway_id": gw_cod.id,
            "shopify_financial_status": "pending",
            "workflow_id": cls.wf_cod.id,
            "active": True,
        })
        Status.create({
            "instance_id": cls.store.id,
            "payment_gateway_id": gw_card.id,
            "shopify_financial_status": "paid",
            "workflow_id": cls.wf_online.id,
            "active": True,
        })
        cls.product = cls._make_product("P1 Case", "P1-CASE", 71001)
        cls.shared = cls._make_product("P1 Shared", "P1-SHARED", 71002)
        cls.env["shopify.variant.map"].create({
            "store_id": cls.store.id,
            "product_id": cls.shared.id,
            "shopify_product_id": "710020",
            "shopify_variant_id": "710029",
            "shopify_inventory_item_id": "710028",
            "stock_sync_enabled": True,
            "last_synced_qty": 40,
        })
        cls.shipping = cls.env["product.product"].create({
            "name": "P1 Shipping",
            "type": "service",
            "list_price": 90.0,
            "default_code": "P1-SHIP",
            "taxes_id": [(6, 0, [])],
        })
        cls.store.delivery_product_id = cls.shipping.id
        cls.import_service = OrderImportService(cls.env)
        cls.recon = ShopifyReconciliationService(cls.env)
        cls.refunds = RefundSyncService(cls.env)

    @classmethod
    def _make_product(cls, name, sku, variant_id):
        product = cls.env["product.product"].create({
            "name": name,
            "type": "consu",
            "is_storable": True,
            "invoice_policy": "order",
            "list_price": 100.0,
            "default_code": sku,
            "taxes_id": [(6, 0, [])],
        })
        if cls.income:
            product.property_account_income_id = cls.income
        cls.env["shopify.variant.map"].create({
            "store_id": cls.store.id,
            "product_id": product.id,
            "shopify_product_id": str(variant_id * 10),
            "shopify_variant_id": str(variant_id),
            "shopify_inventory_item_id": str(variant_id + 1),
            "stock_sync_enabled": True,
            "last_synced_qty": 10,
        })
        return product

    def _add_stock(self, product, qty):
        self.env["stock.quant"]._update_available_quantity(product, self.stock_location, qty)

    def _order(self, oid, product, qty=1, price=100.0, created_at="2026-10-03T14:10:54+03:00",
               updated_at="2026-10-03T14:15:44+03:00", fulfillment_status=None, fulfillments=None,
               financial_status="pending", gateway="Cash on Delivery (COD)", shipping=0.0,
               cancelled_at=None, cancel_reason=None):
        payload = {
            "id": oid,
            "name": "#%s" % oid,
            "customer": {"id": 8800, "email": "p1@example.com", "first_name": "P", "last_name": "1"},
            "created_at": created_at,
            "updated_at": updated_at,
            "cancelled_at": cancelled_at,
            "cancel_reason": cancel_reason,
            "financial_status": financial_status,
            "payment_gateway_names": [gateway],
            "fulfillment_status": fulfillment_status,
            "fulfillments": fulfillments or [],
            "taxes_included": False,
            "total_price": "%.2f" % (price * qty + shipping),
            "total_tax": "0.00",
            "total_discounts": "0.00",
            "line_items": [{
                "id": 500000 + int(str(oid)[-4:]),
                "variant_id": int(self.env["shopify.variant.map"].search([
                    ("product_id", "=", product.id), ("store_id", "=", self.store.id)
                ], limit=1).shopify_variant_id),
                "sku": product.default_code,
                "name": product.name,
                "price": "%.2f" % price,
                "quantity": qty,
                "current_quantity": qty,
                "total_discount": "0.00",
                "taxable": False,
                "tax_lines": [],
            }],
            "shipping_lines": [],
            "transactions": [],
        }
        if shipping:
            payload["shipping_lines"] = [{
                "title": "Standard",
                "price": "%.2f" % shipping,
                "discounted_price": "%.2f" % shipping,
            }]
        return payload

    def _scan_created(self, pages):
        fake = _FakeAPI(pages)
        with patch.object(type(self.store), "_get_api_client", return_value=fake):
            result = self.recon.scan_created_orders(self.store)
        return fake, result

    def _scan_updated(self, pages):
        fake = _FakeAPI(pages)
        with patch.object(type(self.store), "_get_api_client", return_value=fake):
            result = self.recon.scan_updated_orders(self.store)
        return fake, result

    def _process(self):
        self.env["shopify.order.queue"].process_queue()

    def _sale(self, oid):
        return self.env["sale.order"].search([
            ("shopify_order_id", "=", str(oid)),
            ("shopify_instance_id", "=", self.store.id),
        ])

    def test_01_unfulfilled_order_imports(self):
        self._add_stock(self.product, 20)
        on_hand = self.product.qty_available
        payload = self._order("81001", self.product, fulfillment_status=None)
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        orders = self._sale("81001")
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders.state, "sale")
        self.assertEqual(orders.invoice_status, "to invoice")
        self.assertFalse(orders.invoice_ids)
        self.assertEqual(self.product.qty_available, on_hand)
        self.assertTrue(orders.picking_ids.filtered(lambda p: p.state not in ("done", "cancel")))

    def test_02_rapid_fulfillment_is_imported(self):
        self._add_stock(self.product, 20)
        on_hand = self.product.qty_available
        payload = self._order(
            "81002",
            self.product,
            fulfillment_status="fulfilled",
            fulfillments=[{"id": 65501, "status": "success", "created_at": "2026-10-03T14:15:44+03:00",
                           "line_items": [{"sku": self.product.default_code, "quantity": 1}]}],
            shipping=70.0,
        )
        self.assertFalse(self.import_service.should_import_order(self.store, payload))
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        fake, _result = self._scan_created([[payload]])
        self.assertEqual(fake.params[0].get("status"), "any")
        self._process()
        orders = self._sale("81002")
        self.assertEqual(len(orders), 1)
        self.assertEqual(orders.state, "sale")
        self.assertEqual(orders.shopify_fulfillment_status, "fulfilled")
        ship = orders.order_line.filtered(lambda line: line.product_id == self.shipping)
        self.assertEqual(len(ship), 1)
        self.assertEqual(ship.price_unit, 70.0)
        self.assertEqual(self.product.qty_available, on_hand)
        self.assertTrue(orders.picking_ids.filtered(lambda p: p.state == "assigned"))
        self.assertFalse(orders.picking_ids.filtered(lambda p: p.state == "done"))

    def test_03_checkpoint_does_not_skip_rapid_fulfillment(self):
        self._add_stock(self.product, 5)
        payload = self._order("81003", self.product, fulfillment_status="fulfilled",
                              fulfillments=[{"id": 65503, "status": "success"}])
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self.assertTrue(self.store.last_order_import_time)
        self._process()
        self.assertEqual(len(self._sale("81003")), 1)

    def test_03b_checkpoint_holds_when_create_is_not_enqueued(self):
        payload = self._order("81004", self.product, fulfillment_status="fulfilled",
                              created_at="2026-10-03T16:00:00+03:00",
                              fulfillments=[{"id": 65504, "status": "success"}])
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        with patch.object(ShopifyReconciliationService, "_enqueue", return_value=None):
            self._scan_created([[payload]])
        self.assertLess(
            self.store.last_order_import_time,
            fields.Datetime.to_datetime("2026-10-03 13:00:00"),
        )
        self.assertFalse(self._sale("81004"))

    def test_04_rerun_does_not_duplicate(self):
        self._add_stock(self.product, 5)
        payload = self._order("81005", self.product, fulfillment_status="fulfilled",
                              fulfillments=[{"id": 65505, "status": "success"}])
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        reserved = sum(self._sale("81005").picking_ids.mapped("move_ids.product_uom_qty"))
        self._scan_created([[payload]])
        self._process()
        orders = self._sale("81005")
        self.assertEqual(len(orders), 1)
        self.assertEqual(sum(orders.picking_ids.mapped("move_ids.product_uom_qty")), reserved)

    def test_05_predelivery_cancel_reaches_terminal_state(self):
        self._add_stock(self.product, 5)
        payload = self._order("81006", self.product, shipping=90.0)
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        order = self._sale("81006")
        self.assertEqual(order.state, "sale")
        voided = dict(payload)
        voided["updated_at"] = "2026-10-03T14:11:31+03:00"
        voided["cancelled_at"] = "2026-10-03T14:11:31+03:00"
        voided["cancel_reason"] = "customer"
        voided["financial_status"] = "voided"
        voided["closed_at"] = "2026-10-03T14:11:30+03:00"
        voided["line_items"][0]["current_quantity"] = 0
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[voided]])
        self._process()
        order.invalidate_recordset()
        self.assertEqual(order.state, "cancel")
        self.assertTrue(order.shopify_cancelled)
        self.assertEqual(order.invoice_status, "no")
        self.assertFalse(order.invoice_ids.filtered(lambda m: m.state != "cancel"))
        self.assertTrue(all(p.state == "cancel" for p in order.picking_ids))
        ship = order.order_line.filtered(lambda line: line.product_id == self.shipping)
        self.assertEqual(ship.product_uom_qty, 0.0)

    def test_06_cancel_releases_reservation_without_deducting_stock(self):
        self._add_stock(self.shared, 8)
        on_hand = self.shared.qty_available
        payload = self._order("81007", self.shared)
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        order = self._sale("81007")
        self.assertTrue(order.picking_ids.filtered(lambda p: p.state == "assigned"))
        self.assertLess(self.shared.free_qty, on_hand)
        voided = dict(payload)
        voided["cancelled_at"] = "2026-10-03T15:00:00+03:00"
        voided["financial_status"] = "voided"
        voided["updated_at"] = "2026-10-03T15:00:00+03:00"
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[voided]])
        self._process()
        self.assertEqual(self.shared.qty_available, on_hand)
        self.assertEqual(self.shared.free_qty, on_hand)
        maps = self.env["shopify.variant.map"].search([
            ("product_id", "=", self.shared.id), ("store_id", "=", self.store.id)
        ])
        self.assertEqual(len(maps), 2)
        self.assertEqual(sorted(maps.mapped("last_synced_qty")), [10, 40])

    def test_07_shipping_line_is_not_invoiceable_after_void(self):
        order = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Ship Void"}).id,
            "shopify_order_id": "81008",
            "shopify_instance_id": self.store.id,
        })
        self.env["sale.order.line"].create({
            "order_id": order.id,
            "product_id": self.product.id,
            "product_uom_qty": 0,
            "price_unit": 100.0,
        })
        self.env["sale.order.line"].create({
            "order_id": order.id,
            "product_id": self.shipping.id,
            "product_uom_qty": 1,
            "price_unit": 90.0,
        })
        order.action_confirm()
        self.assertEqual(order.invoice_status, "to invoice")
        self.refunds.cancel_order_from_shopify(self.store, order, "customer")
        self.assertEqual(order.state, "cancel")
        self.assertEqual(order.invoice_status, "no")
        ship = order.order_line.filtered(lambda line: line.product_id == self.shipping)
        self.assertEqual(ship.product_uom_qty, 0.0)

    def test_08_cancel_without_invoice_creates_no_credit_note(self):
        self._add_stock(self.product, 2)
        payload = self._order("81009", self.product, shipping=90.0)
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        order = self._sale("81009")
        voided = dict(payload, cancelled_at="2026-10-03T15:10:00+03:00",
                      financial_status="voided", updated_at="2026-10-03T15:10:00+03:00")
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[voided]])
        self._process()
        self.assertEqual(order.state, "cancel")
        self.assertFalse(self.env["account.move"].search_count([
            ("shopify_refund_id", "=", "cancel-81009")
        ]))

    def test_09_draft_invoice_is_cancelled(self):
        order = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Draft Inv"}).id,
            "shopify_order_id": "81010",
            "shopify_instance_id": self.store.id,
        })
        self.env["sale.order.line"].create({
            "order_id": order.id,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "price_unit": 100.0,
        })
        order.action_confirm()
        draft = order._create_invoices()
        self.assertEqual(draft.state, "draft")
        self.refunds.cancel_order_from_shopify(self.store, order, "customer")
        draft.invalidate_recordset()
        self.assertEqual(order.state, "cancel")
        self.assertEqual(draft.state, "cancel")

    def test_10_posted_invoice_is_reversed_not_deleted(self):
        order = self.env["sale.order"].create({
            "partner_id": self.env["res.partner"].create({"name": "Posted Inv"}).id,
            "shopify_order_id": "81011",
            "shopify_instance_id": self.store.id,
        })
        self.env["sale.order.line"].create({
            "order_id": order.id,
            "product_id": self.product.id,
            "product_uom_qty": 1,
            "price_unit": 100.0,
        })
        order.action_confirm()
        invoice = order._create_invoices()
        invoice.action_post()
        invoice_id = invoice.id
        payload = {
            "id": "81011",
            "cancelled_at": "2026-10-03T16:00:00+03:00",
            "cancel_reason": "customer",
            "financial_status": "voided",
            "updated_at": "2026-10-03T16:00:00+03:00",
        }
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[payload]])
        self._process()
        invoice = self.env["account.move"].browse(invoice_id)
        self.assertEqual(invoice.state, "posted")
        credit = self.env["account.move"].search([
            ("shopify_refund_id", "=", "cancel-81011"),
            ("move_type", "=", "out_refund"),
        ])
        self.assertTrue(credit)
        self.assertEqual(order.state, "cancel")

    def test_11_delivered_order_is_not_cancelled(self):
        self._add_stock(self.product, 3)
        payload = self._order("81012", self.product)
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        order = self._sale("81012")
        self.env["izone.shipment"].create({
            "name": "Delivered 81012",
            "sale_order_id": order.id,
            "company_id": order.company_id.id,
            "customer_delivered": True,
            "lifecycle_state": "delivered_to_customer",
        })
        voided = dict(payload, cancelled_at="2026-10-03T16:30:00+03:00",
                      financial_status="voided", updated_at="2026-10-03T16:30:00+03:00")
        _existing, ops = self.recon.detect_operations(self.store, voided, allow_create=False)
        self.assertNotIn("cancellation", [op for op, _reason in ops])
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[voided]])
        self._process()
        self.assertEqual(order.state, "sale")
        self.assertFalse(order.shopify_cancelled)

    def test_12_stock_export_watermark_is_untouched(self):
        self.store.last_stock_export_time = "2026-10-03 12:00:00"
        self.store.export_stock_enabled = True
        self._add_stock(self.product, 4)
        payload = self._order("81013", self.product, fulfillment_status="fulfilled",
                              fulfillments=[{"id": 65513, "status": "success"}])
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        voided = dict(payload, cancelled_at="2026-10-03T17:00:00+03:00",
                      financial_status="voided", updated_at="2026-10-03T17:00:00+03:00",
                      fulfillment_status=None, fulfillments=[])
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[voided]])
        self._process()
        self.assertEqual(str(self.store.last_stock_export_time), "2026-10-03 12:00:00")
        self.assertTrue(self.store.export_stock_enabled)

    def test_14_cancellation_queue_is_idempotent(self):
        self._add_stock(self.product, 2)
        payload = self._order("81014", self.product, shipping=90.0)
        self.store.last_order_import_time = "2026-10-03 10:00:00"
        self._scan_created([[payload]])
        self._process()
        voided = dict(payload, cancelled_at="2026-10-03T17:10:00+03:00",
                      financial_status="voided", updated_at="2026-10-03T17:10:00+03:00")
        self.store.last_order_update_time = "2026-10-03 10:00:00"
        self._scan_updated([[voided]])
        pending = self.env["shopify.order.queue"].search_count([
            ("store_id", "=", self.store.id),
            ("shopify_order_id", "=", "81014"),
            ("job_type", "=", "cancellation"),
            ("state", "=", "pending"),
        ])
        self.assertEqual(pending, 1)
        self._scan_updated([[voided]])
        pending = self.env["shopify.order.queue"].search_count([
            ("store_id", "=", self.store.id),
            ("shopify_order_id", "=", "81014"),
            ("job_type", "=", "cancellation"),
            ("state", "=", "pending"),
        ])
        self.assertEqual(pending, 1)
        self._process()
        self._process()
        self.assertEqual(len(self._sale("81014")), 1)
        self.assertEqual(self._sale("81014").state, "cancel")
