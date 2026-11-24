# -*- coding: utf-8 -*-
"""Pure tests for services/tax_rate.py."""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "tax_rate.py")
_spec = importlib.util.spec_from_file_location("tax_rate", os.path.abspath(_PATH))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class TestShopifyRatePercent(unittest.TestCase):
    def test_float_artifacts_removed(self):
        self.assertNotEqual(0.14 * 100.0, 14.0)  # the underlying problem
        self.assertEqual(m.shopify_rate_percent([{"rate": 0.14}]), 14.0)
        self.assertEqual(m.shopify_rate_percent([{"rate": 0.15}]), 15.0)

    def test_multiple_lines_summed(self):
        self.assertEqual(m.shopify_rate_percent([{"rate": 0.05}, {"rate": 0.09975}]), 14.975)

    def test_bad_or_missing_rates(self):
        self.assertEqual(m.shopify_rate_percent([{"rate": "x"}, {}, None]), 0.0)
        self.assertEqual(m.shopify_rate_percent(None), 0.0)


if __name__ == "__main__":
    unittest.main()
