# -*- coding: utf-8 -*-
"""Pure tests for services/shipping_amounts.py."""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "shipping_amounts.py")
_spec = importlib.util.spec_from_file_location("shipping_amounts", os.path.abspath(_PATH))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class TestShippingAmounts(unittest.TestCase):
    def test_no_discount(self):
        self.assertEqual(m.shipping_amounts({"price": "50.00"}), (50.0, 0.0, 50.0))

    def test_discounted_price_only(self):
        self.assertEqual(m.shipping_amounts({"price": "50.00", "discounted_price": "20.00"}), (50.0, 30.0, 20.0))

    def test_allocations_only(self):
        ship = {"price": "50.00", "discounted_price": "50.00",
                "discount_allocations": [{"amount": "50.00"}]}
        self.assertEqual(m.shipping_amounts(ship), (50.0, 50.0, 0.0))

    def test_both_describe_same_discount_not_doubled(self):
        ship = {"price": "50.00", "discounted_price": "40.00",
                "discount_allocations": [{"amount_set": {"shop_money": {"amount": "10.00"}}}]}
        self.assertEqual(m.shipping_amounts(ship), (50.0, 10.0, 40.0))

    def test_discount_capped_at_gross(self):
        ship = {"price": "10.00", "discount_allocations": [{"amount": "15.00"}]}
        self.assertEqual(m.shipping_amounts(ship), (10.0, 10.0, 0.0))


if __name__ == "__main__":
    unittest.main()
