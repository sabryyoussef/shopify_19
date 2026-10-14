# -*- coding: utf-8 -*-
"""Pure tests for services/refund_plan.py."""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "refund_plan.py")
_spec = importlib.util.spec_from_file_location("refund_plan", os.path.abspath(_PATH))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class TestRefundPlan(unittest.TestCase):
    def test_status_refund_id_deterministic(self):
        self.assertEqual(m.status_refund_id(123), m.status_refund_id("123"))
        with self.assertRaises(ValueError):
            m.status_refund_id("")

    def test_refunds_array_wins(self):
        self.assertEqual(m.order_payload_refund_action("refunded", True, True), "per_refund")

    def test_status_only_reversal_once(self):
        self.assertEqual(m.order_payload_refund_action("refunded", False, False), "full_reversal")
        self.assertEqual(m.order_payload_refund_action("REFUNDED", False, True), "none")

    def test_partial_or_other_status_no_guess(self):
        for st in ("partially_refunded", "paid", "", None):
            self.assertEqual(m.order_payload_refund_action(st, False, False), "none")


class TestPlanCreditAmount(unittest.TestCase):
    def test_first_full(self):
        self.assertEqual(m.plan_credit_amount(100, 0), ("full", 100.0))
        self.assertEqual(m.plan_credit_amount(100, 0, 100), ("full", 100.0))

    def test_after_partial_only_remaining(self):
        self.assertEqual(m.plan_credit_amount(100, 30), ("amount", 70.0))
        self.assertEqual(m.plan_credit_amount(100, 30, 20), ("amount", 20.0))

    def test_nothing_left(self):
        self.assertEqual(m.plan_credit_amount(100, 100), ("none", 0.0))
        self.assertEqual(m.plan_credit_amount(100, 100, 5), ("none", 0.0))

    def test_exceeds_goes_to_review(self):
        self.assertEqual(m.plan_credit_amount(100, 30, 80), ("exceeds", 70.0))

    def test_refund_transactions_amount(self):
        payload = {"transactions": [{"kind": "refund", "status": "success", "amount": "12.50"},
                                    {"kind": "refund", "status": "failure", "amount": "99"},
                                    {"kind": "sale", "amount": "100"}]}
        self.assertEqual(m.refund_transactions_amount(payload), 12.5)
        self.assertIsNone(m.refund_transactions_amount({}))


if __name__ == "__main__":
    unittest.main()
