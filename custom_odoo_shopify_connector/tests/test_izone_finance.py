# -*- coding: utf-8 -*-
"""Odoo regression tests for the iZone finance / reconciliation features.

Tagged ``izone_finance``. Must be run on a NON-production database only, e.g.:

    odoo-bin -c <non-prod.conf> -d <non-prod-db> -u custom_odoo_shopify_connector \
        --test-enable --test-tags /custom_odoo_shopify_connector:izone_finance --stop-after-init
"""
import base64

from odoo.exceptions import UserError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


class IzoneFinanceCommon(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.store = cls.env["shopify.store"].sudo().create(
            {
                "name": "iZone Finance Test Store",
                "shop_url": "https://izone-finance-test.myshopify.com",
                "access_token": "dummy",
                "active": True,
            }
        )
        cls.partner = cls.env["res.partner"].create({"name": "iZone Customer"})
        cls.product = cls.env["product.product"].create(
            {"name": "iZone Widget", "type": "consu", "list_price": 100.0, "invoice_policy": "order"}
        )
        cls.ship_product = cls.env["product.product"].create(
            {"name": "iZone Shipping", "type": "service", "list_price": 50.0, "invoice_policy": "order"}
        )
        cls.store.delivery_product_id = cls.ship_product.id

        cls.journal_sale = cls.env["account.journal"].search(
            [("type", "=", "sale"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.journal_purchase = cls.env["account.journal"].search(
            [("type", "=", "purchase"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.vendor = cls.env["res.partner"].create({"name": "iZone Legacy Vendor"})

        existing_config = cls.env["shopify.finance.config"].sudo()._get_for_company(cls.company)
        if not existing_config:

            def account(code, name, account_type):
                return cls.env["account.account"].create(
                    {"code": code, "name": name, "account_type": account_type}
                )

            cls.acc_discount = account("IZ6101", "Paymob discount", "expense")
            cls.acc_commission = account("IZ6102", "Paymob commission", "expense")
            cls.acc_clearing = account("IZ1103", "Paymob clearing", "asset_current")
            cls.acc_ship_exp = account("IZ6104", "Shipping expense", "expense")
            cls.acc_ship_pay = account("IZ2105", "Carrier payable", "liability_current")
            cls.acc_hist_sales = account("IZ4106", "Historical sales", "income")
            cls.acc_hist_exp = account("IZ6107", "Historical expense", "expense")
            cls.journal_misc = cls.env["account.journal"].create(
                {"name": "iZone Adjustments", "code": "IZADJ", "type": "general"}
            )

        cls._init_finance_config()

    @classmethod
    def _init_finance_config(cls):
        """Reuse company finance config when present (Training UAT DB); else create test config."""
        Config = cls.env["shopify.finance.config"].sudo()
        existing = Config._get_for_company(cls.company)
        if existing:
            cls.config = existing
            cls.acc_discount = existing.paymob_discount_account_id
            cls.acc_commission = existing.paymob_commission_account_id
            cls.acc_clearing = existing.paymob_clearing_account_id
            cls.acc_ship_exp = existing.shipping_expense_account_id
            cls.acc_ship_pay = existing.shipping_payable_account_id
            cls.acc_hist_sales = existing.historical_sales_account_id
            if not cls.acc_hist_sales:
                cls.acc_hist_sales = cls.env["account.account"].create(
                    {
                        "code": "UAT4106",
                        "name": "Historical sales (test fixture)",
                        "account_type": "income",
                    }
                )
            cls.acc_hist_exp = (
                cls.env["account.account"].search(
                    [("code", "=", "UAT6107"), ("company_ids", "in", cls.company.id)], limit=1
                )
                or cls.env["account.account"].search(
                    [("code", "=", "IZ6107"), ("company_ids", "in", cls.company.id)], limit=1
                )
            )
            if not cls.acc_hist_exp:
                cls.acc_hist_exp = cls.env["account.account"].create(
                    {
                        "code": "UAT6107",
                        "name": "Historical expense (test fixture)",
                        "account_type": "expense",
                    }
                )
            cls.journal_misc = existing.adjustment_journal_id
            cls.journal_sale = existing.historical_sales_journal_id or cls.env["account.journal"].search(
                [("type", "=", "sale"), ("company_id", "=", cls.company.id)], limit=1
            )
            cls.journal_purchase = existing.historical_purchase_journal_id or cls.env[
                "account.journal"
            ].search([("type", "=", "purchase"), ("company_id", "=", cls.company.id)], limit=1)
            if existing.historical_default_vendor_id:
                cls.vendor = existing.historical_default_vendor_id
            hist_patch = {}
            if not existing.historical_sales_account_id:
                hist_patch["historical_sales_account_id"] = cls.acc_hist_sales.id
            if not existing.historical_sales_journal_id:
                hist_patch["historical_sales_journal_id"] = cls.journal_sale.id
            if not existing.historical_default_customer_id:
                hist_patch["historical_default_customer_id"] = cls.partner.id
            if not existing.historical_purchase_journal_id:
                hist_patch["historical_purchase_journal_id"] = cls.journal_purchase.id
            if not existing.historical_default_vendor_id:
                hist_patch["historical_default_vendor_id"] = cls.vendor.id
            if hist_patch:
                existing.write(hist_patch)
            # Keep status assertions deterministic: ingest must leave matched/mismatch
            # until tests explicitly call action_generate_adjustments.
            if existing.auto_generate_adjustments:
                existing.write({"auto_generate_adjustments": False})
            return

        cls.config = Config.create(
            {
                "company_id": cls.company.id,
                "adjustment_journal_id": cls.journal_misc.id,
                "paymob_discount_account_id": cls.acc_discount.id,
                "paymob_commission_account_id": cls.acc_commission.id,
                "paymob_clearing_account_id": cls.acc_clearing.id,
                "shipping_expense_account_id": cls.acc_ship_exp.id,
                "shipping_payable_account_id": cls.acc_ship_pay.id,
                "historical_sales_journal_id": cls.journal_sale.id,
                "historical_sales_account_id": cls.acc_hist_sales.id,
                "historical_default_customer_id": cls.partner.id,
                "historical_purchase_journal_id": cls.journal_purchase.id,
                "historical_default_vendor_id": cls.vendor.id,
                "auto_generate_adjustments": False,
            }
        )

    def _order(self, ref, price=100.0, shipping=0.0, invoice=True, **extra):
        vals = {
            "partner_id": self.partner.id,
            "shopify_order_id": "sid-%s" % ref,
            "shopify_instance_id": self.store.id,
            "client_order_ref": ref,
            "currency_id": self.company.currency_id.id,
        }
        vals.update(extra)
        order = self.env["sale.order"].create(vals)
        lines = [(self.product, price)]
        if shipping:
            lines.append((self.ship_product, shipping))
        for product, unit_price in lines:
            self.env["sale.order.line"].create(
                {
                    "order_id": order.id,
                    "product_id": product.id,
                    "product_uom_qty": 1,
                    "price_unit": unit_price,
                    "tax_ids": [(6, 0, [])],
                }
            )
        order.action_confirm()
        if invoice:
            move = order._create_invoices()
            move.write({"currency_id": order.currency_id.id})
            move.action_post()
        return order

    def _moves_for_key(self, key):
        return self.env["account.move"].search([("shopify_adjustment_key", "=", key)])


@tagged("post_install", "-at_install", "izone_finance")
class TestIzonePaymobReconciliation(IzoneFinanceCommon):
    def _ingest(self, order_ref, txn_id, amount, fee=0.0, **kw):
        order = self.env["sale.order"].search([("client_order_ref", "=", order_ref)], limit=1)
        vals = {
            "paymob_id": txn_id,
            "merchant_order_id": order_ref,
            "amount": amount,
            "currency_id": (order.currency_id or self.company.currency_id).id,
            "fee_amount": fee,
            "success": True,
            "pending": False,
            "transaction_type": "sale",
            "transaction_date": "2026-09-20 10:00:00",
            "raw_json": {"id": txn_id, "amount_cents": int(amount * 100)},
        }
        vals.update(kw)
        return self.env["shopify.paymob.reconciliation"].ingest_transaction(vals)

    def test_match_amounts_and_difference(self):
        order = self._order("PM1001")
        rec = self._ingest("PM1001", 9001, 95.0, fee=3.0)
        self.assertEqual(rec.sale_order_id, order)
        self.assertEqual(rec.original_amount, order.amount_total)
        self.assertAlmostEqual(rec.collected_amount, 95.0)
        self.assertAlmostEqual(rec.difference_amount, order.amount_total - 95.0)
        self.assertEqual(rec.sync_status, "mismatch")
        self.assertEqual(rec.paymob_transaction_ref, "9001")
        self.assertTrue(rec.raw_payload)
        cats = sorted(rec.adjustment_ids.mapped("category"))
        self.assertEqual(cats, ["paymob_commission", "paymob_discount"])

    def test_same_event_twice_is_idempotent(self):
        self._order("PM1002")
        first = self._ingest("PM1002", 9002, 90.0, fee=2.0)
        first.action_generate_adjustments()
        moves_before = self.env["account.move"].search_count([("shopify_adjustment_key", "!=", False)])
        second = self._ingest("PM1002", 9002, 90.0, fee=2.0)
        second.action_generate_adjustments()
        self.assertEqual(first, second)
        self.assertEqual(
            self.env["shopify.paymob.reconciliation"].search_count([("paymob_transaction_ref", "=", "9002")]), 1
        )
        self.assertEqual(len(second.adjustment_ids), 2)
        moves_after = self.env["account.move"].search_count([("shopify_adjustment_key", "!=", False)])
        self.assertEqual(moves_before, moves_after)

    def test_discount_credit_note_linked_and_not_duplicated(self):
        order = self._order("PM1003")
        rec = self._ingest("PM1003", 9003, 80.0)
        rec.action_generate_adjustments()
        adj = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount")
        self.assertEqual(adj.state, "done")
        credit = adj.move_id
        self.assertEqual(credit.move_type, "out_refund")
        self.assertEqual(credit.state, "draft")  # auto_post disabled by default
        self.assertAlmostEqual(credit.amount_total, order.amount_total - 80.0)
        self.assertEqual(credit.reversed_entry_id, order.invoice_ids[:1])
        self.assertEqual(credit.shopify_adjustment_key, "paymob:campaign:9003")
        self.assertIn("9003", credit.invoice_line_ids[:1].name)
        # rerun: no second credit note
        adj.action_generate_document()
        rec.action_rematch()
        rec.action_generate_adjustments()
        self.assertEqual(len(self._moves_for_key("paymob:campaign:9003")), 1)
        for posted in rec.adjustment_ids.mapped("move_id"):
            if posted.state != "posted":
                posted.action_post()
        rec.action_rematch()
        rec._update_reconciled_status()
        # Short Paymob collect (80) vs invoice (100): campaign document posted; unexplained gap remains mismatch.
        self.assertEqual(rec.sync_status, "mismatch")
        self.assertEqual(credit.state, "posted")

    def test_commission_entry(self):
        order = self._order("PM1004")
        rec = self._ingest("PM1004", 9004, order.amount_total, fee=4.5)
        self.assertEqual(rec.sync_status, "matched")
        adj = rec.adjustment_ids
        self.assertEqual(adj.category, "paymob_commission")
        adj.action_generate_document()
        entry = adj.move_id
        self.assertEqual(entry.move_type, "entry")
        debit = entry.line_ids.filtered(lambda l: l.debit)
        credit = entry.line_ids.filtered(lambda l: l.credit)
        self.assertEqual(debit.account_id, self.acc_commission)
        self.assertEqual(credit.account_id, self.acc_clearing)
        self.assertAlmostEqual(debit.debit, 4.5)
        entry.action_post()
        rec._update_reconciled_status()
        self.assertEqual(rec.sync_status, "reconciled")

    def test_commission_skipped_when_fee_already_modeled(self):
        order = self._order("PM1005", shopify_gateway_fee=3.0)
        payout_move = self.env["account.move"].create(
            {
                "move_type": "entry",
                "journal_id": self.journal_misc.id,
                "line_ids": [
                    (0, 0, {"name": "payout", "account_id": self.acc_clearing.id, "debit": 3.0, "credit": 0.0}),
                    (0, 0, {"name": "payout", "account_id": self.acc_commission.id, "debit": 0.0, "credit": 3.0}),
                ],
            }
        )
        payout_move.action_post()
        payout = self.env["shopify.paymob.payout"].create(
            {
                "paymob_transfer_id": 900509905,
                "status": "Successful",
                "amount_gross": 100.0,
                "amount_net": 97.0,
                "account_move_id": payout_move.id,
            }
        )
        self.env["shopify.paymob.payout.line"].create(
            {
                "payout_id": payout.id,
                "paymob_transaction_id": 9005,
                "sale_order_id": order.id,
                "fee_amount": 3.0,
            }
        )
        rec = self._ingest("PM1005", 9005, 100.0, fee=3.0)
        adj = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(adj.state, "skipped")
        adj.action_generate_document()
        self.assertFalse(adj.move_id)

    def test_unmatched_ambiguous_and_ignored(self):
        rec = self._ingest("NO-SUCH-ORDER", 9006, 10.0)
        self.assertEqual(rec.sync_status, "unmatched")
        self.assertFalse(rec.adjustment_ids)
        self._order("DUP77", invoice=False, shopify_order_id="sid-DUP77-a")
        self._order("DUP77", invoice=False, shopify_order_id="sid-DUP77-b")
        rec2 = self._ingest("DUP77", 9007, 10.0)
        self.assertEqual(rec2.sync_status, "ambiguous")
        self.assertFalse(rec2.sale_order_id)
        rec3 = self._ingest("PM1008", 9008, 10.0, success=False)
        self.assertEqual(rec3.sync_status, "ignored")

    def test_missing_configuration_marks_pending(self):
        self._order("PM1009")
        self.config.paymob_discount_account_id = False
        rec = self._ingest("PM1009", 9009, 50.0)
        adj = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount")
        adj.action_generate_document()
        self.assertEqual(adj.state, "pending_config")
        self.assertFalse(adj.move_id)

    def test_over_collection_needs_review(self):
        order = self._order("PM1010")
        rec = self._ingest("PM1010", 9010, order.amount_total + 5.0)
        adj = rec.adjustment_ids
        self.assertEqual(adj.state, "review")
        adj.action_generate_document()
        self.assertFalse(adj.move_id)

    def test_gross_fee_net_fully_reconciles_without_discount(self):
        """Order 1000, customer paid 1000, fee 25, net 975 → matched, commission only."""
        order = self._order("PM1011", price=1000.0)
        # Settlement-shaped payload: net + fee must reconstruct gross.
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 9011,
                "merchant_order_id": "PM1011",
                "net_amount": 975.0,
                "fee_amount": 25.0,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "transaction_date": "2026-09-20 10:00:00",
            }
        )
        self.assertEqual(rec.sale_order_id, order)
        self.assertAlmostEqual(rec.gross_amount, 1000.0)
        self.assertAlmostEqual(rec.commission_amount, 25.0)
        self.assertAlmostEqual(rec.net_settlement_amount, 975.0)
        self.assertAlmostEqual(rec.difference_amount, 0.0)
        self.assertEqual(rec.sync_status, "matched")
        cats = rec.adjustment_ids.mapped("category")
        self.assertEqual(cats, ["paymob_commission"])
        self.assertFalse(rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount"))
        rec.action_generate_adjustments()
        adj = rec.adjustment_ids
        self.assertEqual(adj.state, "done")
        entry = adj.move_id
        self.assertEqual(entry.move_type, "entry")
        self.assertAlmostEqual(entry.line_ids.filtered(lambda l: l.debit).debit, 25.0)
        self.assertEqual(entry.line_ids.filtered(lambda l: l.debit).account_id, self.acc_commission)
        self.assertEqual(entry.line_ids.filtered(lambda l: l.credit).account_id, self.acc_clearing)
        order.invalidate_recordset()
        self.assertAlmostEqual(order.paymob_gross_payment, 1000.0)
        self.assertAlmostEqual(order.paymob_fee_amount, 25.0)
        self.assertAlmostEqual(order.paymob_net_settlement, 975.0)
        entry.action_post()
        rec._update_reconciled_status()
        self.assertEqual(rec.sync_status, "reconciled")

    def test_amount_is_net_flag_reconstructs_gross(self):
        order = self._order("PM1012", price=1000.0)
        rec = self._ingest("PM1012", 9012, 975.0, fee=25.0, amount_is_net=True)
        self.assertAlmostEqual(rec.gross_amount, 1000.0)
        self.assertAlmostEqual(rec.net_settlement_amount, 975.0)
        self.assertEqual(rec.sync_status, "matched")
        self.assertEqual(rec.adjustment_ids.mapped("category"), ["paymob_commission"])

    def test_bare_net_as_amount_without_flag_is_treated_as_gross(self):
        """Regression: amount=975 + fee=25 WITHOUT amount_is_net / net_amount.

        Paymob Accept semantics treat ``amount`` as gross. Callers that hold
        only a net settlement MUST pass net_amount or amount_is_net=True.
        This documents the unsafe shape so it cannot silently "look correct".
        """
        order = self._order("PM1012B", price=1000.0)
        rec = self._ingest("PM1012B", 90122, 975.0, fee=25.0)
        self.assertAlmostEqual(rec.gross_amount, 975.0)
        self.assertAlmostEqual(rec.commission_amount, 25.0)
        self.assertAlmostEqual(rec.net_settlement_amount, 950.0)
        self.assertAlmostEqual(rec.difference_amount, 25.0)
        self.assertEqual(rec.sync_status, "mismatch")
        self.assertIn("paymob_discount", rec.adjustment_ids.mapped("category"))
        self.assertNotEqual(order.paymob_gross_payment, 1000.0)

    def test_mirror_caller_shape_gross_fee_net(self):
        """Exact production-facing caller: _values_from_mirror → ingest.

        Mirrors Paymob Accept semantics: amount=gross, fee, net=gross-fee.
        """
        order = self._order("PM1013", price=1000.0)
        if "paymob.sync.transaction" not in self.env or "paymob.sync.account" not in self.env:
            self.skipTest("petspot_paymob_sync not installed")
        Account = self.env["paymob.sync.account"].sudo()
        account = Account.search([("name", "=", "UAT Mirror Caller Test")], limit=1)
        if not account:
            account = Account.create(
                {
                    "name": "UAT Mirror Caller Test",
                    "company_id": self.company.id,
                    "use_mock_api": True,
                }
            )
        Txn = self.env["paymob.sync.transaction"].sudo()
        txn = Txn.search([("account_id", "=", account.id), ("paymob_id", "=", 88001000)], limit=1)
        if not txn:
            txn = Txn.create(
                {
                    "account_id": account.id,
                    "paymob_id": 88001000,
                    "merchant_order_id": "PM1013",
                    "transaction_date": "2026-09-29 22:00:00",
                    "amount": 1000.0,
                    "fee_amount": 25.0,
                    "net_amount": 975.0,
                    "success": True,
                    "pending": False,
                    "transaction_type": "sale",
                    "raw_json": '{"amount_cents": 100000, "fees": 25.0, "merchant_commission": 0}',
                }
            )
        Paymob = self.env["shopify.paymob.reconciliation"].sudo()
        vals = Paymob._values_from_mirror(txn)
        self.assertEqual(vals["amount"], 1000.0)
        self.assertEqual(vals["gross_amount"], 1000.0)
        self.assertEqual(vals["fee_amount"], 25.0)
        self.assertEqual(vals["net_amount"], 975.0)
        self.assertFalse(vals["amount_is_net"])
        rec = Paymob.ingest_transaction(vals, source="paymob_mirror")
        rec2 = Paymob.ingest_transaction(vals, source="paymob_mirror")
        self.assertEqual(rec, rec2)
        self.assertAlmostEqual(rec.gross_amount, 1000.0)
        self.assertAlmostEqual(rec.commission_amount, 25.0)
        self.assertAlmostEqual(rec.net_settlement_amount, 975.0)
        self.assertAlmostEqual(rec.difference_amount, 0.0)
        self.assertEqual(rec.sync_status, "matched")
        self.assertFalse(rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount"))
        self.assertEqual(rec.adjustment_ids.mapped("category"), ["paymob_commission"])
        rec.action_generate_adjustments()
        moves_before = self.env["account.move"].search_count(
            [("shopify_adjustment_key", "=", "paymob:commission:88001000")]
        )
        self.assertEqual(moves_before, 1)
        Paymob.ingest_transaction(vals, source="paymob_mirror")
        rec.action_generate_adjustments()
        self.assertEqual(
            self.env["account.move"].search_count(
                [("shopify_adjustment_key", "=", "paymob:commission:88001000")]
            ),
            1,
        )
        order.invalidate_recordset()
        self.assertAlmostEqual(order.paymob_gross_payment, 1000.0)
        self.assertAlmostEqual(order.paymob_fee_amount, 25.0)
        self.assertAlmostEqual(order.paymob_net_settlement, 975.0)

    def test_live_like_fees_field_via_mirror_parser(self):
        """Live payloads often have merchant_commission=0 and fees/accept_fees set."""
        from odoo.addons.petspot_paymob_sync.services import mock_api

        currency = self.env.company.currency_id
        vals = mock_api.transaction_vals_from_api(
            {
                "id": 88001001,
                "amount_cents": 100000,
                "merchant_commission": 0,
                "fees": 25.0,
                "accept_fees": 2500,
                "success": True,
                "pending": False,
                "is_refund": False,
                "is_void": False,
                "created_at": "2026-09-29T22:00:00+03:00",
                "order": {"id": 1, "merchant_order_id": "PM1014"},
                "source_data": {},
            },
            currency,
        )
        self.assertAlmostEqual(vals["amount"], 1000.0)
        self.assertAlmostEqual(vals["fee_amount"], 25.0)
        self.assertAlmostEqual(vals["net_amount"], 975.0)
        order = self._order("PM1014", price=1000.0)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": vals["paymob_id"],
                "merchant_order_id": "PM1014",
                "amount": vals["amount"],
                "fee_amount": vals["fee_amount"],
                "net_amount": vals["net_amount"],
                "gross_amount": vals["amount"],
                "success": True,
                "pending": False,
                "transaction_type": "sale",
            },
            source="paymob_mirror",
        )
        self.assertEqual(rec.sale_order_id, order)
        self.assertEqual(rec.sync_status, "matched")
        self.assertFalse(rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount"))
        self.assertAlmostEqual(rec.commission_amount, 25.0)

    def test_invoice_and_commission_move_show_paymob_breakdown(self):
        """Customer invoice + commission journal entry display SO Paymob amounts."""
        order = self._order("PM1015", price=1000.0)
        invoice = order.invoice_ids.filtered(
            lambda m: m.state == "posted" and m.move_type == "out_invoice"
        )[:1]
        self.assertTrue(invoice)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 9015,
                "merchant_order_id": "PM1015",
                "amount": 1000.0,
                "fee_amount": 25.0,
                "net_amount": 975.0,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
            }
        )
        rec.action_generate_adjustments()
        order.invalidate_recordset()
        invoice.invalidate_recordset()
        self.assertTrue(invoice.paymob_has_settlement)
        self.assertEqual(invoice.paymob_sale_order_id, order)
        self.assertEqual(invoice.paymob_reconciliation_id, rec)
        self.assertAlmostEqual(invoice.paymob_gross_payment, 1000.0)
        self.assertAlmostEqual(invoice.paymob_fee_amount, 25.0)
        self.assertAlmostEqual(invoice.paymob_net_settlement, 975.0)
        adj = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertTrue(adj.move_id)
        move = adj.move_id
        move.invalidate_recordset()
        self.assertEqual(move.shopify_adjustment_id, adj)
        self.assertEqual(move.paymob_reconciliation_id, rec)
        self.assertAlmostEqual(move.paymob_gross_payment, 1000.0)
        self.assertAlmostEqual(move.paymob_fee_amount, 25.0)
        self.assertAlmostEqual(move.paymob_net_settlement, 975.0)
        self.assertAlmostEqual(adj.paymob_gross_payment, 1000.0)
        self.assertAlmostEqual(adj.paymob_fee_amount, 25.0)
        self.assertAlmostEqual(adj.paymob_net_settlement, 975.0)
        action = invoice.action_open_paymob_reconciliation()
        self.assertEqual(action["res_id"], rec.id)

    def test_explicit_paymob_discount_and_refund_ceiling(self):
        """Invoice stays at 990. Discount 49.50 once. Fee is expense. Refund cap 940.50."""
        from odoo.addons.custom_odoo_shopify_connector.services import izone_finance_core as finance_core
        from odoo.addons.custom_odoo_shopify_connector.services.refund_sync_service import (
            RefundSyncService,
        )

        order = self._order("PM990", price=990.0)
        invoice = order.invoice_ids.filtered(lambda m: m.move_type == "out_invoice" and m.state == "posted")[:1]
        self.assertAlmostEqual(invoice.amount_total, 990.0)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 543590577,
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
        self.assertAlmostEqual(order.paymob_discount_amount, 49.50)
        self.assertAlmostEqual(order.paymob_gross_payment, 940.50)
        discounts = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount")
        fees = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(len(discounts), 1)
        self.assertAlmostEqual(discounts.amount, 49.50)
        self.assertEqual(discounts.direction, "clearing")
        self.assertEqual(len(fees), 1)
        self.assertAlmostEqual(fees.amount, 21.04)
        self.assertEqual(fees.direction, "expense")
        # Draft adjustments only. Do not generate the accounting documents here.
        self.assertFalse(discounts.move_id)
        self.assertFalse(fees.move_id)

        paid = rec.gross_amount
        discount = rec.paymob_discount_amount
        self.assertAlmostEqual(
            finance_core.customer_refund_amount(990.0, order_amount=990.0, amount_paid=paid, paymob_discount=discount),
            940.50,
        )
        self.assertAlmostEqual(
            finance_core.customer_refund_amount(198.0, order_amount=990.0, amount_paid=paid, paymob_discount=discount),
            188.10,
        )
        self.assertNotAlmostEqual(
            finance_core.customer_refund_amount(990.0, paymob_fee=rec.commission_amount),
            919.46,
        )
        service = RefundSyncService(self.env)
        refund_cap = finance_core.customer_refund_amount(
            990.0, order_amount=990.0, amount_paid=paid, paymob_discount=discount
        )
        credit = service._create_full_reversal(
            self.store, order, invoice, {"id": "rf-990"}, requested=refund_cap
        )
        self.assertAlmostEqual(credit.amount_total, 940.50)
        self.assertNotAlmostEqual(credit.amount_total, 990.0)
        self.assertNotAlmostEqual(credit.amount_total, 919.46)

    def test_paymob_discount_already_on_order_is_not_duplicated(self):
        order = self._order("PM940", price=940.50)
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 543590578,
                "merchant_order_id": "PM940",
                "amount": 940.50,
                "fee_amount": 21.04,
                "net_amount": 919.46,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "paymob_order_amount": 990.0,
                "paymob_discount_amount": 49.50,
            }
        )
        self.assertFalse(rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount"))
        fee = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(len(fee), 1)
        self.assertEqual(fee.direction, "expense")
        self.assertFalse(fee.move_id)


@tagged("post_install", "-at_install", "izone_finance")
class TestIzoneShippingAndUndelivered(IzoneFinanceCommon):
    def test_shipping_difference_increase_and_idempotent(self):
        order = self._order("SH2001", shipping=50.0, posta_tracking_ref="TRK-2001")
        ShipCost = self.env["shopify.shipping.cost.line"]
        line = ShipCost.record_actual_shipping_cost({"shipment_ref": "TRK-2001", "actual_fee": 65.0})
        self.assertEqual(line.sale_order_id, order)
        self.assertAlmostEqual(line.expected_shipping, 50.0)
        self.assertAlmostEqual(line.difference, 15.0)
        self.assertEqual(line.state, "diff")
        adj = line.adjustment_id
        self.assertEqual(adj.category, "shipping_diff")
        self.assertEqual(adj.direction, "cost_increase")
        line.action_generate_adjustment()
        self.assertEqual(line.state, "adjusted")
        entry = adj.move_id
        self.assertEqual(entry.line_ids.filtered(lambda l: l.debit).account_id, self.acc_ship_exp)
        # rerun the same statement row -> nothing new
        again = ShipCost.record_actual_shipping_cost({"shipment_ref": "TRK-2001", "actual_fee": 65.0})
        self.assertEqual(again, line)
        # keys are normalized to lower case by make_idempotency_key
        self.assertEqual(adj.idempotency_key, "shipping:bosta:trk-2001")
        self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 1)

    def test_shipping_decrease_and_no_diff(self):
        self._order("SH2002", shipping=50.0, posta_tracking_ref="TRK-2002")
        self._order("SH2003", shipping=50.0, posta_tracking_ref="TRK-2003")
        ShipCost = self.env["shopify.shipping.cost.line"]
        dec = ShipCost.record_actual_shipping_cost({"shipment_ref": "TRK-2002", "actual_fee": 40.0})
        self.assertEqual(dec.adjustment_id.direction, "cost_decrease")
        same = ShipCost.record_actual_shipping_cost({"shipment_ref": "TRK-2003", "actual_fee": 50.0})
        self.assertEqual(same.state, "no_diff")
        self.assertFalse(same.adjustment_id)
        unknown = ShipCost.record_actual_shipping_cost({"shipment_ref": "TRK-NOPE", "actual_fee": 50.0})
        self.assertEqual(unknown.state, "unmatched")

    def test_carrier_csv_dry_run_writes_nothing(self):
        self._order("SH2004", shipping=50.0, posta_tracking_ref="TRK-2004")
        ShipCost = self.env["shopify.shipping.cost.line"]
        csv_text = "shipment_ref,actual_fee\nTRK-2004,55\nTRK-2004,55\n,3\n"
        report = ShipCost.import_carrier_statement_csv(csv_text)
        self.assertTrue(report["dry_run"])
        self.assertEqual(report["rows"], 3)
        self.assertEqual(len(report["errors"]), 2)
        self.assertFalse(ShipCost.search([("shipment_ref", "=", "TRK-2004")]))
        report = ShipCost.import_carrier_statement_csv(csv_text, dry_run=False)
        self.assertEqual(report["recorded"], 1)
        self.assertEqual(ShipCost.search_count([("shipment_ref", "=", "TRK-2004")]), 1)

    def test_delivered_order_no_treatment(self):
        order = self._order("UD3001", shipping=50.0)
        order.posta_shipment_status = "delivered"
        self.assertEqual(order.izone_shipment_outcome, "delivered")
        result = order._izone_evaluate_undelivered_shipping()
        self.assertEqual(result[order.id]["action"], "none")
        self.assertFalse(order.izone_adjustment_ids)

    def test_failed_attempt_is_not_terminal(self):
        order = self._order("UD3002", shipping=50.0)
        order.posta_shipment_status = "failed"
        result = order._izone_evaluate_undelivered_shipping()
        self.assertEqual(result[order.id]["action"], "none")

    def test_returned_default_policy_flags_only(self):
        self.config.undelivered_policy = "flag_only"
        order = self._order("UD3003", shipping=50.0)
        order.posta_shipment_status = "returned"
        self.assertEqual(order.izone_shipment_outcome, "returned")
        result = order._izone_evaluate_undelivered_shipping()
        self.assertEqual(result[order.id]["action"], "flag")
        adj = order.izone_adjustment_ids
        self.assertEqual(adj.category, "undelivered_shipping")
        self.assertEqual(adj.state, "review")
        self.assertAlmostEqual(adj.amount, 50.0)
        self.assertFalse(adj.move_id)
        self.assertFalse(self._moves_for_key("undelivered:shipping:%s" % order.id))

    def test_undelivered_draft_credit_note_policy_and_no_duplicate(self):
        self.config.undelivered_policy = "draft_credit_note"
        order = self._order("UD3004", shipping=50.0)
        order.posta_shipment_status = "rejected"
        order._izone_evaluate_undelivered_shipping()
        adj = order.izone_adjustment_ids
        self.assertEqual(adj.state, "done")
        credit = adj.move_id
        self.assertEqual(credit.move_type, "out_refund")
        self.assertEqual(credit.state, "draft")  # never auto-posted
        self.assertAlmostEqual(credit.amount_total, 50.0)
        order._izone_evaluate_undelivered_shipping()
        order._izone_evaluate_undelivered_shipping()
        self.assertEqual(len(self._moves_for_key("undelivered:shipping:%s" % order.id)), 1)
        self.assertEqual(len(order.izone_adjustment_ids), 1)

    def test_collected_cod_is_flagged_not_credited(self):
        self.config.undelivered_policy = "draft_credit_note"
        order = self._order("UD3005", shipping=50.0)
        order.write({"posta_shipment_status": "returned", "posta_cod_collection_status": "collected"})
        result = order._izone_evaluate_undelivered_shipping()
        self.assertEqual(result[order.id]["action"], "flag")
        self.assertFalse(order.izone_adjustment_ids.move_id)

    def test_cancelled_with_full_reversal_needs_nothing(self):
        self.config.undelivered_policy = "draft_credit_note"
        order = self._order("UD3006", shipping=50.0)
        invoice = order.invoice_ids.filtered(lambda m: m.move_type == "out_invoice")
        reversal = invoice._reverse_moves(cancel=True)
        self.assertEqual(reversal.state, "posted")
        order.with_context(disable_cancel_warning=True)._action_cancel()
        self.assertEqual(order.izone_shipment_outcome, "cancelled")
        result = order._izone_evaluate_undelivered_shipping()
        self.assertEqual(result[order.id]["action"], "none")
        self.assertEqual(result[order.id]["reason"], "shipping_already_credited")

    def test_cancelled_without_invoice_needs_nothing(self):
        order = self._order("UD3007", shipping=50.0, invoice=False)
        order._action_cancel()
        result = order._izone_evaluate_undelivered_shipping()
        self.assertEqual(result[order.id]["reason"], "no_posted_invoice")

    def test_auto_evaluate_on_write_only_when_enabled(self):
        order = self._order("UD3008", shipping=50.0)
        order.posta_shipment_status = "returned"
        self.assertFalse(order.izone_adjustment_ids)
        self.config.undelivered_auto_evaluate = True
        order2 = self._order("UD3009", shipping=50.0)
        order2.posta_shipment_status = "returned"
        self.assertEqual(len(order2.izone_adjustment_ids), 1)


@tagged("post_install", "-at_install", "izone_finance")
class TestIzoneGiftBox(IzoneFinanceCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.warehouse = cls.env["stock.warehouse"].search([("company_id", "=", cls.company.id)], limit=1)
        cls.stock_loc = cls.warehouse.lot_stock_id
        cls.customer_loc = cls.env.ref("stock.stock_location_customers")
        cls.comp_a = cls.env["product.product"].create({"name": "Mug", "type": "consu", "is_storable": True})
        cls.comp_b = cls.env["product.product"].create({"name": "Coffee", "type": "consu", "is_storable": True})
        cls.box = cls.env["product.product"].create(
            {
                "name": "Gift Box",
                "type": "consu",
                "is_storable": False,
                "list_price": 300.0,
                "invoice_policy": "order",
                "izone_is_gift_box": True,
            }
        )
        cls.env["shopify.gift.box.component"].create(
            [
                {"gift_box_tmpl_id": cls.box.product_tmpl_id.id, "component_product_id": cls.comp_a.id, "quantity": 1},
                {"gift_box_tmpl_id": cls.box.product_tmpl_id.id, "component_product_id": cls.comp_b.id, "quantity": 2},
            ]
        )

    def _stock(self, product, qty):
        self.env["stock.quant"]._update_available_quantity(product, self.stock_loc, qty)

    def _qty(self, product):
        return product.with_context(location=self.stock_loc.id).qty_available

    def _picking(self, qty, src, dst, picking_type):
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": picking_type.id,
                "location_id": src.id,
                "location_dest_id": dst.id,
                "partner_id": self.partner.id,
                "move_ids": [
                    (
                        0,
                        0,
                        {
                            "product_id": self.box.id,
                            "product_uom_qty": qty,
                            "product_uom": self.box.uom_id.id,
                            "location_id": src.id,
                            "location_dest_id": dst.id,
                        },
                    )
                ],
            }
        )
        picking.action_confirm()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        return picking

    def _deliver(self, qty):
        picking = self._picking(qty, self.stock_loc, self.customer_loc, self.warehouse.out_type_id)
        picking.button_validate()
        return picking

    def test_one_box(self):
        self._stock(self.comp_a, 10)
        self._stock(self.comp_b, 10)
        picking = self._deliver(1)
        self.assertEqual(picking.state, "done")
        self.assertEqual(self._qty(self.comp_a), 9)
        self.assertEqual(self._qty(self.comp_b), 8)
        consumption = self.env["shopify.gift.box.consumption"].search([("origin_move_id", "in", picking.move_ids.ids)])
        self.assertEqual(len(consumption), 1)
        self.assertEqual(len(consumption.component_move_ids), 2)

    def test_multiple_boxes_via_sale_order(self):
        self._stock(self.comp_a, 10)
        self._stock(self.comp_b, 10)
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "order_line": [(0, 0, {"product_id": self.box.id, "product_uom_qty": 3, "price_unit": 300})],
            }
        )
        order.action_confirm()
        self.assertEqual(order.order_line.product_id, self.box)  # SO line stays the gift box
        picking = order.picking_ids
        self.assertTrue(picking)
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        picking.button_validate()
        self.assertEqual(self._qty(self.comp_a), 7)
        self.assertEqual(self._qty(self.comp_b), 4)
        consumption = self.env["shopify.gift.box.consumption"].search([("origin_move_id", "in", picking.move_ids.ids)])
        self.assertEqual(consumption.sale_line_id, order.order_line)
        self.assertEqual(consumption.box_qty, 3)

    def test_insufficient_component_stock_blocks(self):
        self._stock(self.comp_a, 10)
        self._stock(self.comp_b, 3)  # 2 boxes need 4
        picking = self._picking(2, self.stock_loc, self.customer_loc, self.warehouse.out_type_id)
        with self.assertRaises(UserError):
            picking.button_validate()
        self.assertEqual(self._qty(self.comp_a), 10)
        self.assertEqual(self._qty(self.comp_b), 3)

    def test_insufficient_allowed_when_policy_allow_negative(self):
        self.config.gift_box_insufficient_policy = "allow_negative"
        self._stock(self.comp_a, 10)
        self._stock(self.comp_b, 1)
        self._deliver(1)
        self.assertEqual(self._qty(self.comp_b), -1)

    def test_cancel_before_delivery_consumes_nothing(self):
        self._stock(self.comp_a, 5)
        self._stock(self.comp_b, 5)
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "order_line": [(0, 0, {"product_id": self.box.id, "product_uom_qty": 2, "price_unit": 300})],
            }
        )
        order.action_confirm()
        order._action_cancel()
        self.assertEqual(self._qty(self.comp_a), 5)
        self.assertEqual(self._qty(self.comp_b), 5)
        self.assertFalse(
            self.env["shopify.gift.box.consumption"].search([("origin_move_id", "in", order.picking_ids.move_ids.ids)])
        )

    def test_return_restores_components_once(self):
        self._stock(self.comp_a, 10)
        self._stock(self.comp_b, 10)
        self._deliver(2)
        self.assertEqual(self._qty(self.comp_a), 8)
        self.assertEqual(self._qty(self.comp_b), 6)
        return_type = self.warehouse.in_type_id
        ret = self._picking(2, self.customer_loc, self.stock_loc, return_type)
        ret.button_validate()
        self.assertEqual(self._qty(self.comp_a), 10)
        self.assertEqual(self._qty(self.comp_b), 10)
        # reprocessing the same moves must not move stock again
        ret.move_ids._izone_process_gift_box_components()
        self.assertEqual(self._qty(self.comp_a), 10)

    def test_no_double_deduction_on_reprocess(self):
        self._stock(self.comp_a, 10)
        self._stock(self.comp_b, 10)
        picking = self._deliver(1)
        picking.move_ids._izone_process_gift_box_components()
        picking.move_ids._izone_process_gift_box_components()
        self.assertEqual(self._qty(self.comp_a), 9)
        self.assertEqual(self._qty(self.comp_b), 8)
        self.assertEqual(
            self.env["shopify.gift.box.consumption"].search_count([("origin_move_id", "in", picking.move_ids.ids)]), 1
        )

    def test_gift_box_cannot_be_storable_and_components_validated(self):
        with self.assertRaises(ValidationError):
            self.box.product_tmpl_id.is_storable = True
        non_storable = self.env["product.product"].create({"name": "Card", "type": "consu", "is_storable": False})
        with self.assertRaises(ValidationError):
            self.env["shopify.gift.box.component"].create(
                {"gift_box_tmpl_id": self.box.product_tmpl_id.id, "component_product_id": non_storable.id, "quantity": 1}
            )

    def test_shopify_export_quantity_is_buildable_boxes(self):
        self._stock(self.comp_a, 5)
        self._stock(self.comp_b, 7)  # 7 // 2 = 3 boxes
        qty = self.env["shopify.stock.service"]._compute_base_quantity(self.box, self.store, location=self.stock_loc)
        self.assertEqual(qty, 3)


