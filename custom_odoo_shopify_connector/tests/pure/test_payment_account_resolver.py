# -*- coding: utf-8 -*-
import importlib.util
import os
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, "..", "..", "services", "izone_finance_core.py")
_core_spec = importlib.util.spec_from_file_location("izone_finance_core", _CORE)
core = importlib.util.module_from_spec(_core_spec)
_core_spec.loader.exec_module(core)
services_pkg = types.ModuleType("services")
services_pkg.izone_finance_core = core
sys.modules["services"] = services_pkg
sys.modules["services.izone_finance_core"] = core

_RESOLVER = os.path.join(_HERE, "..", "..", "services", "payment_account_resolver.py")
_resolver_name = "services.payment_account_resolver"
_spec = importlib.util.spec_from_file_location(_resolver_name, _RESOLVER)
resolver = importlib.util.module_from_spec(_spec)
resolver.__package__ = "services"
sys.modules[_resolver_name] = resolver
_spec.loader.exec_module(resolver)


class TestPaymentAccountResolver(unittest.TestCase):
    def test_classify_cod(self):
        self.assertEqual(resolver.classify_gateway("cod", "cash_on_delivery"), resolver.PAY_COD)

    def test_classify_paymob(self):
        self.assertEqual(
            resolver.classify_gateway("online", "paymob"), resolver.PAY_PAYMOB
        )

    def test_mixed_requires_review(self):
        rows = [
            {"gateway_type": "cod", "payment_code": "cod"},
            {"gateway_type": "online", "payment_code": "card"},
        ]
        method, status, _reason = resolver.classify_order_payments(rows)
        self.assertEqual(method, resolver.PAY_MIXED)
        self.assertEqual(status, resolver._RESOLUTION_REVIEW)

    def test_resolve_cod_collection_from_config(self):
        cfg = {"cod_collection_account_id": 53, "paymob_clearing_account_id": 52}
        res = resolver.resolve_collection_account_id(resolver.PAY_COD, cfg)
        self.assertEqual(res["status"], resolver._RESOLUTION_OK)
        self.assertEqual(res["account_id"], 53)

    def test_unknown_payment_review(self):
        ctx = resolver.build_order_payment_context(
            finance_config={},
            gateway_rows=[],
            shopify_gateway_name="mystery_wallet",
        )
        self.assertEqual(ctx["status"], resolver._RESOLUTION_REVIEW)


if __name__ == "__main__":
    unittest.main()