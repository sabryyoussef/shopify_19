"""Phase A discount enrichment tests — flag-gated; no live data mutation."""

import json
from pathlib import Path

from odoo.tests.common import TransactionCase
from odoo.tools import float_compare

from ..services.discount_flags import (
    FLAG_METADATA,
    FLAG_PHASE_A,
    FLAG_UPDATE_NORMALIZER,
    set_flag,
)
from ..services.discount_normalizer import DiscountNormalizer
from ..services.order_service import OrderService
from ..services.order_update_service import OrderUpdateService


FIXTURE_DIR = Path(__file__).parent / "fixtures" / "discounts"


def _load_fixture(name):
    path = FIXTURE_DIR / name
    data = json.loads(path.read_text())
    # Fixtures are already sanitized order slices; wrap as full-enough payload.
    return data


class TestDiscountPhaseA(TransactionCase):
    def setUp(self):
        super().setUp()
        set_flag(self.env, FLAG_PHASE_A, True)
        set_flag(self.env, FLAG_METADATA, True)
        set_flag(self.env, FLAG_UPDATE_NORMALIZER, True)
        self.store = self.env["shopify.store"].sudo().create(
            {
                "name": "Discount Phase A Store",
                "shop_url": "https://discount-phase-a.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "auto_create_product_if_not_found": True,
                "order_edit_sync_mode": "confirmed",
                "use_odoo_sequence": True,
            }
        )
        self.service = OrderService(self.env)

    def _import(self, payload):
        self.service.reset_discount_plan()
        return self.service.create_order_from_payload(payload, self.store)

    def test_01_normalizer_manual_not_automatic(self):
        plan = DiscountNormalizer().normalize(
            {
                "total_discounts": "10.00",
                "discount_applications": [
                    {
                        "type": "manual",
                        "value": "10.0",
                        "value_type": "percentage",
                        "target_type": "line_item",
                    }
                ],
                "line_items": [
                    {
                        "id": 1,
                        "price": "100.00",
                        "quantity": 1,
                        "discount_allocations": [
                            {"amount": "10.00", "discount_application_index": 0}
                        ],
                    }
                ],
            }
        )
        self.assertIn("manual", plan.source_tags)
        self.assertNotIn("automatic", plan.source_tags)
        self.assertEqual(plan.applications[0].application_type, "manual")

    def test_02_coupon_code_persisted(self):
        payload = {
            "id": 92001,
            "name": "#PA92001",
            "email": "pa@example.com",
            "currency": "EGP",
            "customer": {"id": 92001, "email": "pa@example.com", "first_name": "A", "last_name": "B"},
            "financial_status": "pending",
            "total_discounts": "30.00",
            "total_price": "70.00",
            "discount_codes": [{"code": "SAVE30"}],
            "discount_applications": [
                {
                    "type": "discount_code",
                    "code": "SAVE30",
                    "value": "30.0",
                    "value_type": "percentage",
                    "target_type": "line_item",
                    "allocation_method": "across",
                    "target_selection": "all",
                }
            ],
            "line_items": [
                {
                    "id": 920011,
                    "variant_id": 920011,
                    "sku": "PA-COUPON",
                    "name": "Coupon Item",
                    "price": "100.00",
                    "quantity": 1,
                    "discount_allocations": [
                        {
                            "amount": "30.00",
                            "discount_application_index": 0,
                            "amount_set": {
                                "shop_money": {"amount": "30.00", "currency_code": "EGP"},
                                "presentment_money": {"amount": "30.00", "currency_code": "EGP"},
                            },
                        }
                    ],
                }
            ],
            "shipping_lines": [],
        }
        order = self._import(payload)
        self.assertIn("coupon", order.shopify_discount_source or "")
        self.assertIn("SAVE30", order.shopify_discount_code_list or "")
        self.assertEqual(len(order.shopify_discount_application_ids), 1)
        app = order.shopify_discount_application_ids[:1]
        self.assertEqual(app.code, "SAVE30")
        self.assertEqual(app.application_type, "discount_code")
        line = order.order_line.filtered(lambda l: l.product_id.default_code == "PA-COUPON")
        self.assertAlmostEqual(line.discount, 30.0, places=2)
        self.assertAlmostEqual(line.shopify_line_discount_amount, 30.0, places=2)
        self.assertEqual(float_compare(order.amount_untaxed, 70.0, precision_digits=2), 0)
        self.assertTrue(order.shopify_discount_allocation_ids)
        # No loyalty reward lines
        if "reward_id" in order.order_line._fields:
            self.assertFalse(order.order_line.filtered(lambda l: l.reward_id))

    def test_03_stacked_allocations_blended_pct(self):
        fixture = _load_fixture("automatic_coupon_single_7114225156292.json")
        payload = dict(fixture)
        payload["id"] = 92002
        payload["name"] = "#PA92002"
        payload["email"] = "stack@example.com"
        payload["customer"] = {
            "id": 92002,
            "email": "stack@example.com",
            "first_name": "S",
            "last_name": "T",
        }
        delivery = self.env["product.product"].create(
            {"name": "Delivery Stack", "type": "service", "list_price": 0.0}
        )
        self.store.delivery_product_id = delivery.id
        for i, li in enumerate(payload.get("line_items") or []):
            li["id"] = 920020 + i
            li["variant_id"] = 920020 + i
            li["sku"] = "PA-STACK-%s" % i
            li["name"] = li.get("title") or li.get("name") or "Stack Item"
        for s in payload.get("shipping_lines") or []:
            s.setdefault("id", 1)
        order = self._import(payload)
        self.assertIn("automatic", order.shopify_discount_source or "")
        self.assertIn("coupon", order.shopify_discount_source or "")
        self.assertIn("AM30", order.shopify_discount_code_list or "")
        self.assertEqual(len(order.shopify_discount_application_ids), 2)
        product_lines = order.order_line.filtered(
            lambda l: l.shopify_line_item_id and l.discount > 0
        )
        self.assertTrue(product_lines)
        line = product_lines[:1]
        self.assertAlmostEqual(line.discount, 58.0, places=2)
        self.assertAlmostEqual(line.shopify_line_discount_amount, 574.2, places=2)
        allocs = order.shopify_discount_allocation_ids.filtered(
            lambda a: a.shopify_line_item_id == line.shopify_line_item_id
            and a.target_kind == "product_line"
        )
        self.assertEqual(len(allocs), 2)
        self.assertEqual(
            float_compare(order.amount_total, float(fixture["total_price"]), precision_digits=2),
            0,
        )

    def test_04_order_level_fallback(self):
        payload = {
            "id": 92003,
            "name": "#PA92003",
            "email": "fb@example.com",
            "currency": "EGP",
            "customer": {"id": 92003, "email": "fb@example.com", "first_name": "F", "last_name": "B"},
            "total_discounts": "20.00",
            "total_price": "180.00",
            "discount_applications": [],
            "line_items": [
                {
                    "id": 920031,
                    "variant_id": 920031,
                    "sku": "PA-FB-A",
                    "name": "A",
                    "price": "100.00",
                    "quantity": 1,
                    "total_discount": "0.00",
                },
                {
                    "id": 920032,
                    "variant_id": 920032,
                    "sku": "PA-FB-B",
                    "name": "B",
                    "price": "100.00",
                    "quantity": 1,
                    "total_discount": "0.00",
                },
            ],
        }
        order = self._import(payload)
        lines = order.order_line.filtered(lambda l: l.shopify_line_item_id)
        self.assertEqual(len(lines), 2)
        self.assertAlmostEqual(sum(lines.mapped("shopify_line_discount_amount")), 20.0, places=2)
        self.assertEqual(float_compare(order.amount_untaxed, 180.0, precision_digits=2), 0)

    def test_05_update_idempotent_metadata(self):
        payload = {
            "id": 92004,
            "name": "#PA92004",
            "email": "upd@example.com",
            "currency": "EGP",
            "customer": {"id": 92004, "email": "upd@example.com", "first_name": "U", "last_name": "P"},
            "total_discounts": "10.00",
            "discount_applications": [
                {
                    "type": "automatic",
                    "title": "Auto 10%",
                    "value": "10.0",
                    "value_type": "percentage",
                    "target_type": "line_item",
                }
            ],
            "line_items": [
                {
                    "id": 920041,
                    "variant_id": 920041,
                    "sku": "PA-UPD",
                    "name": "Upd",
                    "price": "100.00",
                    "quantity": 1,
                    "discount_allocations": [
                        {"amount": "10.00", "discount_application_index": 0}
                    ],
                }
            ],
        }
        order = self._import(payload)
        app_count = len(order.shopify_discount_application_ids)
        alloc_count = len(order.shopify_discount_allocation_ids)
        # Re-sync same payload
        upd = OrderUpdateService(self.env)
        upd.update_order_from_payload(order, payload, self.store)
        self.assertEqual(len(order.shopify_discount_application_ids), app_count)
        self.assertEqual(len(order.shopify_discount_allocation_ids), alloc_count)
        line = order.order_line.filtered(lambda l: l.product_id.default_code == "PA-UPD")
        self.assertAlmostEqual(line.discount, 10.0, places=2)
        self.assertAlmostEqual(line.shopify_line_discount_amount, 10.0, places=2)

    def test_06_shipping_discount_separate(self):
        payload = {
            "id": 92005,
            "name": "#PA92005",
            "email": "ship@example.com",
            "currency": "EGP",
            "customer": {"id": 92005, "email": "ship@example.com", "first_name": "S", "last_name": "H"},
            "total_discounts": "50.00",
            "discount_applications": [
                {
                    "type": "discount_code",
                    "code": "FREESHIP",
                    "value": "50.0",
                    "value_type": "fixed_amount",
                    "target_type": "shipping_line",
                }
            ],
            "line_items": [
                {
                    "id": 920051,
                    "variant_id": 920051,
                    "sku": "PA-SHIP",
                    "name": "Ship Item",
                    "price": "100.00",
                    "quantity": 1,
                    "total_discount": "0.00",
                }
            ],
            "shipping_lines": [
                {
                    "id": 1,
                    "title": "Standard",
                    "price": "50.00",
                    "discounted_price": "0.00",
                    "discount_allocations": [
                        {"amount": "50.00", "discount_application_index": 0}
                    ],
                }
            ],
        }
        # Need delivery product for shipping line creation
        delivery = self.env["product.product"].create(
            {"name": "Delivery PA", "type": "service", "list_price": 0.0}
        )
        self.store.delivery_product_id = delivery.id
        order = self._import(payload)
        product_line = order.order_line.filtered(lambda l: l.product_id.default_code == "PA-SHIP")
        self.assertAlmostEqual(product_line.discount, 0.0, places=2)
        self.assertAlmostEqual(order.shopify_shipping_discount_amount, 50.0, places=2)
        ship_allocs = order.shopify_discount_allocation_ids.filtered(
            lambda a: a.target_kind == "shipping"
        )
        self.assertTrue(ship_allocs)

    def test_07_flag_off_skips_metadata(self):
        set_flag(self.env, FLAG_PHASE_A, False)
        set_flag(self.env, FLAG_METADATA, False)
        self.service = OrderService(self.env)
        payload = {
            "id": 92006,
            "name": "#PA92006",
            "email": "off@example.com",
            "currency": "EGP",
            "customer": {"id": 92006, "email": "off@example.com", "first_name": "O", "last_name": "F"},
            "total_discounts": "10.00",
            "discount_applications": [
                {"type": "manual", "value": "10.0", "value_type": "percentage", "target_type": "line_item"}
            ],
            "line_items": [
                {
                    "id": 920061,
                    "variant_id": 920061,
                    "sku": "PA-OFF",
                    "name": "Off",
                    "price": "100.00",
                    "quantity": 1,
                    "discount_allocations": [{"amount": "10.00", "discount_application_index": 0}],
                }
            ],
        }
        order = self._import(payload)
        # Legacy classification collapses manual+target into automatic
        self.assertIn("automatic", order.shopify_discount_source or "")
        self.assertFalse(order.shopify_discount_application_ids)
        line = order.order_line.filtered(lambda l: l.product_id.default_code == "PA-OFF")
        self.assertAlmostEqual(line.discount, 10.0, places=2)

    def test_08_bxgy_fixture_totals(self):
        fixture = _load_fixture("automatic_multi_7087956754628.json")
        payload = dict(fixture)
        payload["id"] = 92007
        payload["name"] = "#PA92007"
        payload["email"] = "bxgy@example.com"
        payload["customer"] = {
            "id": 92007,
            "email": "bxgy@example.com",
            "first_name": "B",
            "last_name": "X",
        }
        for i, li in enumerate(payload.get("line_items") or []):
            li["id"] = 920070 + i
            li["variant_id"] = 920070 + i
            li["sku"] = "PA-BXGY-%s" % i
            li["name"] = li.get("title") or li.get("name") or "BXGY Item"
        for s in payload.get("shipping_lines") or []:
            s.setdefault("id", 1)
        delivery = self.env["product.product"].create(
            {"name": "Delivery BXGY", "type": "service", "list_price": 0.0}
        )
        self.store.delivery_product_id = delivery.id
        order = self._import(payload)
        self.assertIn("manual", order.shopify_discount_source or "")
        self.assertIn("automatic", order.shopify_discount_source or "")
        self.assertEqual(
            float_compare(order.amount_total, float(fixture["total_price"]), precision_digits=2),
            0,
        )
        free_lines = order.order_line.filtered(
            lambda l: l.shopify_line_item_id and abs(l.discount - 100.0) < 0.01
        )
        self.assertTrue(free_lines)