@tagged("post_install", "-at_install", "izone_finance")
class TestIzoneHistoricalImport(IzoneFinanceCommon):
    CSV = (
        "source_ref,date,amount,description\n"
        "H-1,2026-08-31,100,Last historical day\n"
        "H-2,2026-09-01,200,First September day\n"
        "H-3,2026-10-01,300,Out of scope\n"
        "H-1,2026-08-01,999,Duplicate in file\n"
    )

    def _batch(self, csv_text, **vals):
        values = {
            "name": "test",
            "kind": "sale",
            "source_system": "legacy_test",
            "source_file": base64.b64encode(csv_text.encode()),
            "source_filename": "sales.csv",
        }
        values.update(vals)
        return self.env["shopify.historical.import.batch"].create(values)

    def test_dry_run_creates_nothing_and_splits_periods(self):
        batch = self._batch(self.CSV)
        self.assertTrue(batch.dry_run)
        batch.action_run()
        self.assertEqual(batch.state, "planned")
        self.assertFalse(self.env["account.move"].search([("shopify_adjustment_key", "like", "hist:sale:legacy_test:")]))
        planned = batch.line_ids.filtered(lambda l: l.state == "planned")
        self.assertEqual(sorted(planned.mapped("period")), ["historical", "september_2026"])
        self.assertEqual(len(batch.line_ids.filtered(lambda l: l.state == "out_of_period")), 1)
        self.assertEqual(len(batch.line_ids.filtered(lambda l: l.state == "error")), 1)
        self.assertIn("DRY RUN", batch.report)

    def test_import_then_rerun_no_duplicates(self):
        batch = self._batch(self.CSV, dry_run=False)
        batch.action_run()
        moves = self.env["account.move"].search([("shopify_adjustment_key", "like", "hist:sale:legacy_test:")])
        self.assertEqual(len(moves), 2)
        self.assertTrue(all(m.state == "draft" and m.move_type == "out_invoice" for m in moves))
        self.assertTrue(any("[HIST<=2026-08]" in m.ref for m in moves))
        self.assertTrue(any("[SEP-2026]" in m.ref for m in moves))
        batch.action_run()
        batch2 = self._batch(self.CSV, dry_run=False)
        batch2.action_run()
        moves_after = self.env["account.move"].search([("shopify_adjustment_key", "like", "hist:sale:legacy_test:")])
        self.assertEqual(len(moves_after), 2)
        self.assertEqual(len(batch2.line_ids.filtered(lambda l: l.state == "duplicate")), 2)

    def test_september_only_filter(self):
        batch = self._batch(self.CSV, dry_run=False, period_filter="september_2026")
        batch.action_run()
        moves = self.env["account.move"].search([("shopify_adjustment_key", "like", "hist:sale:legacy_test:")])
        self.assertEqual(len(moves), 1)
        self.assertEqual(str(moves.invoice_date), "2026-09-01")

    def test_expenses_require_known_account(self):
        exp_code = self.acc_hist_exp.code
        csv_text = (
            "source_ref,date,amount,expense_account_code\n"
            "E-1,2026-07-15,50,%s\nE-2,2026-07-16,60,NOPE\n" % exp_code
        )
        batch = self._batch(csv_text, kind="expense", dry_run=False)
        batch.action_run()
        created = batch.line_ids.filtered(lambda l: l.state == "created")
        self.assertEqual(len(created), 1)
        self.assertEqual(created.move_id.move_type, "in_invoice")
        self.assertEqual(created.move_id.invoice_line_ids.account_id, self.acc_hist_exp)
        self.assertEqual(len(batch.line_ids.filtered(lambda l: l.state == "error")), 1)

    def test_missing_columns_rejected(self):
        batch = self._batch("ref,amount\nX,1\n")
        with self.assertRaises(UserError):
            batch.action_run()


