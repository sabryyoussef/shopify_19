# -*- coding: utf-8 -*-
"""Pure tests: order-level discount fallback with zero-priced (gift) lines.

Stubs odoo.tools.float_round so services/discount_normalizer.py loads without Odoo.
"""
import importlib.util
import os
import sys
import types
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "discount_normalizer.py")
_NAME = "discount_normalizer_pure"


def _load():
    # Temporarily stub odoo.tools; restore sys.modules so other pure tests are unaffected.
    saved = {k: sys.modules.get(k) for k in ("odoo", "odoo.tools")}
    odoo = types.ModuleType("odoo")
    tools = types.ModuleType("odoo.tools")
    tools.float_round = lambda value, precision_digits=2: round(value, precision_digits)
    odoo.tools = tools
    sys.modules.update({"odoo": odoo, "odoo.tools": tools})
    try:
        spec = importlib.util.spec_from_file_location(_NAME, os.path.abspath(_PATH))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[_NAME] = mod  # dataclasses need the module registered
        spec.loader.exec_module(mod)
        return mod
    finally:
        for k, v in saved.items():
            if v is None:
                sys.modules.pop(k, None)
            else:
                sys.modules[k] = v


m = _load()


def _payload(prices, total_discounts):
    return {
        "total_discounts": total_discounts,
        "line_items": [
            {"id": i + 1, "quantity": 1, "price": p} for i, p in enumerate(prices)
        ],
    }


class TestGiftLineRemainder(unittest.TestCase):
    def test_remainder_not_lost_on_trailing_gift_line(self):
        plan = m.DiscountNormalizer().normalize(_payload([100, 100, 100, 0], "10.00"))
        shares = [i["_odoo_order_discount_share"] for i in plan.line_items]
        self.assertEqual(shares[3], 0.0)
        self.assertAlmostEqual(sum(shares), 10.0, places=6)
        # every share is representable as a discount pct on its line
        recovered = sum(
            plan.discount_pct_for_line(i) / 100.0 * float(i["price"]) for i in plan.line_items
        )
        self.assertAlmostEqual(recovered, 10.0, places=6)

    def test_no_gift_unchanged(self):
        plan = m.DiscountNormalizer().normalize(_payload([100, 200], "30.00"))
        self.assertEqual([i["_odoo_order_discount_share"] for i in plan.line_items], [10.0, 20.0])


if __name__ == "__main__":
    unittest.main()
