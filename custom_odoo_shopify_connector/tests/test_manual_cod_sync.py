# -*- coding: utf-8 -*-
"""
Regression tests for manual SCOD payment -> sale order COD collection status sync.

Coverage:
1. full manual SCOD payment -> collected
2. partial SCOD payment -> pending
3. non-SCOD payment -> unchanged
4. Posta webhook flow: collected + posta_last_event_key; subsequent manual payment reversal does NOT revert
5. already collected -> idempotent
6. no duplicate payment created by the forward sync
"""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "manual_cod_sync")
class TestManualScodCollectionSync(TransactionCase):
    def setUp(self):
        super().setUp()
        self.store = self.env["shopify.store"].sudo().create(
            {
                "name": "Manual COD Store",
                "shop_url": "https://manualcod.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "auto_create_product_if_not_found": True,
                "manage_orders_webhook": True,
                "delivery_product_id": self.env["product.product"].create(
                    {"name": "Ship", "type": "service"}
                ).id,
            }
        )
        # The forward-sync hook keys on journal code == "SCOD" exactly, so the
        # test must use a journal whose code is literally "SCOD". Reuse the
        # canonical one created by the module (creating a second SCOD journal
        # would violate account_journal_code_company_uniq).
        self.scod_journal = self.env["account.journal"].sudo().search(
            [("code", "=", "SCOD")], limit=1
        )
        if not self.scod_journal:
            self.skipTest("Shopify COD Collection journal (code=SCOD) not configured")
        # Any non-SCOD cash/bank journal for the negative test.
        self.other_journal = self.env["account.journal"].sudo().search(
            [("code", "!=", "SCOD"), ("type", "in", ("bank", "cash"))], limit=1
        )
        if not self.other_journal:
            self.skipTest("No non-SCOD bank/cash journal available")
        self.customer = self.env["res.partner"].create(
            {"name": "Manual COD Customer", "email": "manual@test.com"}
        )
        # Tax-free product so the invoice residual is exactly 400.00 and the
        # event collected_amount compares deterministically against it.
        self.product = self.env["product.product"].create(
            {
                "name": "COD Item",
                "type": "consu",
                "list_price": 400.0,
                "taxes_id": [(6, 0, [])],
            }
        )
        self.so = self.env["sale.order"].sudo().create(
            {
                "partner_id": self.customer.id,
                "partner_invoice_id": self.customer.id,
                "partner_shipping_id": self.customer.id,
                "order_line": [
                    (
                        0,
                        0,
                        {
                            "product_id": self.product.id,
                            "product_uom_qty": 1,
                            "price_unit": 400.0,
                            "tax_ids": [(6, 0, [])],
                        },
                    )
                ],
                "shopify_order_id": "7223329325252",
                "shopify_instance_id": self.store.id,
                "shopify_payment_gateway": "Cash on Delivery",
                "name": "SO-MANUAL-0001",
            }
        )
        self.so.action_confirm()

    def _create_and_post_invoice(self, so):
        invoice = so._create_invoices()
        invoice.action_post()
        return invoice

    def _register_payment(self, invoice, amount, journal):
        """Register a payment against invoice via account.payment.register.

        Mirrors how the connector itself creates payments (posta_cod_event.py and
        order_import_service.py both use account.payment.register._create_payments
        followed by action_validate/action_post). In Odoo 19, payment.action_post()
        alone only sets state='in_process' — it does not post the journal move nor
        reconcile the invoice, so a raw account.payment.create() would never reach
        state='paid' and the sync hook would never fire.
        """
        method_line = journal.inbound_payment_method_line_ids[:1]
        wizard = (
            self.env["account.payment.register"]
            .with_context(active_model="account.move", active_ids=invoice.ids)
            .create(
                {
                    "amount": amount,
                    "journal_id": journal.id,
                    "payment_method_line_id": method_line.id if method_line else False,
                }
            )
        )
        payments = wizard._create_payments()
        to_validate = payments.filtered(lambda p: p.state in ("draft", "in_process"))
        if to_validate:
            if hasattr(to_validate, "action_validate"):
                to_validate.action_validate()
            elif hasattr(to_validate, "action_post"):
                to_validate.action_post()
        return payments

    # Test 1
    def test_full_manual_scod_payment_sets_collected(self):
        self.assertEqual(self.so.posta_cod_collection_status, "pending")
        inv = self._create_and_post_invoice(self.so)
        self.assertEqual(inv.payment_state, "not_paid")
        payments = self._register_payment(inv, 400.0, self.scod_journal)
        self.assertEqual(len(payments), 1)
        self.assertEqual(payments.state, "paid")
        self.assertEqual(inv.payment_state, "paid")
        self.assertEqual(
            self.env["sale.order"].browse(self.so.id).posta_cod_collection_status,
            "collected",
        )

    # Test 2
    def test_partial_scod_payment_remains_pending(self):
        inv = self._create_and_post_invoice(self.so)
        self._register_payment(inv, 200.0, self.scod_journal)
        self.assertEqual(inv.payment_state, "partial")
        self.assertEqual(
            self.env["sale.order"].browse(self.so.id).posta_cod_collection_status,
            "pending",
        )

    # Test 3
    def test_non_scod_payment_does_not_change_status(self):
        inv = self._create_and_post_invoice(self.so)
        payments = self._register_payment(inv, 400.0, self.other_journal)
        # A real non-SCOD payment was created.
        self.assertEqual(len(payments), 1)
        # Accept Odoo 19 payment-state semantics for the register flow.
        self.assertIn(inv.payment_state, ("paid", "in_payment"), "Non-SCOD payment register must produce a valid Odoo 19 payment state")
        # The sale order must remain pending.
        self.assertEqual(
            self.env["sale.order"].browse(self.so.id).posta_cod_collection_status,
            "pending",
        )
        # No Posta evidence is fabricated.
        self.assertEqual(
            self.env["posta.cod.event"].search_count([("sale_order_id", "=", self.so.id)]),
            0,
            "Non-SCOD payment must not create a posta.cod.event",
        )
        self.assertFalse(
            payments.posta_event_key,
            "Non-SCOD payment must not write posta_event_key",
        )
        # No duplicate payment created.
        self.assertEqual(
            self.env["account.payment"].search_count(
                [("invoice_ids", "in", [inv.id])]
            ),
            1,
            "No duplicate payment should be created",
        )

    # Test 4 — Posta webhook collected, manual reversal does NOT revert
    def test_posta_webhook_collected_not_reverted_by_manual_payment_reversal(self):
        inv = self._create_and_post_invoice(self.so)
        # 1) Manual SCOD payment fully pays the invoice -> forward sync marks collected
        payments = self._register_payment(inv, 400.0, self.scod_journal)
        self.assertEqual(payments.state, "paid")
        self.assertEqual(self.so.posta_cod_collection_status, "collected")
        # The manual sync must not fabricate Posta evidence
        self.assertFalse(
            payments.posta_event_key,
            "Forward sync must not write posta_event_key on a manual payment",
        )
        self.assertEqual(
            self.env["posta.cod.event"].search_count([("sale_order_id", "=", self.so.id)]),
            0,
            "Forward sync must not create a posta.cod.event",
        )
        self.assertFalse(
            self.so.posta_last_event_key,
            "Forward sync must not set posta_last_event_key on the order",
        )

        # 2) A real posta.cod.event then confirms the collection. Since the
        #    invoice is already paid, PostaCodEvent._process_event() takes the
        #    "invoice already paid" branch, which sets collected + posta_last_event_key
        #    WITHOUT creating a second payment.
        event = self.env["posta.cod.event"].create(
            {
                "name": "Posta Test Event 4",
                "event_key": "posta-event-004",
                "sale_order_id": self.so.id,
                "shopify_order_id": self.so.shopify_order_id,
                "posta_shipment_status": "delivered",
                "collection_signal": "collected",
                "collected_amount": 400.0,
            }
        )
        event._process_event()
        self.assertEqual(
            self.so.posta_cod_collection_status, "collected",
            "Posta webhook should keep/set collected",
        )
        self.assertEqual(
            self.so.posta_last_event_key, "posta-event-004",
            "Posta webhook should set posta_last_event_key",
        )
        self.assertEqual(
            self.env["account.payment"].search_count(
                [("invoice_ids", "in", [inv.id])]
            ),
            1,
            "Posta event must not create a second payment for an already-paid invoice",
        )

        # 3) Cancel the manual SCOD payment. The order must REMAIN collected
        #    because the collected state is now backed by a real Posta event.
        payments.action_cancel()
        self.assertEqual(payments.state, "canceled")
        self.assertEqual(
            self.so.posta_cod_collection_status, "collected",
            "Manual payment reversal must NOT revert a Posta-webhook-collected order",
        )
        self.assertEqual(
            self.so.posta_last_event_key, "posta-event-004",
            "posta_last_event_key must survive manual payment reversal",
        )

    # Test 5
    def test_already_collected_is_idempotent(self):
        self.so.write({"posta_cod_collection_status": "collected"})
        inv = self._create_and_post_invoice(self.so)
        payments = self._register_payment(inv, 400.0, self.scod_journal)
        self.assertEqual(
            self.env["sale.order"].browse(self.so.id).posta_cod_collection_status,
            "collected",
        )
        self.assertEqual(len(payments), 1)
        self.assertEqual(
            self.env["account.payment"].search_count(
                [("invoice_ids", "in", [inv.id])]
            ),
            1,
            "No duplicate payment should be created",
        )

    # Test 6
    def test_forward_sync_does_not_create_duplicate_payment(self):
        inv = self._create_and_post_invoice(self.so)
        before = self.env["account.payment"].search_count(
            [("invoice_ids", "in", [inv.id])]
        )
        payments = self._register_payment(inv, 400.0, self.scod_journal)
        after_post = self.env["account.payment"].search_count(
            [("invoice_ids", "in", [inv.id])]
        )
        self.assertEqual(
            after_post, before + 1,
            "Forward sync must not create any new account.payment",
        )
        self.assertEqual(
            self.env["posta.cod.event"].search_count([("sale_order_id", "=", self.so.id)]),
            0,
            "Forward sync must not create a posta.cod.event",
        )
        self.assertFalse(
            payments.posta_event_key,
            "Forward sync must not write posta_event_key",
        )
        self.assertEqual(
            self.env["sale.order"].browse(self.so.id).posta_cod_collection_status,
            "collected",
        )

    # Test 7
    def test_manual_scod_collected_no_event_key_cancel_reverts(self):
        """manual SCOD payment only -> collected -> no posta_last_event_key -> cancel -> pending."""
        inv = self._create_and_post_invoice(self.so)
        payments = self._register_payment(inv, 400.0, self.scod_journal)
        self.assertEqual(payments.state, "paid")
        self.assertEqual(self.so.posta_cod_collection_status, "collected")
        self.assertFalse(
            self.so.posta_last_event_key,
            "No Posta webhook should have set posta_last_event_key",
        )
        payments.action_cancel()
        self.assertEqual(
            self.so.posta_cod_collection_status, "pending",
            "Manual SCOD reversal without webhook must revert to pending",
        )

    # Test 8
    def test_two_shopify_cod_orders_invoice_updates_own_order_only(self):
        """Same customer, two Shopify COD orders -> invoice/payment for second -> second collected, first pending."""
        so2 = self.env["sale.order"].sudo().create(
            {
                "partner_id": self.customer.id,
                "partner_invoice_id": self.customer.id,
                "partner_shipping_id": self.customer.id,
                "order_line": [
                    (0, 0, {
                        "product_id": self.product.id,
                        "product_uom_qty": 1,
                        "price_unit": 400.0,
                        "tax_ids": [(6, 0, [])],
                    })
                ],
                "shopify_order_id": "7223329325253",
                "shopify_instance_id": self.store.id,
                "shopify_payment_gateway": "Cash on Delivery",
                "name": "SO-MANUAL-0002",
            }
        )
        so2.action_confirm()
        self.assertEqual(self.so.posta_cod_collection_status, "pending")
        self.assertEqual(so2.posta_cod_collection_status, "pending")
        inv2 = self._create_and_post_invoice(so2)
        payments2 = self._register_payment(inv2, 400.0, self.scod_journal)
        self.assertEqual(payments2.state, "paid")
        self.assertEqual(
            self.env["sale.order"].browse(so2.id).posta_cod_collection_status,
            "collected",
        )
        self.assertEqual(
            self.env["sale.order"].browse(self.so.id).posta_cod_collection_status,
            "pending",
            "Invoice for second order must NOT update the first order",
        )
