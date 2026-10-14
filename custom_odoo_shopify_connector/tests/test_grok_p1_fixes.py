"""Odoo integration tests for SKU / customer / tax / discount / refund fixes."""
import base64
import io

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.excel_product_import import import_products_from_excel
from ..services.order_import_service import OrderImportService
from ..services.order_service import OrderService
from ..services.product_service import ProductService
from ..services.refund_sync_service import RefundSyncService


@tagged("post_install", "-at_install", "grok_p1_fixes")
class TestGrokP1Fixes(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Grok Fix Store",
                "shop_url": "https://grok-fix.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "company_id": cls.company.id,
                "shopify_tax_behavior": "use_odoo_tax",
            }
        )

    # --- SKU trim -------------------------------------------------------
    def test_upsert_variant_strips_sku(self):
        tmpl = self.env["product.template"].create({"name": "Trim Tmpl", "type": "consu"})
        variant = ProductService(self.env)._upsert_variant(
            tmpl, {"id": 777001, "sku": "  TRIM-1  "}, store=self.store
        )
        self.assertEqual(variant.default_code, "TRIM-1")

    # --- ambiguous SKU (Shopify import) ---------------------------------
    def test_find_template_by_sku_unique_and_ambiguous(self):
        a = self.env["product.product"].create({"name": "A", "default_code": "DUP-1"})
        svc = ProductService(self.env)
        self.assertEqual(svc._find_template_by_sku(" DUP-1 "), a.product_tmpl_id)
        self.env["product.product"].create({"name": "B", "default_code": "DUP-1"})
        with self.assertRaises(ValidationError):
            svc._find_template_by_sku("DUP-1", store=self.store, shopify_product_id="1")

    def test_import_ambiguous_sku_creates_nothing(self):
        self.env["product.product"].create({"name": "A2", "default_code": "DUP-2"})
        self.env["product.product"].create({"name": "B2", "default_code": "DUP-2"})
        before = self.env["product.template"].search_count([])
        payload = {
            "id": 990001,
            "title": "Ambiguous",
            "variants": [{"id": 990002, "sku": "DUP-2", "price": "10.00"}],
        }
        with self.assertRaises(ValidationError):
            ProductService(self.env).import_shopify_product(payload, self.store)
        self.assertEqual(self.env["product.template"].search_count([]), before)

    # --- ambiguous SKU (Excel) ------------------------------------------
    def test_excel_ambiguous_sku_row_rejected(self):
        import openpyxl

        self.env["product.product"].create({"name": "X1", "default_code": "XDUP", "list_price": 1})
        self.env["product.product"].create({"name": "X2", "default_code": "XDUP", "list_price": 2})
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Name", "SKU", "Price"])
        ws.append(["Overwrite?", "XDUP", 99])
        buf = io.BytesIO()
        wb.save(buf)
        created, updated, errors = import_products_from_excel(
            self.env, base64.b64encode(buf.getvalue()), "t.xlsx"
        )
        self.assertEqual((created, updated), (0, 0))
        self.assertTrue(any("ambiguous_product_sku" in str(e) for e in errors))
        names = self.env["product.product"].search([("default_code", "=", "XDUP")]).mapped("name")
        self.assertNotIn("Overwrite?", names)

    # --- customer email ilike -------------------------------------------
    def test_partner_email_case_insensitive_and_no_customer(self):
        existing = self.env["res.partner"].create({"name": "Mail", "email": "Mixed.Case@Example.com"})
        svc = OrderService(self.env, import_service=OrderImportService(self.env))
        partner, _inv, _ship = svc._get_or_create_partner(
            {"email": "mixed.case@example.COM"}, {"email": "mixed.case@example.COM"}, {}, {}, self.store
        )
        self.assertEqual(partner, existing)
        other = self.env["res.partner"].create({"name": "Wild", "email": "axb@example.com"})
        partner2, _i, _s = svc._get_or_create_partner(
            {"email": "a_b@example.com"}, {"email": "a_b@example.com"}, {}, {}, self.store
        )
        self.assertNotEqual(partner2, other)
        # No customer object on a non-POS order must not crash.
        partner3, _i, _s = svc._get_or_create_partner({"email": "nocust@example.com"}, None, {}, {}, self.store)
        self.assertTrue(partner3)

    # --- tax rounding ---------------------------------------------------
    def test_tax_rate_matches_14_percent(self):
        sample = self.env["account.tax"].search(
            [("company_id", "=", self.company.id), ("tax_group_id", "!=", False)], limit=1
        )
        tax = self.env["account.tax"].create(
            {
                "name": "Grok VAT 14",
                "amount_type": "percent",
                "amount": 14.0,
                "type_tax_use": "sale",
                "company_id": self.company.id,
                "country_id": sample.country_id.id,
                "tax_group_id": sample.tax_group_id.id,
                "price_include_override": "tax_excluded",
            }
        )
        found = OrderImportService(self.env).get_taxes_for_line(
            self.store,
            {"tax_lines": [{"title": "VAT", "rate": 0.14, "price": "14.00"}]},
            taxes_included=False,
        )
        self.assertEqual(found, tax)

    # --- gift discount remainder (legacy path) --------------------------
    def test_gift_line_remainder_not_lost(self):
        svc = OrderService(self.env, import_service=OrderImportService(self.env))
        payload = {
            "total_discounts": "10.00",
            "line_items": [
                {"id": 1, "quantity": 1, "price": "100"},
                {"id": 2, "quantity": 1, "price": "100"},
                {"id": 3, "quantity": 1, "price": "100"},
                {"id": 4, "quantity": 1, "price": "0"},
            ],
        }
        items = svc.prepare_line_items_with_discounts(payload)
        shares = [float(i.get("_odoo_order_discount_share") or 0.0) for i in items]
        self.assertEqual(shares[3], 0.0)
        self.assertAlmostEqual(sum(shares), 10.0, places=2)

    # --- refund status dedupe -------------------------------------------
    def test_status_only_refund_reversed_once(self):
        partner = self.env["res.partner"].create({"name": "Refund Cust"})
        product = self.env["product.product"].create(
            {"name": "Refund W", "type": "consu", "list_price": 100.0, "invoice_policy": "order"}
        )
        order = self.env["sale.order"].create(
            {"partner_id": partner.id, "shopify_order_id": "grok-ref-1", "shopify_instance_id": self.store.id,
             "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1, "price_unit": 100.0})]}
        )
        order.action_confirm()
        order._create_invoices().action_post()
        svc = RefundSyncService(self.env)
        payload = {"financial_status": "refunded"}
        first = svc.sync_refund_from_order_payload(self.store, order, payload)
        second = svc.sync_refund_from_order_payload(self.store, order, payload)
        self.assertTrue(first)
        self.assertFalse(second)
        self.assertEqual(
            self.env["account.move"].search_count(
                [("move_type", "=", "out_refund"), ("reversed_entry_id", "in", order.invoice_ids.ids)]
            ),
            1,
        )
