# -*- coding: utf-8 -*-
"""Training inbound-only guard — transport boundary tests."""

from unittest.mock import patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.custom_odoo_shopify_connector.services.shopify_api import ShopifyAPI
from odoo.addons.custom_odoo_shopify_connector.services.shopify_outbound_guard import (
    ShopifyOutboundMutationBlocked,
)


def _training_env_stub():
    class _Cr:
        dbname = "odoo_test"

    class _ICP:
        def sudo(self):
            return self

        def get_param(self, key, default=None):
            return default

    class _Env:
        cr = _Cr()

        def __getitem__(self, name):
            if name == "ir.config_parameter":
                return _ICP()
            raise KeyError(name)

    return _Env()


def _production_env_stub():
    class _Cr:
        dbname = "izone_fresh"

    class _ICP:
        def sudo(self):
            return self

        def get_param(self, key, default=None):
            return default

    class _Env:
        cr = _Cr()

        def __getitem__(self, name):
            if name == "ir.config_parameter":
                return _ICP()
            raise KeyError(name)

    return _Env()


@tagged("post_install", "-at_install", "shopify_inbound_only")
class TestShopifyInboundOnlyGuard(TransactionCase):
    def test_read_only_get_not_blocked(self):
        api = ShopifyAPI("example.myshopify.com", "token", odoo_env=_training_env_stub())
        with patch("odoo.addons.custom_odoo_shopify_connector.services.shopify_api.requests.request") as req:
            req.return_value.ok = True
            req.return_value.status_code = 200
            req.return_value.text = '{"orders":[]}'
            req.return_value.headers = {}
            api.get_orders(limit=1)
            self.assertEqual(req.call_args[0][0], "GET")

    def test_outbound_put_blocked_before_requests(self):
        api = ShopifyAPI("example.myshopify.com", "token", odoo_env=_training_env_stub())
        with patch("odoo.addons.custom_odoo_shopify_connector.services.shopify_api.requests.request") as req:
            with self.assertRaises(ShopifyOutboundMutationBlocked):
                api._request("PUT", "/products/1.json", data={"product": {"id": 1}})
            req.assert_not_called()

    def test_graphql_mutation_blocked_on_training(self):
        api = ShopifyAPI("example.myshopify.com", "token", odoo_env=_training_env_stub())
        with patch("odoo.addons.custom_odoo_shopify_connector.services.shopify_api.requests.request") as req:
            with self.assertRaises(ShopifyOutboundMutationBlocked):
                api._request(
                    "POST",
                    "/graphql.json",
                    data={"query": "mutation { productUpdate { product { id } } }"},
                )
            req.assert_not_called()

    def test_production_mutation_reaches_transport(self):
        api = ShopifyAPI("example.myshopify.com", "token", odoo_env=_production_env_stub())
        with patch("odoo.addons.custom_odoo_shopify_connector.services.shopify_api.requests.request") as req:
            req.return_value.ok = True
            req.return_value.status_code = 200
            req.return_value.text = "{}"
            req.return_value.headers = {}
            api._request("POST", "/webhooks.json", data={"webhook": {"topic": "orders/create"}})
            req.assert_called_once()

    def test_store_client_carries_odoo_env(self):
        store = self.env["shopify.store"].create(
            {
                "name": "Inbound Guard Store",
                "shop_url": "https://guard-test.myshopify.com",
                "access_token": "test-token-guard",
            }
        )
        client = store._get_api_client()
        self.assertIsNotNone(client._odoo_env)
        self.assertEqual(client._odoo_env.cr.dbname, self.env.cr.dbname)
