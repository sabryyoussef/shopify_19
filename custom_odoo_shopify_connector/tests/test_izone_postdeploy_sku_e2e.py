# -*- coding: utf-8 -*-
"""IZONE-POSTDEPLOY-001: E2E shared SKU — orders, stock, sync (not mapping-only)."""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..models.shopify_stock_service import ShopifyStockService
from ..services.order_import_service import OrderImportService
from ..services.order_service import OrderService
from ..services.product_service import ProductService


@tagged("post_install", "-at_install", "izone_postdeploy", "shopify_sku_e2e")
class TestIzonePostdeploySkuE2e(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Postdeploy SKU E2E",
                "shop_url": "https://sku-e2e.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "auto_create_product_if_not_found": False,
            }
        )
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.env.company.id)], limit=1
        )
        cls.stock_loc = cls.warehouse.lot_stock_id
        cls.product = cls.env["product.product"].create(
            {
                "name": "E2E Shared Inventory Widget",
                "type": "consu",
                "is_storable": True,
                "default_code": "POSTDEP-E2E-SKU",
                "list_price": 120.0,
            }
        )
        cls.env["stock.quant"]._update_available_quantity(cls.product, cls.stock_loc, 100.0)
        cls.env["shopify.product.map"].create(
            {
                "store_id": cls.store.id,
                "shopify_product_id": "8100001",
                "product_tmpl_id": cls.product.product_tmpl_id.id,
                "is_canonical": True,
            }
        )
        cls.store.write(
            {
                "shopify_location_id": "63113363652",
                "shopify_stock_type": "free_qty",
                "export_stock_enabled": True,
            }
        )
        cls.env["shopify.location"].create(
            {
                "name": "E2E Export WH",
                "shopify_location_id": cls.store.shopify_location_id,
                "shopify_store_id": cls.store.id,
                "export_stock_warehouse_ids": [(6, 0, cls.warehouse.ids)],
            }
        )
        cls.map_a = cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": cls.product.id,
                "shopify_product_id": "8100001",
                "shopify_variant_id": "9100001",
                "shopify_inventory_item_id": "9200001",
                "stock_sync_enabled": True,
            }
        )
        product_svc = ProductService(cls.env)
        twin_payload = {
            "id": 8100002,
            "title": "Twin Listing Title",
            "variants": [
                {
                    "id": 9100002,
                    "sku": "POSTDEP-E2E-SKU",
                    "price": "120.00",
                    "title": "Twin variant label",
                    "inventory_item_id": 9200002,
                }
            ],
        }
        product_svc.import_shopify_product(twin_payload, cls.store)
        cls.map_b = cls.env["shopify.variant.map"].search(
            [
                ("store_id", "=", cls.store.id),
                ("shopify_variant_id", "=", "9100002"),
            ],
            limit=1,
        )
        if cls.map_b and not cls.map_b.shopify_inventory_item_id:
            cls.map_b.shopify_inventory_item_id = "9200002"
        cls.map_b.stock_sync_enabled = True
        cls.import_svc = OrderImportService(cls.env)
        cls.order_svc = OrderService(cls.env, import_service=cls.import_svc)

    def _quant_on_hand(self):
        quants = self.env["stock.quant"].search(
            [
                ("product_id", "=", self.product.id),
                ("location_id", "=", self.stock_loc.id),
            ]
        )
        return sum(quants.mapped("quantity"))

    def _item(self, line_id, variant_id, name, qty):
        return {
            "id": line_id,
            "variant_id": int(variant_id),
            "sku": "POSTDEP-E2E-SKU",
            "name": name,
            "price": "120.00",
            "quantity": qty,
            "total_discount": "0.00",
        }

    def _payload(self, order_id, line_items):
        return {
            "id": order_id,
            "name": "#E2E-%s" % order_id,
            "customer": {"id": 1, "email": "e2e@example.com", "first_name": "E", "last_name": "2E"},
            "financial_status": "paid",
            "payment_gateway_names": ["manual"],
            "taxes_included": False,
            "total_price": "%.2f" % (120.0 * sum(i["quantity"] for i in line_items)),
            "total_tax": "0.00",
            "total_discounts": "0.00",
            "line_items": line_items,
            "shipping_lines": [],
        }

    def test_shared_sku_orders_stock_and_sync(self):
        before = self._quant_on_hand()
        self.assertEqual(before, 100.0)

        products_before = self.env["product.product"].search(
            [("default_code", "=", "POSTDEP-E2E-SKU")]
        )
        self.assertEqual(len(products_before), 1)
        self.assertTrue(self.map_b)
        self.assertEqual(self.map_b.product_id, self.product)

        p1 = self._payload(
            8200001,
            [self._item(1, "9100001", "Listing A / Red bundle", 3)],
        )
        p2 = self._payload(
            8200002,
            [self._item(2, "9100002", "Twin Listing Title - Twin variant label", 2)],
        )
        so1 = self.order_svc.create_order_from_payload(p1, self.store)
        so2 = self.order_svc.create_order_from_payload(p2, self.store)

        self.assertEqual(so1.order_line.product_id, self.product)
        self.assertEqual(so2.order_line.product_id, self.product)
        self.assertIn("Listing A", so1.order_line.name)
        self.assertIn("Twin", so2.order_line.name)

        (so1 | so2).action_confirm()
        outgoing = (so1 | so2).picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
        self.assertEqual(sum(outgoing.move_ids.mapped("product_uom_qty")), 5.0)

        for pick in outgoing:
            pick.button_validate()
        after_deliver = self._quant_on_hand()
        self.assertAlmostEqual(after_deliver, before - 5.0, places=2)
        self.assertEqual(
            self.env["product.product"].search_count([("default_code", "=", "POSTDEP-E2E-SKU")]),
            1,
        )

        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(
                    {
                        "inventory_item_id": str(kwargs["inventory_item_id"]),
                        "quantity": kwargs.get("available") or kwargs.get("quantity"),
                    }
                )

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(ShopifyStockService, "_compute_export_quantity", return_value=int(after_deliver)):
            self.env["shopify.stock.service"].push_product_stock_to_shopify(self.store, self.product)
        item_ids = {c["inventory_item_id"] for c in calls}
        self.assertIn("9200001", item_ids)
        self.assertIn(str(self.map_b.shopify_inventory_item_id), item_ids)
        self.assertGreaterEqual(len(calls), 2)
        for call in calls:
            if call["quantity"] is not None:
                self.assertEqual(int(call["quantity"]), int(after_deliver))