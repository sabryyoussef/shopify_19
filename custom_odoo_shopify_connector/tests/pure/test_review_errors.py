# -*- coding: utf-8 -*-
"""Pure tests for services/review_errors.py."""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "review_errors.py")
_spec = importlib.util.spec_from_file_location("review_errors", os.path.abspath(_PATH))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class TestReviewErrors(unittest.TestCase):
    def test_codes_detected(self):
        self.assertEqual(m.review_code(ValueError("ambiguous_product_sku sku=X")), "ambiguous_product_sku")
        self.assertEqual(m.review_code("archived_product_sku sku=Y"), "archived_product_sku")
        self.assertEqual(m.review_code("Shopify API error 503: busy"), "")
        self.assertEqual(m.review_code(None), "")

    def test_review_never_retries(self):
        self.assertEqual(m.failure_vals("x", 0, 5, "ambiguous_product_sku"), ("failed", True, False))

    def test_transient_retries_then_fails(self):
        self.assertEqual(m.failure_vals("x", 1, 5, ""), ("pending", False, True))
        self.assertEqual(m.failure_vals("x", 5, 5, ""), ("failed", False, False))


if __name__ == "__main__":
    unittest.main()
