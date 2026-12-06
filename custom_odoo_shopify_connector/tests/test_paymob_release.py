# -*- coding: utf-8 -*-
"""Paymob-only checks for the 19.0.1.9.15 production slice.

Run on a disposable database, never on the live Production database.
"""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.custom_odoo_shopify_connector.services.refund_sync_service import (
    RefundSyncService,
)


@tagged("post_install", "-at_install", "paymob_release")
class TestPaymobRelease(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.store = cls.env["shopify.store"].sudo().create(
            {
                "name": "Paymob Release Test Store",
                "shop_url": "https://paymob-release-test.myshopify.com",
                "access_token": "dummy",
                "active": True,
            }
        )
        cls.partner = cls.env["res.partner"].create({"name": "Paymob Release Customer"})
        cls.product = cls.env["product.product"].create(
            {
                "name": "Paymob Release Widget",
                "type": "consu",
                "list_price": 100.0,
                "invoice_policy": "order",
            }
        )

        def account(code, name, account_type):
            return cls.env["account.account"].create(
                {"code": code, "name": name, "account_type": account_type}
            )

        cls.acc_discount = account("REL6101", "Paymob release discount", "expense")
        cls.acc_fee = account("REL6102", "Paymob release fee", "expense")
        cls.acc_clearing = account("REL1103", "Paymob release clearing", "asset_current")
        cls.journal = cls.env["account.journal"].create(
            {"name": "Paymob Release Adjustments", "code": "PRADJ", "type": "general"}
        )
        Config = cls.env["shopify.finance.config"].sudo()
        existing = Config._get_for_company(cls.company)
        if existing:
            existing.write(
                {
                    "adjustment_journal_id": cls.journal.id,
                    "paymob_discount_account_id": cls.acc_discount.id,
                    "paymob_commission_account_id": cls.acc_fee.id,
                    "paymob_clearing_account_id": cls.acc_clearing.id,
                    "auto_generate_adjustments": False,
                    "auto_post_adjustments": False,
                }
            )
            cls.config = existing
        else:
            cls.config = Config.create(
                {
                    "company_id": cls.company.id,
                    "adjustment_journal_id": cls.journal.id,
                    "paymob_discount_account_id": cls.acc_discount.id,
                    "paymob_commission_account_id": cls.acc_fee.id,
                    "paymob_clearing_account_id": cls.acc_clearing.id,
                    "auto_generate_adjustments": False,
                    "auto_post_adjustments": False,
                }
            )

    def _order(self, ref, price):
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "shopify_order_id": "sid-%s" % ref,
                "shopify_instance_id": self.store.id,
                "client_order_ref": ref,
            }
        )
        self.env["sale.order.line"].create(
            {
                "order_id": order.id,
                "product_id": self.product.id,
                "product_uom_qty": 1,
                "price_unit": price,
                "tax_ids": [(6, 0, [])],
            }
        )
        order.action_confirm()
        move = order._create_invoices()
        move.action_post()
        return order

    def test_defaults_stay_off(self):
        self.assertFalse(self.config.auto_generate_adjustments)
        self.assertFalse(self.config.auto_post_adjustments)

    def test_543590577_discount_fee_and_refund_ceiling(self):
        order = self._order("PM990", 990.0)
        invoice = order.invoice_ids.filtered(
            lambda m: m.move_type == "out_invoice" and m.state == "posted"
        )[:1]
        self.assertAlmostEqual(invoice.amount_total, 990.0)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 9543590577,
                "merchant_order_id": "PM990",
                "amount": 940.50,
                "fee_amount": 21.04,
                "net_amount": 919.46,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "raw_json": {
                    "id": 543590577,
                    "amount_cents": 94050,
                    "fees": 21.04,
                    "accept_fees": 2104,
                    "discount_details": [
                        {
                            "discount_amount_cents": 4950,
                            "original_amount_cents": 99000,
                            "after_discount_amount_cents": 94050,
                        }
                    ],
                },
            }
        )
        self.assertTrue(rec.paymob_discount_explicit)
        self.assertAlmostEqual(rec.paymob_order_amount, 990.0)
        self.assertAlmostEqual(rec.paymob_discount_amount, 49.50)
        self.assertAlmostEqual(rec.gross_amount, 940.50)
        self.assertAlmostEqual(rec.commission_amount, 21.04)
        self.assertAlmostEqual(rec.net_settlement_amount, 919.46)
        self.assertAlmostEqual(order.paymob_order_amount, 990.0)
        self.assertAlmostEqual(order.paymob_discount_amount, 49.50)
        self.assertAlmostEqual(order.paymob_gross_payment, 940.50)
        self.assertAlmostEqual(order.paymob_fee_amount, 21.04)
        self.assertAlmostEqual(order.paymob_net_settlement, 919.46)
        discounts = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount")
        fees = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(len(discounts), 1)
        self.assertAlmostEqual(discounts.amount, 49.50)
        self.assertEqual(len(fees), 1)
        self.assertAlmostEqual(fees.amount, 21.04)
        self.assertFalse(discounts.move_id)
        self.assertFalse(fees.move_id)
        again = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 9543590577,
                "merchant_order_id": "PM990",
                "amount": 940.50,
                "fee_amount": 21.04,
                "net_amount": 919.46,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "raw_json": {
                    "id": 543590577,
                    "amount_cents": 94050,
                    "fees": 21.04,
                    "accept_fees": 2104,
                    "discount_details": [
                        {
                            "discount_amount_cents": 4950,
                            "original_amount_cents": 99000,
                            "after_discount_amount_cents": 94050,
                        }
                    ],
                },
            }
        )
        self.assertEqual(again, rec)
        self.assertEqual(
            self.env["shopify.paymob.reconciliation"].search_count(
                [("paymob_transaction_ref", "=", "9543590577")]
            ),
            1,
        )
        service = RefundSyncService(self.env)
        self.assertAlmostEqual(service._customer_refund_figure(order, 990.0), 940.50)
        self.assertAlmostEqual(service._customer_refund_figure(order, 198.0), 188.10)
        credit = service._create_full_reversal(self.store, order, invoice, {"id": "rf-990"})
        self.assertAlmostEqual(credit.amount_total, 940.50)

    def test_explicit_zero_does_not_invent_a_gap(self):
        order = self._order("PM100", 100.0)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 700001,
                "merchant_order_id": "PM100",
                "amount": 90.0,
                "fee_amount": 2.0,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "raw_json": {
                    "discount_details": [
                        {
                            "discount_amount_cents": 0,
                            "original_amount_cents": 10000,
                            "after_discount_amount_cents": 10000,
                        }
                    ]
                },
            }
        )
        self.assertTrue(rec.paymob_discount_explicit)
        self.assertFalse(rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount"))
        self.assertEqual(order, rec.sale_order_id)

    def test_generation_fails_closed_without_accounts(self):
        order = self._order("PMFAIL", 990.0)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 700002,
                "merchant_order_id": "PMFAIL",
                "amount": 940.50,
                "fee_amount": 21.04,
                "net_amount": 919.46,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "raw_json": {
                    "discount_details": [
                        {
                            "discount_amount_cents": 4950,
                            "original_amount_cents": 99000,
                            "after_discount_amount_cents": 94050,
                        }
                    ]
                },
            }
        )
        self.config.write(
            {
                "paymob_discount_account_id": False,
                "paymob_commission_account_id": False,
                "paymob_clearing_account_id": False,
                "adjustment_journal_id": False,
            }
        )
        rec.adjustment_ids.action_generate_document()
        for adj in rec.adjustment_ids:
            self.assertEqual(adj.state, "pending_config")
            self.assertFalse(adj.move_id)
        self.assertFalse(
            self.env["account.move"].search_count([("invoice_origin", "=", order.name), ("move_type", "=", "out_refund")])
        )

    def test_missing_config_record_fails_closed(self):
        order = self._order("PMNONE", 50.0)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 700003,
                "merchant_order_id": "PMNONE",
                "amount": 50.0,
                "fee_amount": 1.5,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
            }
        )
        fee = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertTrue(fee)
        self.config.unlink()
        fee.action_generate_document()
        self.assertEqual(fee.state, "pending_config")
        self.assertFalse(fee.move_id)
        self.assertTrue(order)

    def _paymob_sale(self, paymob_id, merchant_order_id, amount=940.50):
        return self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": paymob_id,
                "merchant_order_id": merchant_order_id,
                "amount": amount,
                "fee_amount": 21.04,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
            }
        )

    def test_shopify_payment_id_matches_when_amounts_differ(self):
        order = self._order("PM990B", 990.0)
        order._sync_shopify_external_payments(
            [
                {
                    "id": 9054447009988,
                    "kind": "sale",
                    "status": "success",
                    "amount": "990.00",
                    "gateway": "Paymob Accept Card ",
                    "authorization": None,
                    "payment_id": "rmjtb38C2A8Ry2GNf0kRudEOi-test",
                    "receipt": {"payment_id": "rmjtb38C2A8Ry2GNf0kRudEOi-test"},
                },
                {
                    "id": 9054447009999,
                    "kind": "refund",
                    "status": "success",
                    "amount": "100.00",
                    "payment_id": "refund-should-not-match",
                    "receipt": {},
                },
            ]
        )
        self.assertEqual(len(order.shopify_external_payment_ids), 1)
        rec = self._paymob_sale(9543590578, "rmjtb38C2A8Ry2GNf0kRudEOi-test")
        self.assertEqual(rec.sale_order_id, order)
        self.assertEqual(rec.match_reason, "matched:shopify_payment_id")
        self.assertAlmostEqual(rec.gross_amount, 940.50)
        self.assertAlmostEqual(order.amount_total, 990.0)

    def test_missing_shopify_payment_id_stays_unmatched(self):
        self._order("PMNOREF", 100.0)
        rec = self._paymob_sale(700010, "no-such-payment-id", amount=100.0)
        self.assertFalse(rec.sale_order_id)
        self.assertEqual(rec.sync_status, "unmatched")

    def test_duplicate_payment_id_across_orders_is_ambiguous(self):
        first = self._order("PMDUP1", 100.0)
        second = self._order("PMDUP2", 80.0)
        payload = [
            {
                "id": 1,
                "kind": "sale",
                "status": "success",
                "payment_id": "same-payment-id",
                "receipt": {"payment_id": "same-payment-id"},
            }
        ]
        first._sync_shopify_external_payments(payload)
        second._sync_shopify_external_payments(payload)
        rec = self._paymob_sale(700011, "same-payment-id", amount=100.0)
        self.assertFalse(rec.sale_order_id)
        self.assertEqual(rec.sync_status, "ambiguous")

    def test_duplicate_paymob_merchant_order_is_ambiguous(self):
        order = self._order("PMONCE", 100.0)
        order._sync_shopify_external_payments(
            [{"id": 2, "kind": "sale", "status": "success", "payment_id": "unique-merchant"}]
        )
        first = self._paymob_sale(700012, "unique-merchant", amount=100.0)
        self.assertEqual(first.sale_order_id, order)
        second = self._paymob_sale(700013, "unique-merchant", amount=100.0)
        self.assertFalse(second.sale_order_id)
        self.assertEqual(second.sync_status, "ambiguous")
        self.assertFalse(first.sale_order_id)
        self.assertEqual(first.sync_status, "ambiguous")

    def test_multiple_shopify_sales_match_separate_paymob_transactions(self):
        order = self._order("PMMULTI", 200.0)
        order._sync_shopify_external_payments(
            [
                {"id": 11, "kind": "sale", "status": "success", "amount": "120.00", "payment_id": "pay-a"},
                {"id": 12, "kind": "sale", "status": "success", "amount": "80.00", "payment_id": "pay-b"},
            ]
        )
        first = self._paymob_sale(700014, "pay-a", amount=120.0)
        second = self._paymob_sale(700015, "pay-b", amount=80.0)
        self.assertEqual(first.sale_order_id, order)
        self.assertEqual(second.sale_order_id, order)
        self.assertEqual(first.match_reason, "matched:shopify_payment_id")
        self.assertEqual(second.match_reason, "matched:shopify_payment_id")
        self.assertEqual(first.sync_status, "matched")
        self.assertEqual(second.sync_status, "matched")
        self.assertAlmostEqual(first.difference_amount, 0.0)
        self.assertAlmostEqual(second.difference_amount, 0.0)
        self.assertAlmostEqual(first.original_amount, 200.0)
