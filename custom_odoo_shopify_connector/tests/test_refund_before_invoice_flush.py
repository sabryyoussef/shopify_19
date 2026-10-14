"""Refund-before-invoice pending storage and post-invoice flush (regression)."""

import json

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.order_import_service import OrderImportService
from ..services.refund_sync_service import RefundSyncService


@tagged("post_install", "-at_install", "shopify_refund_pending")
class TestRefundBeforeInvoiceFlush(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.bank_journal = cls.env["account.journal"].search(
            [("type", "=", "bank"), ("company_id", "=", cls.env.company.id)], limit=1
        )
        cls.sale_journal = cls.env["account.journal"].search(
            [("type", "=", "sale"), ("company_id", "=", cls.env.company.id)], limit=1
        )

    def setUp(self):
        super().setUp()
        self.store = self.env["shopify.store"].sudo().create(
            {
                "name": "Pending Refund Store",
                "shop_url": "https://pending-refund.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "refund_sync_mode": "line_level",
                "refund_restock_mode": "credit_note_only",
            }
        )
        self.partner = self.env["res.partner"].create({"name": "Pending Refund Customer"})
        self.product = self.env["product.product"].create(
            {
                "name": "Pending Widget",
                "type": "consu",
                "list_price": 594.0,
            }
        )
        self.refunds = RefundSyncService(self.env)
        self.import_svc = OrderImportService(self.env)

    def _sale_order(self, shopify_id="88001"):
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "shopify_order_id": shopify_id,
                "shopify_instance_id": self.store.id,
            }
        )
        line = self.env["sale.order.line"].create(
            {
                "order_id": order.id,
                "product_id": self.product.id,
                "product_uom_qty": 1,
                "price_unit": 594.0,
                "shopify_line_item_id": "17030600261828",
            }
        )
        order.action_confirm()
        return order, line

    def _refund_payload(self, refund_id=979755761860):
        return {
            "id": refund_id,
            "order_id": int(self.order.shopify_order_id),
            "refund_line_items": [
                {
                    "line_item_id": 17030600261828,
                    "quantity": 1,
                    "subtotal": 594.0,
                }
            ],
        }

    def test_01_refund_before_invoice_stores_pending_not_terminal(self):
        self.order, _line = self._sale_order()
        payload = self._refund_payload(77001)
        credit = self.refunds.sync_refund_from_webhook(self.store, self.order, payload)
        self.assertFalse(credit)
        pending = json.loads(self.order.shopify_pending_refund_payloads or "{}")
        self.assertIn("77001", pending)
        self.assertFalse(json.loads(self.order.shopify_refund_terminal_ids or "[]"))

    def test_02_flush_after_invoice_creates_one_credit_note(self):
        self.order, _line = self._sale_order()
        payload = self._refund_payload(77002)
        self.refunds.sync_refund_from_webhook(self.store, self.order, payload)
        invoice = self.order._create_invoices()
        invoice.action_post()
        credits = self.refunds.flush_pending_refunds_when_invoiced(self.store, self.order)
        self.assertEqual(len(credits), 1)
        self.assertEqual(credits.shopify_refund_id, "77002")
        self.assertFalse(json.loads(self.order.shopify_pending_refund_payloads or "{}"))
        self.assertEqual(
            self.env["account.move"].search_count(
                [("shopify_refund_id", "=", "77002"), ("move_type", "=", "out_refund")]
            ),
            1,
        )

    def test_03_apply_workflow_flush_instapay_path(self):
        wf = self.env["shopify.sale.auto.workflow"].create(
            {
                "name": "Immediate Paid",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": False,
                "invoice_timing": "immediate",
                "sales_journal_id": self.sale_journal.id if self.sale_journal else False,
            }
        )
        gw = self.env["shopify.payment.gateway"].create(
            {
                "name": "InstaPay",
                "instance_id": self.store.id,
                "payment_code": "instapay",
                "gateway_type": "bank",
                "odoo_journal_id": self.bank_journal.id if self.bank_journal else False,
            }
        )
        self.env["shopify.financial.status"].create(
            {
                "instance_id": self.store.id,
                "payment_gateway_id": gw.id,
                "shopify_financial_status": "paid",
                "workflow_id": wf.id,
                "active": True,
            }
        )
        self.store.sale_auto_workflow_id = wf.id
        self.order, _line = self._sale_order("88099")
        self.refunds.sync_refund_from_webhook(
            self.store, self.order, self._refund_payload(77003)
        )
        update_payload = {
            "id": self.order.shopify_order_id,
            "financial_status": "paid",
            "payment_gateway_names": ["INSTAPAY"],
            "gateway": "INSTAPAY",
        }
        self.import_svc.sync_financials_on_update(
            self.order, self.store, update_payload, correlation_id="test-corr"
        )
        self.assertEqual(
            self.env["account.move"].search_count(
                [("shopify_refund_id", "=", "77003"), ("move_type", "=", "out_refund")]
            ),
            1,
        )

    def test_04_duplicate_flush_is_idempotent(self):
        self.order, _line = self._sale_order()
        payload = self._refund_payload(77004)
        self.refunds.sync_refund_from_webhook(self.store, self.order, payload)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.refunds.flush_pending_refunds_when_invoiced(self.store, self.order)
        self.refunds.flush_pending_refunds_when_invoiced(self.store, self.order)
        self.assertEqual(
            self.env["account.move"].search_count(
                [("shopify_refund_id", "=", "77004"), ("move_type", "=", "out_refund")]
            ),
            1,
        )

    def test_05_legacy_terminal_rehydrate_from_webhook_event(self):
        self.order, _line = self._sale_order()
        refund_id = "77005"
        payload = self._refund_payload(int(refund_id))
        self.env["shopify.webhook.event"].sudo().create(
            {
                "store_id": self.store.id,
                "webhook_id": "legacy-wh-77005",
                "topic": "refunds/create",
                "shop_domain": "pending-refund.myshopify.com",
                "payload": json.dumps(payload),
                "status": "processed",
            }
        )
        self.order.write({"shopify_refund_terminal_ids": json.dumps([refund_id])})
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.refunds.rehydrate_legacy_terminal_refunds(self.store, self.order)
        pending = json.loads(self.order.shopify_pending_refund_payloads or "{}")
        self.assertIn(refund_id, pending)
        credits = self.refunds.process_pending_refunds(self.store, self.order)
        self.assertEqual(len(credits), 1)
        self.assertEqual(credits.shopify_refund_id, refund_id)

    def test_06_second_webhook_not_required_replay_is_idempotent(self):
        self.order, _line = self._sale_order()
        payload = self._refund_payload(77006)
        self.refunds.sync_refund_from_webhook(self.store, self.order, payload)
        invoice = self.order._create_invoices()
        invoice.action_post()
        self.refunds.process_pending_refunds(self.store, self.order)
        self.refunds.sync_refund_from_webhook(self.store, self.order, payload)
        self.assertEqual(
            self.env["account.move"].search_count(
                [("shopify_refund_id", "=", "77006"), ("move_type", "=", "out_refund")]
            ),
            1,
        )
