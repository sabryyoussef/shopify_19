# -*- coding: utf-8 -*-
import importlib.util
import os
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, "..", "..", "services", "izone_finance_core.py")
_spec = importlib.util.spec_from_file_location("izone_finance_core", _CORE)
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


class TestPostaShippingFeeCore(unittest.TestCase):
    def test_full_fee_even_when_equal_expected(self):
        adj = core.select_posta_shipping_fee_adjustment(actual_fee=50.0, invoice_total=1000.0)
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj[0]["category"], core.CAT_POSTA_SHIPPING_FEE)
        self.assertEqual(adj[0]["amount"], 50.0)
        self.assertEqual(adj[0]["direction"], core.POSTA_DIR_EXPENSE)

    def test_scenario_c_skip(self):
        adj = core.select_posta_shipping_fee_adjustment(
            actual_fee=50.0, fee_already_settled=True
        )
        self.assertEqual(adj[0]["direction"], core.POSTA_DIR_SETTLED)

    def test_scenario_b_accrual(self):
        adj = core.select_posta_shipping_fee_adjustment(
            actual_fee=45.0, expense_accrued=True
        )
        self.assertEqual(adj[0]["direction"], core.POSTA_DIR_ACCRUAL)

    def test_entry_accounts_scenario_a(self):
        debit, credit = core.posta_shipping_fee_entry_accounts(
            core.POSTA_DIR_EXPENSE,
            {"shipping_expense_account_id": 125},
            53,
        )
        self.assertEqual(debit, 125)
        self.assertEqual(credit, 53)


if __name__ == "__main__":
    unittest.main()