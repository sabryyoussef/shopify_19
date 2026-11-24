# -*- coding: utf-8 -*-
"""Regression: Paymob commission/campaign autopost only on valid live ingest."""
import datetime

from odoo.tests import tagged

from .test_izone_finance import IzoneFinanceCommon

MIN_PARAM = "shopify.paymob_recon.min_paymob_id"


@tagged("post_install", "-at_install", "paymob_autopost")
class TestPaymobAutopost(IzoneFinanceCommon):
    def setUp(self):
        super().setUp()
        self.Recon = self.env["shopify.paymob.reconciliation"]
        self.env["ir.config_parameter"].sudo().set_param(MIN_PARAM, "5000")
        self.config.write(
            {"auto_generate_adjustments": True, "auto_post_adjustments": True}
        )

    def _ingest(self, ref, txn_id, amount, fee=0.0, source="paymob_mirror"):
        return self.Recon.ingest_transaction(
            {
                "paymob_id": txn_id,
                "merchant_order_id": ref,
                "amount": amount,
                "fee_amount": fee,
                "success": True,
                "pending": False,
                "transaction_type": "sale",
                "transaction_date": "2026-09-20 22:30:00",
                "raw_json": {"id": txn_id, "amount_cents": int(amount * 100)},
            },
            source=source,
        )

    def test_live_ingest_posts_valid_transaction(self):
        order = self._order("AP1001")
        rec = self._ingest("AP1001", "9001", order.amount_total, fee=4.5)
        commission = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(commission.move_id.state, "posted")
        self.assertEqual(commission.state, "done")

    def test_manual_generate_stays_draft_despite_auto_post_config(self):
        order = self._order("AP1002")
        rec = self._ingest("AP1002", "9002", order.amount_total, fee=3.0, source="manual")
        commission = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(commission.move_id.state, "draft")
        rec.action_generate_adjustments()
        self.assertEqual(commission.move_id.state, "draft")

    def test_below_minimum_boundary_never_posts(self):
        order = self._order("AP1003")
        rec = self._ingest("AP1003", "1000", order.amount_total, fee=2.0)
        commission = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_commission")
        self.assertEqual(commission.move_id.state, "draft")

    def test_campaign_clearing_posts_on_live_ingest(self):
        order = self._order("AP1004", price=100.0)
        rec = self._ingest("AP1004", "9004", 95.0, fee=2.0)
        campaign = rec.adjustment_ids.filtered(lambda a: a.category == "paymob_discount")
        self.assertTrue(campaign)
        self.assertEqual(campaign.move_id.state, "posted")

    def test_idempotent_second_ingest_does_not_duplicate_moves(self):
        order = self._order("AP1005")
        rec = self._ingest("AP1005", "9005", order.amount_total, fee=1.5)
        key = rec.adjustment_ids.filtered(
            lambda a: a.category == "paymob_commission"
        ).idempotency_key
        self._ingest("AP1005", "9005", order.amount_total, fee=1.5)
        self.assertEqual(len(self._moves_for_key(key)), 1)