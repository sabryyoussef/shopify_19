"""Odoo tests for owner-approved business rules (review, archived, shipping, refunds, phones)."""
from unittest.mock import patch

from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.queue_service import ProductQueueService


@tagged("post_install", "-at_install", "grok_business_rules")
class TestGrokBusinessRules(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.store = cls.env["shopify.store"].sudo().create(
            {"name": "Rules Store", "shop_url": "https://rules.myshopify.com", "access_token": "x", "active": True}
        )

    # --- rule 1: ambiguous SKU -> review, no retry loop -------------------
    def test_ambiguous_sku_line_goes_to_review_without_retry(self):
        queue = self.env["shopify.product.queue"].sudo().create({"store_id": self.store.id})
        line = self.env["shopify.product.queue.line"].sudo().create(
            {"queue_id": queue.id, "shopify_product_id": "55001", "state": "processing", "title": "T",
             "max_retries": 5}
        )
        svc = ProductQueueService(self.env)
        with patch.object(self.env.cr, "rollback", lambda: None):
            svc._record_line_failure(line.id, ValidationError("ambiguous_product_sku sku=X candidate_product_ids=[1, 2]"))
        line.invalidate_recordset()
        self.assertEqual(line.state, "failed")
        self.assertTrue(line.needs_review)
        self.assertEqual(line.review_reason, "ambiguous_product_sku")
        self.assertFalse(line.next_retry_at)
        self.assertIn("ambiguous_product_sku", line.message)

    def test_transient_error_still_retries(self):
        queue = self.env["shopify.product.queue"].sudo().create({"store_id": self.store.id})
        line = self.env["shopify.product.queue.line"].sudo().create(
            {"queue_id": queue.id, "shopify_product_id": "55002", "state": "processing", "title": "T",
             "max_retries": 5}
        )
        with patch.object(self.env.cr, "rollback", lambda: None):
            ProductQueueService(self.env)._record_line_failure(line.id, Exception("Shopify API error 503: busy"))
        line.invalidate_recordset()
        self.assertEqual(line.state, "pending")
        self.assertFalse(line.needs_review)

    # --- rule 2: archived products -----------------------------------------
    def test_archived_sku_import_goes_to_review_not_duplicate(self):
        from ..services.product_service import ProductService

        archived = self.env["product.product"].create({"name": "Old", "default_code": "ARCH-1"})
        archived.product_tmpl_id.active = False
        before = self.env["product.template"].with_context(active_test=False).search_count([])
        payload = {"id": 66001, "title": "Old", "variants": [{"id": 66002, "sku": "ARCH-1", "price": "5"}]}
        with self.assertRaises(ValidationError) as cm:
            ProductService(self.env).import_shopify_product(payload, self.store)
        self.assertIn("archived_product_sku", str(cm.exception))
        self.assertEqual(self.env["product.template"].with_context(active_test=False).search_count([]), before)
        self.assertFalse(archived.with_context(active_test=False).product_tmpl_id.active)

    def test_archived_variant_in_template_reused_not_reactivated(self):
        from ..services.product_service import ProductService

        tmpl = self.env["product.template"].create({"name": "Tmpl R", "type": "consu"})
        old = self.env["product.product"].create({"product_tmpl_id": tmpl.id, "default_code": "ARCH-V"})
        old.active = False
        variant = ProductService(self.env)._upsert_variant(tmpl, {"id": 66003, "sku": "ARCH-V"}, store=self.store)
        self.assertEqual(variant, old)
        self.assertFalse(old.active)

    def test_excel_archived_sku_row_rejected(self):
        import base64
        import io

        import openpyxl

        from ..services.excel_product_import import import_products_from_excel

        p = self.env["product.product"].create({"name": "XA", "default_code": "XARCH"})
        p.product_tmpl_id.active = False
        wb = openpyxl.Workbook()
        ws = wb.active
        ws.append(["Name", "SKU", "Price"])
        ws.append(["New XA", "XARCH", 3])
        buf = io.BytesIO()
        wb.save(buf)
        created, updated, errors = import_products_from_excel(self.env, base64.b64encode(buf.getvalue()), "a.xlsx")
        self.assertEqual((created, updated), (0, 0))
        self.assertTrue(any("archived_product_sku" in str(e) for e in errors))

    # --- rule 3: shipping discount kept separately, totals exact ------------
    def _ship_order(self):
        delivery = self.env["product.product"].create(
            {"name": "Rules Ship", "type": "service", "taxes_id": [(6, 0, [])], "invoice_policy": "order"}
        )
        self.store.delivery_product_id = delivery
        partner = self.env["res.partner"].create({"name": "Ship Cust"})
        order = self.env["sale.order"].create({"partner_id": partner.id})
        return order, delivery

    def test_shipping_discount_separate_lines_and_exact_total(self):
        from ..services.order_import_service import OrderImportService
        from ..services.order_service import OrderService

        order, delivery = self._ship_order()
        svc = OrderService(self.env, import_service=OrderImportService(self.env))
        payload = {"shipping_lines": [{"title": "Std", "price": "50.00", "discounted_price": "40.00",
                                       "discount_allocations": [{"amount": "10.00"}]}]}
        svc._create_shipping_lines(order, self.store, payload)
        lines = order.order_line.filtered(lambda l: l.product_id == delivery)
        self.assertEqual(sorted(lines.mapped("price_unit")), [-10.0, 50.0])
        self.assertAlmostEqual(order.amount_total, 40.0, places=2)
        # Idempotent: a second create call adds nothing.
        svc._create_shipping_lines(order, self.store, payload)
        self.assertEqual(len(order.order_line.filtered(lambda l: l.product_id == delivery)), 2)
        # Update: free shipping now.
        payload2 = {"shipping_lines": [{"title": "Std", "price": "50.00", "discounted_price": "0.00",
                                        "discount_allocations": [{"amount": "50.00"}]}]}
        svc.sync_shipping_lines_on_update(order, self.store, payload2)
        self.assertAlmostEqual(order.amount_total, 0.0, places=2)
        neg = order.order_line.filtered(lambda l: l.product_id == delivery and l.price_unit < 0)
        self.assertEqual(neg.mapped("price_unit"), [-50.0])

    def test_shipping_without_discount_single_line(self):
        from ..services.order_import_service import OrderImportService
        from ..services.order_service import OrderService

        order, delivery = self._ship_order()
        svc = OrderService(self.env, import_service=OrderImportService(self.env))
        svc._create_shipping_lines(order, self.store, {"shipping_lines": [{"title": "Std", "price": "25.50"}]})
        lines = order.order_line.filtered(lambda l: l.product_id == delivery)
        self.assertEqual(lines.mapped("price_unit"), [25.5])

    # --- rule 4: cumulative credit notes never exceed the invoice -----------
    def _invoiced_order(self, ref):
        partner = self.env["res.partner"].create({"name": "Refund Rules"})
        product = self.env["product.product"].create(
            {"name": "RR Widget", "type": "consu", "list_price": 50.0, "invoice_policy": "order",
             "taxes_id": [(6, 0, [])]}
        )
        order = self.env["sale.order"].create(
            {"partner_id": partner.id, "shopify_order_id": ref, "shopify_instance_id": self.store.id,
             "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 2, "price_unit": 50.0,
                                    "shopify_line_item_id": "LI-%s" % ref, "tax_ids": [(6, 0, [])]})]}
        )
        order.action_confirm()
        invoice = order._create_invoices()
        invoice.action_post()
        return order, invoice

    def _credits(self, invoice):
        return self.env["account.move"].search(
            [("move_type", "=", "out_refund"), ("state", "=", "posted"), ("reversed_entry_id", "=", invoice.id)]
        )

    def test_full_refund_after_partial_credits_only_remaining(self):
        from ..services.refund_sync_service import RefundSyncService

        self.store.refund_sync_mode = "line_level"
        order, invoice = self._invoiced_order("rr-1")
        self.assertAlmostEqual(invoice.amount_total, 100.0)
        svc = RefundSyncService(self.env)
        partial = svc.sync_refund_from_webhook(self.store, order, {
            "id": 71001, "refund_line_items": [{"line_item_id": "LI-rr-1", "quantity": 1, "subtotal": "30.00"}]})
        self.assertAlmostEqual(partial.amount_total, 30.0, places=2)
        rest = svc.sync_refund_from_webhook(self.store, order, {"id": 71002, "refund_line_items": []})
        self.assertAlmostEqual(rest.amount_total, 70.0, places=2)
        self.assertIn(partial.name, rest.ref)
        self.assertEqual(partial.state, "posted")  # earlier credit note never cancelled
        self.assertAlmostEqual(sum(self._credits(invoice).mapped("amount_total")), 100.0, places=2)
        nothing = svc.sync_refund_from_webhook(self.store, order, {"id": 71003, "refund_line_items": []})
        self.assertFalse(nothing)
        self.assertAlmostEqual(sum(self._credits(invoice).mapped("amount_total")), 100.0, places=2)

    def test_amount_only_refund_uses_transaction_amount(self):
        from ..services.refund_sync_service import RefundSyncService

        order, invoice = self._invoiced_order("rr-2")
        credit = RefundSyncService(self.env).sync_refund_from_webhook(self.store, order, {
            "id": 71004, "refund_line_items": [],
            "transactions": [{"kind": "refund", "status": "success", "amount": "15.00"}]})
        self.assertAlmostEqual(credit.amount_total, 15.0, places=2)

    def test_refund_exceeding_remaining_goes_to_review(self):
        from ..services.refund_sync_service import RefundSyncService

        self.store.refund_sync_mode = "line_level"
        order, invoice = self._invoiced_order("rr-3")
        svc = RefundSyncService(self.env)
        svc.sync_refund_from_webhook(self.store, order, {
            "id": 71005, "refund_line_items": [{"line_item_id": "LI-rr-3", "quantity": 1, "subtotal": "60.00"}]})
        with self.assertRaises(ValidationError) as cm:
            svc.sync_refund_from_webhook(self.store, order, {
                "id": 71006, "refund_line_items": [{"line_item_id": "LI-rr-3", "quantity": 1, "subtotal": "60.00"}]})
        self.assertIn("refund_exceeds_invoice", str(cm.exception))

    # --- rule 5: Egyptian phone normalization, never merge on phone alone ---
    def _osvc(self):
        from ..services.order_import_service import OrderImportService
        from ..services.order_service import OrderService

        return OrderService(self.env, import_service=OrderImportService(self.env))

    def test_phone_with_same_name_matches_across_formats(self):
        existing = self.env["res.partner"].create({"name": "Ali Hassan", "phone": "+20 100 123 4567"})
        cust = {"first_name": "Ali", "last_name": "Hassan", "phone": "01001234567"}
        partner, _i, _s = self._osvc()._get_or_create_partner({}, cust, {}, {}, self.store)
        self.assertEqual(partner, existing)

    def test_phone_alone_never_merges(self):
        other = self.env["res.partner"].create({"name": "Someone Else", "phone": "0020-100-765-4321"})
        cust = {"first_name": "New", "last_name": "Person", "phone": "+201007654321"}
        partner, _i, _s = self._osvc()._get_or_create_partner({}, cust, {}, {}, self.store)
        self.assertNotEqual(partner, other)

    def test_ambiguous_phone_goes_to_review(self):
        self.env["res.partner"].create({"name": "Mona Adel", "phone": "01112223334"})
        self.env["res.partner"].create({"name": "Mona Adel", "phone": "+20 111 222 3334"})
        cust = {"first_name": "Mona", "last_name": "Adel", "phone": "0020 111 222 3334"}
        with self.assertRaises(ValidationError) as cm:
            self._osvc()._get_or_create_partner({}, cust, {}, {}, self.store)
        self.assertIn("ambiguous_partner_phone", str(cm.exception))
