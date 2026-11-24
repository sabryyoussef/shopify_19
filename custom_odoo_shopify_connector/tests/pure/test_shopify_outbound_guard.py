# -*- coding: utf-8 -*-
"""Pure tests for Shopify outbound guard (no Odoo DB)."""

import importlib.util
import os
import sys
import types
import unittest

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
GUARD_PATH = os.path.join(ROOT, "services", "shopify_outbound_guard.py")

if "odoo" not in sys.modules:
    odoo_mod = types.ModuleType("odoo")
    odoo_mod._ = lambda msg, *args, **kwargs: msg
    exc_mod = types.ModuleType("odoo.exceptions")

    class _UserError(Exception):
        pass

    exc_mod.UserError = _UserError
    odoo_mod.exceptions = exc_mod
    sys.modules["odoo"] = odoo_mod
    sys.modules["odoo.exceptions"] = exc_mod

_spec = importlib.util.spec_from_file_location("shopify_outbound_guard", GUARD_PATH)
_guard = importlib.util.module_from_spec(_spec)
assert _spec.loader is not None
_spec.loader.exec_module(_guard)

POLICY_FULL = _guard.POLICY_FULL
POLICY_INBOUND_ONLY = _guard.POLICY_INBOUND_ONLY
assert_shopify_outbound_allowed = _guard.assert_shopify_outbound_allowed
is_outbound_shopify_http_call = _guard.is_outbound_shopify_http_call
resolve_outbound_policy = _guard.resolve_outbound_policy
ShopifyOutboundMutationBlocked = _guard.ShopifyOutboundMutationBlocked


class TestShopifyOutboundGuardPure(unittest.TestCase):
    def test_get_is_not_outbound(self):
        self.assertFalse(is_outbound_shopify_http_call("GET", "/orders.json"))

    def test_post_is_outbound(self):
        self.assertTrue(is_outbound_shopify_http_call("POST", "/products.json", data={"product": {}}))

    def test_graphql_mutation_detected(self):
        self.assertTrue(
            is_outbound_shopify_http_call(
                "POST",
                "/graphql.json",
                data={"query": "mutation { productUpdate(input: {}) { product { id } } }"},
            )
        )

    def test_graphql_query_read(self):
        self.assertFalse(
            is_outbound_shopify_http_call(
                "POST",
                "/graphql.json",
                data={"query": "query { shop { name } }"},
            )
        )

    def test_odoo_test_policy_inbound_only(self):
        self.assertEqual(resolve_outbound_policy(dbname="odoo_test"), POLICY_INBOUND_ONLY)

    def test_izone_fresh_policy_full(self):
        self.assertEqual(resolve_outbound_policy(dbname="izone_fresh"), POLICY_FULL)

    def test_unknown_db_fail_closed(self):
        self.assertEqual(resolve_outbound_policy(dbname="mystery_db"), POLICY_INBOUND_ONLY)

    def test_block_mutation_on_odoo_test_before_network(self):
        class _Cr:
            dbname = "odoo_test"

        class _Env:
            cr = _Cr()

        with self.assertRaises(ShopifyOutboundMutationBlocked):
            assert_shopify_outbound_allowed(_Env(), "PUT", "/products/1.json", data={"product": {}})

    def test_allow_get_on_odoo_test(self):
        class _Cr:
            dbname = "odoo_test"

        class _Env:
            cr = _Cr()

        assert_shopify_outbound_allowed(_Env(), "GET", "/orders.json")

    def test_allow_mutation_on_production_db(self):
        class _Cr:
            dbname = "izone_fresh"

        class _Env:
            cr = _Cr()

        assert_shopify_outbound_allowed(_Env(), "POST", "/products.json", data={"product": {"title": "x"}})


if __name__ == "__main__":
    unittest.main(verbosity=2)
