# -*- coding: utf-8 -*-
"""Fail-closed Paymob boundary and Shopify payment-reference matching."""
import json
import unittest

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.order_import_service import OrderImportService

PARAM = "shopify.paymob_recon.min_paymob_id"
CURSOR = "shopify.paymob_recon.last_mirror_write_date"


@tagged("post_install", "-at_install", "paymob_safety")
class TestPaymobSafetyGate(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if "paymob.sync.account" not in cls.env:
            raise unittest.SkipTest("petspot_paymob_sync not installed")
        cls.company = cls.env.company
        cls.account = cls.env["paymob.sync.account"].create(
            {
                "name": "Paymob Safety Mirror",
                "company_id": cls.company.id,
                "use_mock_api": True,
            }
        )
        cls.partner = cls.env["res.partner"].create({"name": "Paymob Safety Customer"})

    def setUp(self):
        super().setUp()
        self._clear_param(PARAM)
        self._clear_param(CURSOR)

    def _clear_param(self, key):
        self.env["ir.config_parameter"].sudo().search([("key", "=", key)]).unlink()

    def _set_min(self, value):
        self.env["ir.config_parameter"].sudo().set_param(PARAM, value)

    def _isolate_existing_mirror(self):
        """Keep rows already stored in a populated database outside this run."""
        self.env["ir.config_parameter"].sudo().set_param(
            CURSOR, "2099-01-01 00:00:00"
        )

    def _txn(self, paymob_id, merchant="token-unmatched", amount=100.0, fee=0.0):
        txn = self.env["paymob.sync.transaction"].create(
            {
                "account_id": self.account.id,
                "paymob_id": paymob_id,
                "merchant_order_id": merchant,
                "transaction_date": "2099-01-02 08:00:00",
                "amount": amount,
                "fee_amount": fee,
                "net_amount": amount - fee,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
            }
        )
        self._stamp(txn, "2099-01-02 08:00:00")
        return txn

    def _stamp(self, txn, when):
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE paymob_sync_transaction SET write_date=%s WHERE id=%s",
            (when, txn.id),
        )
        self.env.invalidate_all()

    def _sync(self):
        return self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()

    def _recon_ids(self):
        return set(
            self.env["shopify.paymob.reconciliation"].search([]).mapped("paymob_transaction_ref")
        )

    def test_missing_cutoff_processes_nothing(self):
        self._txn(900)
        self._txn(1100)
        before = self._recon_ids()
        summary = self._sync()
        self.assertTrue(summary["blocked"])
        self.assertEqual(summary["processed"], 0)
        self.assertEqual(self._recon_ids(), before)
        self.assertNotIn("900", self._recon_ids())
        self.assertNotIn("1100", self._recon_ids())
        self.assertFalse(self.env["ir.config_parameter"].sudo().get_param(CURSOR))

    def test_invalid_cutoff_processes_nothing(self):
        self._txn(1100)
        before = self._recon_ids()
        for value in ("", "   ", "abc", "0", "-5", "1000.5"):
            self._set_min(value)
            summary = self._sync()
            self.assertTrue(summary["blocked"], value)
            self.assertEqual(summary["processed"], 0, value)
        self.assertEqual(self._recon_ids(), before)
        self.assertNotIn("1100", self._recon_ids())
        self.assertFalse(self.env["ir.config_parameter"].sudo().get_param(CURSOR))

    def test_boundary_keeps_only_ids_above_minimum(self):
        self._set_min("1000")
        self._isolate_existing_mirror()
        self._txn(999)
        self._txn(1000)
        self._txn(1001)
        summary = self._sync()
        self.assertFalse(summary["blocked"])
        self.assertEqual(summary["processed"], 1)
        self.assertIn("1001", self._recon_ids())
        self.assertNotIn("999", self._recon_ids())
        self.assertNotIn("1000", self._recon_ids())

    def test_historical_rows_stay_excluded_after_cutoff(self):
        self._isolate_existing_mirror()
        old = self._txn(400)
        newer = self._txn(1600)
        self._set_min("5000")
        summary = self._sync()
        self.assertEqual(summary["processed"], 0)
        self.assertNotIn("400", self._recon_ids())
        self.assertNotIn("1600", self._recon_ids())
        self._set_min("1500")
        summary = self._sync()
        self.assertEqual(summary["processed"], 1)
        self.assertIn("1600", self._recon_ids())
        self.assertNotIn(str(old.paymob_id), self._recon_ids())
        self.assertEqual(newer.paymob_id, 1600)

    def test_cursor_does_not_skip_eligible_rows_behind_excluded_writes(self):
        self._set_min("1000")
        self._isolate_existing_mirror()
        excluded = self._txn(500, merchant="old-token")
        first = self._txn(1001, merchant="first-token")
        self._stamp(excluded, "2099-01-02 12:00:00")
        self._stamp(first, "2099-01-02 08:00:00")
        first_run = self._sync()
        self.assertEqual(first_run["processed"], 1)
        cursor = self.env["ir.config_parameter"].sudo().get_param(CURSOR)
        self.assertEqual(cursor, "2099-01-02 08:00:00")
        second = self._txn(1002, merchant="second-token")
        self._stamp(second, "2099-01-02 09:00:00")
        second_run = self._sync()
        # The cursor is inclusive (>=), so the boundary row is read again.
        # Idempotency keeps a single reconciliation row while the newer
        # eligible transaction is not skipped.
        self.assertEqual(second_run["processed"], 2)
        own = self.env["shopify.paymob.reconciliation"].search(
            [("paymob_transaction_ref", "in", ["1001", "1002", "500"])]
        )
        self.assertEqual(set(own.mapped("paymob_transaction_ref")), {"1001", "1002"})
        self.assertEqual(len(own), 2)
        self.assertEqual(
            self.env["ir.config_parameter"].sudo().get_param(CURSOR),
            "2099-01-02 09:00:00",
        )

    def test_repeat_run_is_idempotent(self):
        self._set_min("1000")
        self._isolate_existing_mirror()
        self._txn(1001, merchant="repeat-token", amount=80.0, fee=0.0)
        payments = self.env["account.payment"].search_count([])
        moves = self.env["account.move"].search_count([])
        self._sync()
        self._sync()
        rows = self.env["shopify.paymob.reconciliation"].search(
            [("paymob_transaction_ref", "=", "1001")]
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(self.env["account.payment"].search_count([]), payments)
        self.assertEqual(self.env["account.move"].search_count([]), moves)


@tagged("post_install", "-at_install", "paymob_safety")
class TestPaymobExternalPaymentMatch(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if "paymob.sync.account" not in cls.env:
            raise unittest.SkipTest("petspot_paymob_sync not installed")
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.company = cls.env.company
        cls.env["ir.config_parameter"].sudo().set_param("shopify.auto_heal_workflow", "False")
        cls.bank_journal = cls.env["account.journal"].search(
            [("type", "=", "bank"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.sales_journal = cls.env["account.journal"].create(
            {
                "name": "Paymob Safety Sales",
                "code": "PSAF",
                "type": "sale",
                "company_id": cls.company.id,
            }
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Paymob Safety Store",
                "shop_url": "https://paymob-safety.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "auto_create_product_if_not_found": False,
                "import_order_status": "unshipped",
            }
        )
        cls.product = cls.env["product.product"].create(
            {
                "name": "Paymob Safety Widget",
                "type": "consu",
                "is_storable": True,
                "invoice_policy": "order",
                "list_price": 100.0,
                "default_code": "PAYMOB-SAFETY",
            }
        )
        cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": cls.product.id,
                "shopify_product_id": "88001",
                "shopify_variant_id": "88011",
            }
        )
        workflow = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "Paymob Safety Paid",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": True,
                "invoice_timing": "immediate",
                "require_payment_evidence": True,
                "sales_journal_id": cls.sales_journal.id,
            }
        )
        cls.store.sale_auto_workflow_id = workflow.id
        gateway = cls.env["shopify.payment.gateway"].create(
            {
                "name": "Paymob",
                "instance_id": cls.store.id,
                "payment_code": "Paymob",
                "gateway_type": "online",
                "odoo_journal_id": cls.bank_journal.id,
            }
        )
        cls.env["shopify.financial.status"].create(
            {
                "instance_id": cls.store.id,
                "payment_gateway_id": gateway.id,
                "shopify_financial_status": "paid",
                "workflow_id": workflow.id,
                "active": True,
            }
        )
        cls.svc = OrderImportService(cls.env)
        cls.account = cls.env["paymob.sync.account"].create(
            {
                "name": "Paymob Safety Match Mirror",
                "company_id": cls.company.id,
                "use_mock_api": True,
            }
        )
        cls.stock_location = cls.env.ref("stock.stock_location_stock")

    def setUp(self):
        super().setUp()
        icp = self.env["ir.config_parameter"].sudo()
        icp.search([("key", "=", PARAM)]).unlink()
        icp.search([("key", "=", CURSOR)]).unlink()
        icp.set_param(PARAM, "1000")
        icp.set_param(CURSOR, "2099-01-01 00:00:00")

    def _payload(self, order_id, payment_id, amount="100.00"):
        return {
            "id": order_id,
            "name": "#%s" % order_id,
            "customer": {
                "id": 77001,
                "email": "paymob-safety@example.com",
                "first_name": "Safety",
                "last_name": "Buyer",
            },
            "created_at": "2026-10-03T09:00:00Z",
            "updated_at": "2026-10-03T09:05:00Z",
            "financial_status": "paid",
            "payment_gateway_names": ["Paymob"],
            "taxes_included": False,
            "total_price": amount,
            "total_tax": "0.00",
            "total_discounts": "0.00",
            "currency": "EGP",
            "line_items": [
                {
                    "id": 880110,
                    "variant_id": 88011,
                    "sku": "PAYMOB-SAFETY",
                    "name": "Paymob Safety Widget",
                    "price": amount,
                    "quantity": 1,
                    "total_discount": "0.00",
                    "taxable": False,
                    "tax_lines": [],
                }
            ],
            "shipping_lines": [],
            "transactions": [
                {
                    "id": "shopify-tx-%s" % order_id,
                    "kind": "sale",
                    "status": "success",
                    "amount": amount,
                    "gateway": "Paymob",
                    "payment_id": payment_id,
                    "receipt": {"payment_id": payment_id},
                }
            ],
        }

    def _import(self, order_id, payment_id):
        self.env["stock.quant"]._update_available_quantity(
            self.product, self.stock_location, 5
        )
        ok, err = self.svc.import_shopify_order(
            self.store, self._payload(order_id, payment_id)
        )
        self.assertTrue(ok, err)
        return self.env["sale.order"].search([("shopify_order_id", "=", str(order_id))], limit=1)

    def _mirror(self, paymob_id, merchant, amount=100.0):
        txn = self.env["paymob.sync.transaction"].create(
            {
                "account_id": self.account.id,
                "paymob_id": paymob_id,
                "merchant_order_id": merchant or False,
                "transaction_date": "2099-01-02 09:10:00",
                "amount": amount,
                "fee_amount": 0.0,
                "net_amount": amount,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
            }
        )
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE paymob_sync_transaction SET write_date=%s WHERE id=%s",
            ("2099-01-02 09:10:00", txn.id),
        )
        self.env.invalidate_all()
        return txn

    def test_import_stores_external_payment_once(self):
        order = self._import(991001, "merchant-token-abc")
        refs = order.shopify_external_payment_ids
        self.assertEqual(len(refs), 1)
        self.assertEqual(refs.external_payment_id, "merchant-token-abc")
        self.assertEqual(refs.kind, "sale")
        self.assertEqual(refs.status, "success")
        again = self._import(991001, "merchant-token-abc")
        self.assertEqual(again, order)
        self.assertEqual(len(order.shopify_external_payment_ids), 1)

    def test_paymob_merchant_reference_matches_that_order_only(self):
        order = self._import(991002, "merchant-token-exact")
        self._mirror(2001, "merchant-token-exact")
        self._mirror(2002, "merchant-token-other")
        payments_before = self.env["account.payment"].search_count([])
        summary = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        self.assertEqual(summary["processed"], 2)
        matched = self.env["shopify.paymob.reconciliation"].search(
            [("paymob_transaction_ref", "=", "2001")]
        )
        other = self.env["shopify.paymob.reconciliation"].search(
            [("paymob_transaction_ref", "=", "2002")]
        )
        self.assertEqual(matched.sale_order_id, order)
        self.assertEqual(matched.match_reason, "matched:shopify_payment_id")
        self.assertFalse(other.sale_order_id)
        self.assertEqual(other.sync_status, "unmatched")
        self.assertEqual(self.env["account.payment"].search_count([]), payments_before)

    def test_metadata_backfill_and_recon_keep_existing_payment(self):
        order = self._import(991003, "merchant-token-paid")
        invoice = order.invoice_ids.filtered(lambda move: move.move_type == "out_invoice")
        self.assertEqual(len(invoice), 1)
        self.assertIn(invoice.payment_state, ("paid", "in_payment"))
        state_before = invoice.payment_state
        residual_before = invoice.amount_residual
        amount_before = invoice.amount_total
        linked_before = invoice.matched_payment_ids.ids
        payments_before = self.env["account.payment"].search_count([])
        invoices_before = self.env["account.move"].search_count([("move_type", "=", "out_invoice")])
        external_before = self.env["shopify.external.payment"].search_count([])
        recon_before = self.env["shopify.paymob.reconciliation"].search_count([])
        order._sync_shopify_external_payments(self._payload(991003, "merchant-token-paid")["transactions"])
        order._sync_shopify_external_payments(self._payload(991003, "merchant-token-paid")["transactions"])
        self.assertEqual(len(order.shopify_external_payment_ids), 1)
        self.assertEqual(
            self.env["shopify.external.payment"].search_count([]),
            external_before,
        )
        paid = self._mirror(3001, "merchant-token-paid", amount=90.0)
        paid.write({"fee_amount": 5.0, "net_amount": 85.0})
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE paymob_sync_transaction SET write_date=%s WHERE id=%s",
            ("2099-01-02 09:10:00", paid.id),
        )
        self.env.invalidate_all()
        self._mirror(3002, False, amount=141.22)
        self._mirror(3003, False, amount=2.0)
        first = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        second = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        self.assertEqual(first["processed"], 3)
        self.assertEqual(second["processed"], 3)
        self.assertEqual(len(order.shopify_external_payment_ids), 1)
        self.assertEqual(
            self.env["shopify.paymob.reconciliation"].search_count([]),
            recon_before + 3,
        )
        matched = self.env["shopify.paymob.reconciliation"].search(
            [("paymob_transaction_ref", "=", "3001")]
        )
        self.assertEqual(len(matched), 1)
        self.assertEqual(matched.sale_order_id, order)
        self.assertEqual(matched.match_reason, "matched:shopify_payment_id")
        self.assertAlmostEqual(matched.gross_amount, 90.0)
        self.assertAlmostEqual(matched.commission_amount, 5.0)
        self.assertAlmostEqual(matched.net_settlement_amount, 85.0)
        for ref in ("3002", "3003"):
            row = self.env["shopify.paymob.reconciliation"].search(
                [("paymob_transaction_ref", "=", ref)]
            )
            self.assertEqual(len(row), 1)
            self.assertEqual(row.sync_status, "unmatched")
            self.assertFalse(row.sale_order_id)
            self.assertFalse(row.adjustment_ids)
        self.assertEqual(invoice.payment_state, state_before)
        self.assertEqual(invoice.amount_total, amount_before)
        self.assertEqual(invoice.amount_residual, residual_before)
        self.assertEqual(invoice.matched_payment_ids.ids, linked_before)
        self.assertEqual(self.env["account.payment"].search_count([]), payments_before)
        self.assertEqual(
            self.env["account.move"].search_count([("move_type", "=", "out_invoice")]),
            invoices_before,
        )


