"""Stage D2 Shopify tax and fulfillment-guard tests.

Imported lines follow the tax Shopify charged. The product master keeps its
own sales tax. An empty go-live cutoff blocks fulfillment validation.
"""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.fulfillment_service import (
    GO_LIVE_CUTOFF_PARAM,
    ShopifyFulfillmentService,
)
from ..services.order_import_service import OrderImportService
from ..services.order_service import OrderService

TOL = 0.01


@tagged("post_install", "-at_install", "shopify_d2_tax")
class TestD2ShopifyTax(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        precision = cls.env["decimal.precision"].search([("name", "=", "Discount")], limit=1)
        if precision and precision.digits < 6:
            precision.digits = 6
        sample = cls.env["account.tax"].search(
            [("company_id", "=", cls.company.id), ("tax_group_id", "!=", False)],
            limit=1,
        )
        tax_group = sample.tax_group_id
        cls.tax_country = sample.country_id
        cls.included = cls.env["account.tax"].create(
            {
                "name": "D2 Included 15",
                "amount_type": "percent",
                "amount": 15.0,
                "type_tax_use": "sale",
                "company_id": cls.company.id,
                "country_id": cls.tax_country.id,
                "tax_group_id": tax_group.id,
                "price_include_override": "tax_included",
            }
        )
        cls.excluded = cls.env["account.tax"].create(
            {
                "name": "D2 Excluded 15",
                "amount_type": "percent",
                "amount": 15.0,
                "type_tax_use": "sale",
                "company_id": cls.company.id,
                "country_id": cls.tax_country.id,
                "tax_group_id": tax_group.id,
                "price_include_override": "tax_excluded",
            }
        )
        cls.delivery = cls.env["product.product"].create(
            {
                "name": "D2 Shipping",
                "type": "service",
                "invoice_policy": "order",
                "default_code": "D2-SHIP",
                "taxes_id": [(6, 0, [])],
            }
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "D2 Tax Store",
                "shop_url": "https://d2-tax.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "auto_create_product_if_not_found": False,
                "shopify_tax_behavior": "use_odoo_tax",
                "delivery_product_id": cls.delivery.id,
                "company_id": cls.company.id,
            }
        )
        cls.product = cls._make_product("D2 Widget", "D2-SKU", 1150.0, 9101)
        cls.product2 = cls._make_product("D2 Other", "D2-SKU2", 540.0, 9102)
        cls.svc = OrderImportService(cls.env)

    @classmethod
    def _make_product(cls, name, sku, price, variant_id):
        product = cls.env["product.product"].create(
            {
                "name": name,
                "type": "consu",
                "is_storable": True,
                "list_price": price,
                "default_code": sku,
                "taxes_id": [(6, 0, cls.included.ids)],
            }
        )
        cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": product.id,
                "shopify_product_id": str(variant_id * 10),
                "shopify_variant_id": str(variant_id),
            }
        )
        return product

    def _zero_gst(self):
        return {"title": "GST", "rate": 0.1, "price": "0.00"}

    def _item(self, oid, variant_id=9101, sku="D2-SKU", price=1150.0, qty=1,
              total_discount=0.0, tax_lines=None, taxable=False):
        if tax_lines is None:
            tax_lines = [self._zero_gst()]
        return {
            "id": oid,
            "variant_id": variant_id,
            "sku": sku,
            "name": "Line %s" % oid,
            "price": "%.2f" % price,
            "quantity": qty,
            "total_discount": "%.2f" % total_discount,
            "taxable": taxable,
            "tax_lines": tax_lines,
        }

    def _ship(self, price, tax_lines=None):
        return {
            "title": "Standard",
            "price": "%.2f" % price,
            "discounted_price": "%.2f" % price,
            "tax_lines": tax_lines or [],
        }

    def _payload(self, oid, line_items, total_price, shipping_lines=None,
                 total_discounts=0.0, total_tax=0.0, taxes_included=False):
        return {
            "id": oid,
            "name": "#%s" % oid,
            "customer": {
                "id": 88001,
                "email": "d2-tax@example.com",
                "first_name": "D2",
                "last_name": "Tax",
            },
            "financial_status": "paid",
            "payment_gateway_names": ["Paymob"],
            "taxes_included": taxes_included,
            "total_price": "%.2f" % total_price,
            "total_tax": "%.2f" % total_tax,
            "total_discounts": "%.2f" % total_discounts,
            "line_items": line_items,
            "shipping_lines": shipping_lines or [],
        }

    def _build(self, payload):
        return OrderService(self.env, import_service=self.svc).create_order_from_payload(
            payload, self.store
        )

    def _product_lines(self, order):
        return order.order_line.filtered(
            lambda line: line.product_id.id != self.delivery.id and not line.display_type
        )

    def _assert_master_unchanged(self):
        self.product.invalidate_recordset()
        self.assertEqual(self.product.taxes_id, self.included)
        self.assertEqual(self.included.price_include_override, "tax_included")

    def test_01_zero_gst_keeps_customer_price(self):
        order = self._build(self._payload(
            "d2-1150",
            [self._item("l1", price=1150.0)],
            total_price=1150.0,
        ))
        line = self._product_lines(order)
        self.assertFalse(line.tax_ids)
        self.assertAlmostEqual(order.amount_tax, 0.0, delta=TOL)
        self.assertAlmostEqual(order.amount_total, 1150.0, delta=TOL)
        self._assert_master_unchanged()

    def test_02_line_discount_and_shipping(self):
        order = self._build(self._payload(
            "d2-540",
            [self._item("l1", variant_id=9102, sku="D2-SKU2", price=540.0, total_discount=54.0)],
            shipping_lines=[self._ship(70.0)],
            total_price=556.0,
            total_discounts=54.0,
        ))
        line = self._product_lines(order)
        ship = order.order_line.filtered(lambda item: item.product_id.id == self.delivery.id)
        self.assertFalse(line.tax_ids)
        self.assertFalse(ship.tax_ids)
        self.assertAlmostEqual(line.price_subtotal, 486.0, delta=TOL)
        self.assertAlmostEqual(ship.price_subtotal, 70.0, delta=TOL)
        self.assertAlmostEqual(order.amount_tax, 0.0, delta=TOL)
        self.assertAlmostEqual(order.amount_total, 556.0, delta=TOL)
        self._assert_master_unchanged()

    def test_03_order_level_discount(self):
        order = self._build(self._payload(
            "d2-594",
            [self._item("l1", price=594.0, total_discount=0.0)],
            shipping_lines=[self._ship(70.0)],
            total_price=164.0,
            total_discounts=500.0,
        ))
        line = self._product_lines(order)
        self.assertAlmostEqual(line.price_unit, 594.0, delta=TOL)
        self.assertAlmostEqual(line.price_subtotal, 94.0, delta=TOL)
        self.assertAlmostEqual(order.amount_tax, 0.0, delta=TOL)
        self.assertAlmostEqual(order.amount_total, 164.0, delta=TOL)
        self._assert_master_unchanged()

    def test_04_shipping_master_tax_not_copied(self):
        self.delivery.taxes_id = [(6, 0, self.included.ids)]
        order = self._build(self._payload(
            "d2-ship",
            [self._item("l1", price=100.0)],
            shipping_lines=[self._ship(70.0, tax_lines=[])],
            total_price=170.0,
        ))
        ship = order.order_line.filtered(lambda item: item.product_id.id == self.delivery.id)
        self.assertFalse(ship.tax_ids)
        self.assertEqual(self.delivery.taxes_id, self.included)
        order_service = OrderService(self.env, import_service=self.svc)
        ship.tax_ids = [(6, 0, self.included.ids)]
        order_service.sync_shipping_lines_on_update(order, self.store, {
            "taxes_included": False,
            "shipping_lines": [self._ship(70.0, tax_lines=[])],
        })
        self.assertFalse(ship.tax_ids)
        self.assertEqual(self.delivery.taxes_id, self.included)

    def test_05_charged_tax_is_not_the_product_tax(self):
        item = self._item(
            "l1",
            price=1000.0,
            taxable=True,
            tax_lines=[{"title": "VAT", "rate": 0.15, "price": "150.00"}],
        )
        order = self._build(self._payload(
            "d2-charged",
            [item],
            total_price=1150.0,
            total_tax=150.0,
            taxes_included=False,
        ))
        line = self._product_lines(order)
        self.assertNotIn(self.included, line.tax_ids)
        self.assertTrue(line.tax_ids)
        self.assertAlmostEqual(sum(line.tax_ids.mapped("amount")), 15.0, delta=TOL)
        self.assertAlmostEqual(order.amount_tax, 150.0, delta=TOL)
        self.assertAlmostEqual(order.amount_total, 1150.0, delta=TOL)
        self._assert_master_unchanged()

    def test_06_missing_tax_lines(self):
        item = self._item("l1", price=1150.0, tax_lines=[])
        item.pop("tax_lines")
        order = self._build(self._payload("d2-missing", [item], total_price=1150.0))
        line = self._product_lines(order)
        self.assertFalse(line.tax_ids)
        self.assertAlmostEqual(order.amount_tax, 0.0, delta=TOL)
        self.assertAlmostEqual(order.amount_total, 1150.0, delta=TOL)
        self._assert_master_unchanged()

    def test_07_fulfillment_guard_fails_closed(self):
        service = ShopifyFulfillmentService(self.env)
        self.env["ir.config_parameter"].sudo().set_param(GO_LIVE_CUTOFF_PARAM, "")
        self.assertFalse(service._migration_stock_validation_allowed([
            {"id": 1, "created_at": "2026-10-02T12:00:00Z"},
        ]))
        self.env["ir.config_parameter"].sudo().set_param(
            GO_LIVE_CUTOFF_PARAM, "2026-10-03 00:00:00"
        )
        self.assertFalse(service._migration_stock_validation_allowed([
            {"id": 1, "created_at": "2026-10-02T12:00:00Z"},
        ]))
        self.assertFalse(service._migration_stock_validation_allowed([{"id": 2}]))
        self.assertTrue(service._migration_stock_validation_allowed([
            {"id": 3, "created_at": "2026-10-03T00:00:00Z"},
        ]))
