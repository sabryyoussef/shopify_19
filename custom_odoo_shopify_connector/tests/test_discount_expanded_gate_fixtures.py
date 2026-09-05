"""Expanded-gate fixtures: pure order-level + shipping discounted_price scenarios.

Deterministic normalizer + metadata upsert tests (no Shopify write APIs).
"""

import json
from pathlib import Path

from odoo.tests.common import TransactionCase
from odoo.tools import float_compare, float_round

from ..services.discount_flags import (
    FLAG_BACKFILL,
    FLAG_METADATA,
    FLAG_PHASE_A,
    FLAG_UPDATE_NORMALIZER,
    set_flag,
)
from ..services.discount_metadata_service import DiscountMetadataService
from ..services.discount_normalizer import DiscountNormalizer


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "discounts"


def _load(name):
    return json.loads((FIXTURE_DIR / name).read_text())


class TestDiscountExpandedGateFixtures(TransactionCase):
    def setUp(self):
        super().setUp()
        set_flag(self.env, FLAG_PHASE_A, True)
        set_flag(self.env, FLAG_METADATA, True)
        set_flag(self.env, FLAG_UPDATE_NORMALIZER, False)
        set_flag(self.env, FLAG_BACKFILL, False)
        self.normalizer = DiscountNormalizer()
        self.meta = DiscountMetadataService(self.env)
        partner = self.env["res.partner"].create({"name": "Expanded Gate Partner"})
        self.order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "shopify_order_id": "expanded-gate-base",
            }
        )

    def _ensure_lines(self, payload):
        """Attach synthetic order lines keyed by shopify_line_item_id for mapping."""
        Product = self.env["product.product"]
        SOL = self.env["sale.order.line"]
        # wipe prior synthetic lines
        self.order.order_line.unlink()
        for item in payload.get("line_items") or []:
            prod = Product.create(
                {
                    "name": item.get("name") or item.get("sku") or "EG",
                    "default_code": item.get("sku") or False,
                    "list_price": float(item.get("price") or 0),
                    "type": "consu",
                }
            )
            SOL.create(
                {
                    "order_id": self.order.id,
                    "product_id": prod.id,
                    "name": prod.name,
                    "product_uom_qty": float(item.get("quantity") or 1),
                    "price_unit": float(item.get("price") or 0),
                    "shopify_line_item_id": str(item.get("id")),
                }
            )

    def _upsert_twice(self, payload):
        self._ensure_lines(payload)
        plan1 = self.normalizer.normalize(payload)
        self.meta.upsert_from_plan(self.order, plan1, money_fields=True)
        apps1 = len(self.order.shopify_discount_application_ids)
        allocs1 = len(self.order.shopify_discount_allocation_ids)
        plan2 = self.normalizer.normalize(payload)
        self.meta.upsert_from_plan(self.order, plan2, money_fields=True)
        apps2 = len(self.order.shopify_discount_application_ids)
        allocs2 = len(self.order.shopify_discount_allocation_ids)
        self.assertEqual(apps1, apps2)
        self.assertEqual(allocs1, allocs2)
        indexes = self.order.shopify_discount_application_ids.mapped("application_index")
        self.assertEqual(len(indexes), len(set(indexes)))
        keys = self.order.shopify_discount_allocation_ids.mapped("allocation_key")
        self.assertEqual(len(keys), len(set(keys)))
        if "reward_id" in self.order.order_line._fields:
            self.assertFalse(self.order.order_line.filtered(lambda l: l.reward_id))
        return plan1

    def test_01_order_level_fixed_multi_qty_rounding(self):
        payload = _load("order_level_fixed_multi_qty.json")
        plan = self._upsert_twice(payload)
        self.assertTrue(plan.used_order_level_fallback)
        self.assertEqual(float_compare(plan.shipping_discount_amount, 0.0, 2), 0)
        # 45 across line totals 100+100+100
        shares = [plan.line_amounts[str(i["id"])] for i in payload["line_items"]]
        self.assertEqual(float_compare(sum(shares), 45.0, 2), 0)
        self.assertEqual(len(self.order.shopify_discount_application_ids), 1)
        self.assertEqual(
            self.order.shopify_discount_application_ids.application_type, "discount_code"
        )
        self.assertIn("ORDER45", self.order.shopify_discount_code_list or "")
        product_allocs = self.order.shopify_discount_allocation_ids.filtered(
            lambda a: a.target_kind == "product_line"
        )
        self.assertEqual(len(product_allocs), 3)
        self.assertEqual(
            float_compare(sum(product_allocs.mapped("amount")), 45.0, 2), 0
        )

    def test_02_order_level_percent_tax_inclusive_flag(self):
        payload = _load("order_level_percent_tax_incl.json")
        plan = self._upsert_twice(payload)
        self.assertTrue(plan.used_order_level_fallback)
        self.assertTrue(all(i.get("_shopify_taxes_included") for i in plan.line_items))
        shares = [plan.line_amounts[str(i["id"])] for i in payload["line_items"]]
        self.assertEqual(float_compare(sum(shares), 30.0, 2), 0)
        self.assertEqual(shares[0], shares[1])
        self.assertIn("automatic", self.order.shopify_discount_source or "")

    def test_03_order_level_three_line_penny_rounding(self):
        payload = _load("order_level_rounding_three_lines.json")
        plan = self._upsert_twice(payload)
        shares = [plan.line_amounts[str(i["id"])] for i in payload["line_items"]]
        # last-line remainder: 3.33 + 3.33 + 3.34
        self.assertEqual(float_compare(sum(shares), 10.0, 2), 0)
        self.assertEqual(
            [float_round(s, 2) for s in shares],
            [3.33, 3.33, 3.34],
        )
        self.assertEqual(
            self.order.shopify_discount_application_ids.application_type, "manual"
        )

    def test_04_shipping_from_discounted_price_only(self):
        payload = _load("shipping_discounted_price_only.json")
        plan = self._upsert_twice(payload)
        self.assertFalse(plan.used_order_level_fallback)
        self.assertEqual(float_compare(plan.shipping_discount_amount, 40.0, 2), 0)
        self.assertEqual(float_compare(sum(plan.line_amounts.values()), 0.0, 2), 0)
        ship = self.order.shopify_discount_allocation_ids.filtered(
            lambda a: a.target_kind == "shipping"
        )
        product = self.order.shopify_discount_allocation_ids.filtered(
            lambda a: a.target_kind == "product_line"
        )
        self.assertEqual(len(ship), 1)
        self.assertFalse(product)
        self.assertEqual(float_compare(ship.amount, 40.0, 2), 0)
        self.assertTrue((ship.shopify_raw or {}).get("derived_from_discounted_price"))
        # product vs shipping separation on header
        self.assertEqual(
            float_compare(self.order.shopify_shipping_discount_amount, 40.0, 2), 0
        )
        self.assertEqual(
            float_compare(self.order.shopify_total_discounts, 40.0, 2), 0
        )

    def test_05_shipping_percent_with_product_allocation_separation(self):
        payload = _load("shipping_percent_with_product.json")
        plan = self._upsert_twice(payload)
        self.assertEqual(float_compare(plan.shipping_discount_amount, 35.0, 2), 0)
        self.assertEqual(
            float_compare(plan.line_amounts["930041"], 20.0, 2), 0
        )
        # total_discounts 55 = 20 product + 35 ship
        explained = float_round(
            plan.line_amounts["930041"] + plan.shipping_discount_amount, 2
        )
        self.assertEqual(float_compare(explained, 55.0, 2), 0)
        self.assertEqual(float_compare(plan.unallocated_discount, 0.0, 2), 0)
        ship = self.order.shopify_discount_allocation_ids.filtered(
            lambda a: a.target_kind == "shipping"
        )
        product = self.order.shopify_discount_allocation_ids.filtered(
            lambda a: a.target_kind == "product_line"
        )
        self.assertEqual(len(ship), 1)
        self.assertEqual(len(product), 1)
        self.assertEqual(len(self.order.shopify_discount_application_ids), 2)
        self.assertIn("COMBO", self.order.shopify_discount_code_list or "")
        self.assertIn("automatic", self.order.shopify_discount_source or "")
        self.assertIn("coupon", self.order.shopify_discount_source or "")
        # tax-inclusive flag preserved on plan lines
        self.assertTrue(plan.line_items[0].get("_shopify_taxes_included"))

    def test_06_tax_exclusive_order_level_flag(self):
        payload = _load("order_level_fixed_multi_qty.json")
        plan = self.normalizer.normalize(payload)
        self.assertFalse(any(i.get("_shopify_taxes_included") for i in plan.line_items))