@tagged("post_install", "-at_install", "paymob_safety")
class TestPaymobCampaignClearing(TestPaymobExternalPaymentMatch):
    """Campaign reduces Paymob clearing. CAF and Shopify estimates stay separate."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._ensure_campaign_finance_config()

    @classmethod
    def _ensure_campaign_finance_config(cls):
        """Settings-independent: provide the journal/accounts asserted below
        when the database has no (complete) iZone finance config."""
        company = cls.env.company
        Config = cls.env["shopify.finance.config"].sudo()
        config = Config._get_for_company(company)
        Account = cls.env["account.account"].sudo()

        def account(code, name, account_type):
            return Account.create(
                {"code": code, "name": name, "account_type": account_type, "company_ids": [(6, 0, [company.id])]}
            )

        vals = {}
        if not config.adjustment_journal_id:
            vals["adjustment_journal_id"] = cls.env["account.journal"].sudo().create(
                {"name": "TEST Paymob Adjustments", "code": "TPMAJ", "type": "general", "company_id": company.id}
            ).id
        if not config.paymob_discount_account_id:
            vals["paymob_discount_account_id"] = account("TPM9201", "TEST Paymob Discount", "expense").id
        if not config.paymob_commission_account_id:
            vals["paymob_commission_account_id"] = account("TPM9202", "TEST Paymob Commission", "expense").id
        if not config.paymob_clearing_account_id:
            vals["paymob_clearing_account_id"] = account("TPM9203", "TEST Paymob Clearing", "asset_current").id
        if config and vals:
            config.write(vals)
        elif not config:
            Config.create(dict(vals, company_id=company.id))

    def _sale_mirror(self, paymob_id, merchant, amount, fee, discount, original, caf=0.0):
        txn = self._mirror(paymob_id, merchant, amount=amount)
        txn.write({"fee_amount": fee, "net_amount": round(amount - fee, 2)})
        payload = {
            "amount_cents": int(round(amount * 100)),
            "fees": fee,
            "accept_fees_cents_int": int(round((fee / 1.14) * 100)),
            "vat_cents_int": int(round(fee * 100)) - int(round((fee / 1.14) * 100)),
            "discount_details": [
                {
                    "discount_amount_cents": int(round(discount * 100)),
                    "original_amount_cents": int(round(original * 100)),
                    "after_discount_amount_cents": int(round((original - discount) * 100)),
                }
            ],
            "caf_details": (
                [{"caf_cents": int(round(caf * 100)), "capture_to_paymob": False, "payment_source": "instant_refund"}]
                if caf
                else []
            ),
        }
        txn.write({"raw_json": json.dumps(payload)})
        self.env.flush_all()
        self.env.cr.execute(
            "UPDATE paymob_sync_transaction SET write_date=%s WHERE id=%s",
            ("2099-01-02 09:10:00", txn.id),
        )
        self.env.invalidate_all()
        return txn

    def _campaign(self, ref):
        return self.env["shopify.financial.adjustment"].search(
            [("idempotency_key", "=", "paymob:campaign:%s" % ref)]
        )

    def _commission(self, ref):
        return self.env["shopify.financial.adjustment"].search(
            [("idempotency_key", "=", "paymob:commission:%s" % ref)]
        )

    def _assert_clearing_entry(self, adjustment, debit_account, credit_account):
        first = adjustment.action_generate_document()
        second = adjustment.action_generate_document()
        self.assertTrue(first)
        self.assertTrue(second)
        move = adjustment.move_id
        self.assertEqual(len(adjustment), 1)
        self.assertEqual(move.move_type, "entry")
        self.assertEqual(move.state, "draft")
        self.assertFalse(move.line_ids.filtered(lambda line: line.account_id.account_type == "asset_receivable"))
        self.assertEqual(
            set(move.line_ids.mapped("account_id").ids),
            {debit_account.id, credit_account.id},
        )
        self.assertAlmostEqual(
            sum(move.line_ids.mapped("debit")),
            adjustment.amount,
        )
        self.assertEqual(len(move.line_ids), 2)

    def test_campaign_without_caf_reduces_clearing_once(self):
        order = self._import(991101, "merchant-plain")
        order.write({"shopify_net_received": 77.77, "shopify_gateway_fee": 7.0})
        invoice = order.invoice_ids.filtered(lambda move: move.move_type == "out_invoice")
        residual = invoice.amount_residual
        state = invoice.payment_state
        payments = invoice.matched_payment_ids.ids
        payment_count = self.env["account.payment"].search_count([])
        self._sale_mirror(4101, "merchant-plain", amount=95.0, fee=2.86, discount=5.0, original=100.0)
        first = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        second = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        self.assertEqual(first["processed"], 1)
        self.assertEqual(second["processed"], 1)
        campaign = self._campaign("4101")
        commission = self._commission("4101")
        self.assertEqual(len(campaign), 1)
        self.assertEqual(len(commission), 1)
        self.assertEqual(campaign.direction, "clearing")
        self.assertAlmostEqual(campaign.amount, 5.0)
        self.assertAlmostEqual(commission.amount, 2.86)
        recon = self.env["shopify.paymob.reconciliation"].search([("paymob_transaction_ref", "=", "4101")])
        self.assertAlmostEqual(recon.paymob_caf_amount, 0.0)
        self.assertAlmostEqual(recon.net_settlement_amount, 92.14)
        self.assertAlmostEqual(order.paymob_net_settlement, 92.14)
        self.assertAlmostEqual(order.shopify_net_received, 77.77)
        self.assertAlmostEqual(order.shopify_gateway_fee, 7.0)
        self.assertNotAlmostEqual(order.paymob_net_settlement, order.shopify_net_received)
        config = self.env["shopify.finance.config"]._get_for_company(self.company)
        self._assert_clearing_entry(campaign, config.paymob_discount_account_id, config.paymob_clearing_account_id)
        self._assert_clearing_entry(commission, config.paymob_commission_account_id, config.paymob_clearing_account_id)
        self.assertEqual(invoice.amount_residual, residual)
        self.assertEqual(invoice.payment_state, state)
        self.assertEqual(invoice.matched_payment_ids.ids, payments)
        self.assertEqual(self.env["account.payment"].search_count([]), payment_count)
        self.assertFalse(self.env["account.move"].search([("move_type", "=", "out_refund"), ("invoice_origin", "=", order.name)]))

    def test_caf_is_separate_from_campaign(self):
        order = self._import(991102, "merchant-caf")
        self._sale_mirror(
            4102, "merchant-caf", amount=115.0, fee=2.86, discount=5.0, original=120.0, caf=20.0
        )
        self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        campaign = self._campaign("4102")
        recon = self.env["shopify.paymob.reconciliation"].search([("paymob_transaction_ref", "=", "4102")])
        self.assertAlmostEqual(campaign.amount, 5.0)
        self.assertNotAlmostEqual(campaign.amount, 100.0 - 115.0)
        self.assertAlmostEqual(recon.paymob_caf_amount, 20.0)
        self.assertAlmostEqual(recon.gross_amount, 115.0)
        self.assertAlmostEqual(recon.paymob_discount_amount, 5.0)
        self.assertAlmostEqual(recon.net_settlement_amount, 92.14)
        self.assertAlmostEqual(order.paymob_caf_amount, 20.0)
        self.assertAlmostEqual(order.paymob_discount_amount, 5.0)

    def test_shopify_discount_stays_out_of_paymob_campaign(self):
        payload = self._payload(991103, "merchant-both", amount="90.00")
        payload["total_discounts"] = "10.00"
        payload["total_line_items_price"] = "100.00"
        payload["subtotal_price"] = "90.00"
        payload["line_items"][0]["price"] = "100.00"
        payload["line_items"][0]["total_discount"] = "10.00"
        self.env["stock.quant"]._update_available_quantity(self.product, self.stock_location, 5)
        ok, err = self.svc.import_shopify_order(self.store, payload)
        self.assertTrue(ok, err)
        order = self.env["sale.order"].search([("shopify_order_id", "=", "991103")], limit=1)
        self._sale_mirror(4103, "merchant-both", amount=85.5, fee=2.0, discount=4.5, original=90.0)
        self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        campaign = self._campaign("4103")
        self.assertAlmostEqual(campaign.amount, 4.5)
        self.assertNotAlmostEqual(campaign.amount, 10.0)
        self.assertAlmostEqual(order.paymob_discount_amount, 4.5)

    def test_missing_reference_kickback_and_cashback_create_no_adjustment(self):
        before = self.env["shopify.financial.adjustment"].search_count([])
        self._mirror(4104, "merchant-missing")
        self._mirror(4105, False, amount=141.22)
        self._mirror(4106, False, amount=2.0)
        summary = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        self.assertEqual(summary["processed"], 3)
        for ref in ("4104", "4105", "4106"):
            row = self.env["shopify.paymob.reconciliation"].search([("paymob_transaction_ref", "=", ref)])
            self.assertEqual(row.sync_status, "unmatched")
            self.assertFalse(row.adjustment_ids)
        self.assertEqual(self.env["shopify.financial.adjustment"].search_count([]), before)

    def test_missing_cutoff_still_blocks_campaign_generation(self):
        self.env["ir.config_parameter"].sudo().search([("key", "=", PARAM)]).unlink()
        self._sale_mirror(4107, "merchant-blocked", amount=95.0, fee=2.0, discount=5.0, original=100.0)
        summary = self.env["shopify.paymob.reconciliation"].sync_from_paymob_mirror()
        self.assertTrue(summary["blocked"])
        self.assertEqual(summary["processed"], 0)
        self.assertFalse(self._campaign("4107"))