@tagged("post_install", "-at_install", "izone_finance")
class TestIzoneClosingInventory(IzoneFinanceCommon):
    def test_dry_run_report_and_apply_blocked(self):
        warehouse = self.env["stock.warehouse"].search([("company_id", "=", self.company.id)], limit=1)
        loc = warehouse.lot_stock_id
        p1 = self.env["product.product"].create({"name": "Inv A", "type": "consu", "is_storable": True, "default_code": "IZ-INV-A"})
        p2 = self.env["product.product"].create({"name": "Inv B", "type": "consu", "is_storable": True, "default_code": "IZ-INV-B"})
        self.env["product.product"].create({"name": "Inv D1", "type": "consu", "is_storable": True, "default_code": "IZ-INV-D"})
        self.env["product.product"].create({"name": "Inv D2", "type": "consu", "is_storable": True, "default_code": "iz-inv-d "})
        p3 = self.env["product.product"].create({"name": "Inv C", "type": "consu", "is_storable": True, "default_code": "IZ-INV-C"})
        self.env["stock.quant"]._update_available_quantity(p1, loc, 10)
        self.env["stock.quant"]._update_available_quantity(p2, loc, 4)
        self.env["stock.quant"]._update_available_quantity(p3, loc, 5)
        # IZ-INV-C appears twice in the report -> reported, never adjusted
        csv_text = "sku,qty\nIZ-INV-A,7\nIZ-INV-B,4\nIZ-UNKNOWN,1\nIZ-INV-D,2\nIZ-INV-C,1\niz-inv-c,2\nIZ-INV-X,abc\n"
        batch = self.env["shopify.closing.inventory.batch"].create(
            {
                "location_id": loc.id,
                "count_date": "2026-10-31",
                "source_file": base64.b64encode(csv_text.encode()),
            }
        )
        batch.action_dry_run()
        self.assertEqual(batch.state, "planned")
        by_status = {s: batch.line_ids.filtered(lambda l, s=s: l.status == s) for s in set(batch.line_ids.mapped("status"))}
        self.assertEqual(by_status["adjust"].product_id, p1)
        self.assertEqual(by_status["adjust"].adjustment_qty, -3)
        self.assertEqual(by_status["no_change"].product_id, p2)
        self.assertEqual(by_status["unknown_sku"].sku, "IZ-UNKNOWN")
        self.assertTrue(by_status["duplicate_in_odoo"])
        self.assertEqual(len(by_status["duplicate_in_report"]), 2)
        self.assertFalse(batch.line_ids.filtered(lambda l: l.sku == "IZ-INV-C" and l.status == "adjust"))
        self.assertTrue(by_status["invalid"])
        # dry run changes no stock
        self.assertEqual(p1.with_context(location=loc.id).qty_available, 10)
        self.assertEqual(p3.with_context(location=loc.id).qty_available, 5)
        with self.assertRaises(UserError):
            batch.action_apply()
        self.assertEqual(p1.with_context(location=loc.id).qty_available, 10)
