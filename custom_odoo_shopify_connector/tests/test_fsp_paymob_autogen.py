# -*- coding: utf-8 -*-
"""FIX-SHIPPING-PAYMOB: Auto-generate Adjustment Documents ON, Auto-post OFF.

Generated documents stay draft, use the configured accounts/journal, carry the
idempotency key, are dated from the Paymob transaction date, and re-running the
reconciliation / generation never creates a second document."""
import datetime

from odoo.tests import tagged

from .test_izone_finance import IzoneFinanceCommon


@tagged("post_install", "-at_install", "fsp_paymob")
class TestFspPaymobAutoGenerate(IzoneFinanceCommon):
    def setUp(self):
        super().setUp()
        self.config.write({"auto_generate_adjustments": True, "auto_post_adjustments": False})
        self.Recon = self.env["shopify.paymob.reconciliation"]

    def _ingest(self, ref, txn_id, amount, fee=0.0, date="2026-09-20 22:30:00"):
        return self.Recon.ingest_transaction(
            {
                "paymob_id": txn_id,
                "merchant_order_id": ref,
                "amount": amount,
                "fee_amount": fee,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "transaction_date": date,
                "raw_json": {"id": txn_id, "amount_cents": int(amount * 100)},
            }
        )

    def test_commission_auto_generated_draft_and_idempotent(self):
        order = self._order("FSP1001")
        rec = self._ingest("FSP1001", 770001, order.amount_total, fee=4.5)
        adj = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(adj.state, "done")
        move = adj.move_id
        self.assertEqual(move.state, "draft", "auto-post is off")
        self.assertEqual(move.move_type, "entry")
        self.assertEqual(move.journal_id, self.config.adjustment_journal_id)
        debit = move.line_ids.filtered(lambda l: l.debit)
        credit = move.line_ids.filtered(lambda l: l.credit)
        self.assertEqual(debit.account_id, self.config.paymob_commission_account_id)
        self.assertEqual(credit.account_id, self.config.paymob_clearing_account_id)
        self.assertAlmostEqual(debit.debit, 4.5)
        self.assertAlmostEqual(credit.credit, 4.5)
        # dated from the Paymob transaction date (UTC calendar date of the datetime)
        self.assertEqual(move.date, datetime.date(2026, 9, 20))
        self.assertEqual(move.shopify_adjustment_key, adj.idempotency_key)
        self.assertIn(adj.idempotency_key, move.ref)
        self.assertEqual(rec.sync_status, "reconciled")
        # re-runs: same event, rematch, manual generate, document generate
        again = self._ingest("FSP1001", 770001, order.amount_total, fee=4.5)
        self.assertEqual(again, rec)
        rec.action_rematch()
        rec.action_generate_adjustments()
        adj.action_generate_document()
        self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 1)
        # a later different fee for the same transaction never rewrites the document
        self._ingest("FSP1001", 770001, order.amount_total, fee=9.0)
        self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 1)
        self.assertAlmostEqual(adj.move_id.line_ids.filtered(lambda l: l.debit).debit, 4.5)

    def test_discount_and_commission_both_draft(self):
        order = self._order("FSP1002")
        rec = self._ingest("FSP1002", 770002, 80.0, fee=2.0)
        by_cat = {a.category: a for a in rec.adjustment_ids}
        self.assertEqual(set(by_cat), {"paymob_commission", "paymob_discount"})
        for adj in by_cat.values():
            self.assertEqual(adj.state, "done")
            self.assertEqual(adj.move_id.state, "draft")
            self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 1)
        disc = by_cat["paymob_discount"]
        self.assertEqual(disc.direction, "clearing")
        # direction "clearing": journal entry Dr campaign discount / Cr Paymob clearing
        self.assertEqual(disc.move_id.move_type, "entry")
        d_line = disc.move_id.line_ids.filtered(lambda l: l.debit)
        c_line = disc.move_id.line_ids.filtered(lambda l: l.credit)
        self.assertEqual(d_line.account_id, self.config.paymob_discount_account_id)
        self.assertEqual(c_line.account_id, self.config.paymob_clearing_account_id)
        self.assertAlmostEqual(d_line.debit, abs(disc.amount))
        self.assertAlmostEqual(disc.amount, order.amount_total - 80.0)
        rec.action_generate_adjustments()
        for adj in by_cat.values():
            self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 1)

    def test_missing_configuration_stays_pending_without_document(self):
        self.config.write({"paymob_commission_account_id": False})
        order = self._order("FSP1003")
        rec = self._ingest("FSP1003", 770003, order.amount_total, fee=3.0)
        adj = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(adj.state, "pending_config")
        self.assertFalse(adj.move_id)
        self.assertFalse(self._moves_for_key(adj.idempotency_key))
