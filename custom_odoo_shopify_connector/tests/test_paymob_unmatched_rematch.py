# -*- coding: utf-8 -*-
"""Deterministic rematching for Paymob rows missing sale_order_id."""
import json

from odoo.tests import tagged

from .test_paymob_safety_gate import TestPaymobExternalPaymentMatch


@tagged("post_install", "-at_install", "paymob_rematch", "paymob_safety")
class TestPaymobUnmatchedRematch(TestPaymobExternalPaymentMatch):
    def test_merchant_only_in_mirror_json_hydrates_and_matches(self):
        order = self._import(991201, "hydrated-payment-ref")
        payload = {
            "amount_cents": 10000,
            "order": {"merchant_order_id": "hydrated-payment-ref"},
        }
        txn = self._mirror(5001, False, amount=100.0)
        txn.write({"raw_json": json.dumps(payload), "merchant_order_id": False})
        self.env.flush_all()
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 5001,
                "gross_amount": 100.0,
                "fee_amount": 0.0,
                "net_amount": 100.0,
                "success": True,
                "mirror_id": txn.id,
                "raw_json": json.dumps(payload),
            },
            source="paymob_mirror",
        )
        rec.write(
            {
                "merchant_order_ref": False,
                "sale_order_id": False,
                "sync_status": "unmatched",
                "match_reason": False,
            }
        )
        summary = self.env["shopify.paymob.reconciliation"].rematch_unmatched()
        rec.invalidate_recordset()
        self.assertEqual(summary["matched"], 1)
        self.assertEqual(rec.sale_order_id, order)
        self.assertEqual(rec.merchant_order_ref, "hydrated-payment-ref")
        self.assertEqual(rec.match_reason, "matched:shopify_payment_id")

    def test_dry_run_does_not_persist_match(self):
        order = self._import(991202, "dry-run-payment-ref")
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 5002,
                "merchant_order_id": "dry-run-payment-ref",
                "gross_amount": 50.0,
                "fee_amount": 0.0,
                "net_amount": 50.0,
                "success": True,
            }
        )
        rec.write({"sale_order_id": False, "sync_status": "unmatched"})
        summary = self.env["shopify.paymob.reconciliation"].rematch_unmatched(dry_run=True)
        rec.invalidate_recordset()
        self.assertEqual(summary["matched"], 1)
        self.assertFalse(rec.sale_order_id)
        self.env["shopify.paymob.reconciliation"].rematch_unmatched()
        rec.invalidate_recordset()
        self.assertEqual(rec.sale_order_id, order)

    def test_paymob_order_id_never_matches_sale_order_name(self):
        """Paymob order ids must not be treated as Odoo order numbers."""
        self._import(991203, "real-payment-ref")
        rec = self.env["shopify.paymob.reconciliation"].ingest_transaction(
            {
                "paymob_id": 5003,
                "paymob_order_id": "991203",
                "gross_amount": 10.0,
                "fee_amount": 0.0,
                "net_amount": 10.0,
                "success": True,
            }
        )
        self.assertEqual(rec.sync_status, "unmatched")