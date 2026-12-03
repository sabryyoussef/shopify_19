# -*- coding: utf-8 -*-
"""Pure-unit tests for reusable Shopify write allowlist guards."""

import unittest

from odoo.addons.custom_odoo_shopify_connector.services.shopify_write_allowlist import (
    ShopifyWriteAllowlistError,
    assert_exact_sku_targets,
    assert_max_target_count,
    assert_store_identity,
    assert_target_allowlisted,
    assert_variant_gid_targets,
    dry_run_plan,
    normalize_variant_id,
    reject_empty_allowlist,
    reject_wildcard_value,
    require_before_state_for_rollback,
    verify_remote_inventory_state,
)


class TestShopifyWriteAllowlist(unittest.TestCase):
    def test_reject_empty(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            reject_empty_allowlist([])
        self.assertEqual(ctx.exception.code, "BLOCKED_UAT_ALLOWLIST_UNRESOLVED")

    def test_reject_wildcard(self):
        with self.assertRaises(ShopifyWriteAllowlistError):
            reject_wildcard_value("sku", "SHP-*")

    def test_sku_count_mismatch(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            assert_exact_sku_targets(["A", "B"], ["A"])
        self.assertEqual(ctx.exception.code, "BLOCKED_UAT_ALLOWLIST_UNRESOLVED")

    def test_duplicate_sku(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            assert_exact_sku_targets(["A", "B"], ["A", "A"])
        self.assertEqual(ctx.exception.code, "BLOCKED_DUPLICATE_SKU_MAPPING")

    def test_variant_gid_ok(self):
        assert_variant_gid_targets(
            ["111", "gid://shopify/ProductVariant/222"],
            ["111", "222"],
        )

    def test_missing_variant_gid(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            normalize_variant_id("")
        self.assertEqual(ctx.exception.code, "BLOCKED_UAT_ALLOWLIST_UNRESOLVED")
        with self.assertRaises(ShopifyWriteAllowlistError):
            normalize_variant_id("gid://shopify/ProductVariant/")

    def test_max_count(self):
        with self.assertRaises(ShopifyWriteAllowlistError):
            assert_max_target_count(7, 6)

    def test_store_mismatch(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            assert_store_identity("shop-a.myshopify.com", "shop-b.myshopify.com")
        self.assertEqual(ctx.exception.code, "BLOCKED_SHOPIFY_STORE_IDENTITY_MISMATCH")

    def test_non_allowlisted_target(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            assert_target_allowlisted(
                sku="OUTSIDER",
                approved_skus=["A", "B"],
            )
        self.assertEqual(ctx.exception.code, "BLOCKED_UAT_ALLOWLIST_UNRESOLVED")

    def test_dry_run_no_mutation_flag(self):
        plan = dry_run_plan(
            approved_skus=["A"],
            resolved_skus=["A"],
            approved_variant_ids=["111"],
            resolved_variant_ids=["111"],
            intended_actions={"A": "deny_zero_inventory"},
        )
        self.assertFalse(plan["mutates_remote"])
        self.assertEqual(plan["mode"], "dry_run")

    def test_rollback_requires_before_state(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            require_before_state_for_rollback(None)
        self.assertEqual(ctx.exception.code, "BLOCKED_CONNECTOR_GUARD_FAILURE")
        with self.assertRaises(ShopifyWriteAllowlistError):
            require_before_state_for_rollback({"variant_id": "1"})

    def test_verify_remote_policy_drift(self):
        with self.assertRaises(ShopifyWriteAllowlistError) as ctx:
            verify_remote_inventory_state(
                {"inventory_policy": "continue", "inventory_quantity": 0}
            )
        self.assertEqual(ctx.exception.code, "BLOCKED_REMOTE_STATE_DRIFT")


if __name__ == "__main__":
    unittest.main()
