# -*- coding: utf-8 -*-
"""Pure tests for Paymob commission/campaign autopost eligibility."""
import importlib.util
import os
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, "..", "..", "services", "izone_finance_core.py")
_spec = importlib.util.spec_from_file_location("izone_finance_core", _CORE)
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


class TestPaymobAutopostCore(unittest.TestCase):
    def _txn(self, **kw):
        base = dict(
            transaction_type="sale",
            success=True,
            pending=False,
            sync_status="matched",
            has_sale_order=True,
            paymob_transaction_ref="9001",
            minimum_paymob_id=5000,
        )
        base.update(kw)
        return core.paymob_autopost_transaction_eligible(**base)

    def test_parse_minimum_paymob_id(self):
        self.assertIsNone(core.parse_minimum_paymob_id(None))
        self.assertIsNone(core.parse_minimum_paymob_id("abc"))
        self.assertIsNone(core.parse_minimum_paymob_id("0"))
        self.assertEqual(core.parse_minimum_paymob_id(" 1500 "), 1500)

    def test_transaction_eligible_only_above_boundary(self):
        self.assertTrue(self._txn())
        self.assertFalse(self._txn(paymob_transaction_ref="5000"))
        self.assertFalse(self._txn(paymob_transaction_ref="100"))
        self.assertFalse(self._txn(minimum_paymob_id=None))
        self.assertFalse(self._txn(success=False))
        self.assertFalse(self._txn(pending=True))
        self.assertFalse(self._txn(sync_status="unmatched"))
        self.assertFalse(self._txn(has_sale_order=False))

    def test_adjustment_campaign_and_commission(self):
        txn_ok = True
        self.assertTrue(
            core.paymob_autopost_adjustment_eligible(
                category=core.CAT_PAYMOB_DISCOUNT,
                direction="clearing",
                amount=5.0,
                transaction_eligible=txn_ok,
            )
        )
        self.assertFalse(
            core.paymob_autopost_adjustment_eligible(
                category=core.CAT_PAYMOB_DISCOUNT,
                direction="review",
                amount=5.0,
                transaction_eligible=txn_ok,
            )
        )
        self.assertTrue(
            core.paymob_autopost_adjustment_eligible(
                category=core.CAT_PAYMOB_COMMISSION,
                direction="expense",
                amount=2.5,
                transaction_eligible=txn_ok,
            )
        )
        self.assertFalse(
            core.paymob_autopost_adjustment_eligible(
                category=core.CAT_SHIPPING_DIFF,
                direction="cost_increase",
                amount=10.0,
                transaction_eligible=txn_ok,
            )
        )
        self.assertFalse(
            core.paymob_autopost_adjustment_eligible(
                category=core.CAT_PAYMOB_COMMISSION,
                direction="expense",
                amount=0.0,
                transaction_eligible=txn_ok,
            )
        )