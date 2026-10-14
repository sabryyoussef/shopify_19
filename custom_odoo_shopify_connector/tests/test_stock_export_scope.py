# -*- coding: utf-8 -*-
"""Export quantity stays on configured lot/stock and never publishes when unset."""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..models.shopify_stock_service import ShopifyStockService


@tagged("post_install", "-at_install", "shopify_stock_export_scope")
class TestStockExportScope(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.env.company.id)], limit=1
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Export Scope Store",
                "shop_url": "https://export-scope.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "shopify_location_id": "63113363652",
                "shopify_stock_type": "free_qty",
                "export_stock_enabled": True,
            }
        )
        cls.location = cls.env["shopify.location"].create(
            {
                "name": "Export Scope",
                "shopify_location_id": cls.store.shopify_location_id,
                "shopify_store_id": cls.store.id,
                "export_stock_warehouse_ids": [(6, 0, cls.warehouse.ids)],
            }
        )
        cls.product = cls.env["product.product"].create(
            {
                "name": "Export Scope Product",
                "type": "consu",
                "is_storable": True,
                "default_code": "EXP-SCOPE-1",
            }
        )

    def _export_qty(self):
        return self.env["shopify.stock.service"]._compute_export_quantity(
            self.store, self.product
        )

    def _add(self, location, qty):
        self.env["stock.quant"].with_context(shopify_skip_stock_export=True)._update_available_quantity(
            self.product, location, qty
        )

    def _enable_maps(self):
        maps = self.env["shopify.variant.map"]
        for item_id in ("111", "222"):
            maps |= self.env["shopify.variant.map"].create(
                {
                    "store_id": self.store.id,
                    "product_id": self.product.id,
                    "shopify_product_id": "9001",
                    "shopify_variant_id": item_id,
                    "shopify_inventory_item_id": item_id,
                    "stock_sync_enabled": True,
                }
            )
        return maps

    def test_sellable_child_is_included_and_damaged_and_transit_are_not(self):
        child = self.env["stock.location"].create(
            {
                "name": "Shelf Sellable",
                "location_id": self.warehouse.lot_stock_id.id,
                "usage": "internal",
            }
        )
        self._add(child, 4.0)
        self.assertEqual(self._export_qty(), 4)
        damaged = self.env["izone.return.order"]._return_damaged_location(self.warehouse)
        transit = self.env["izone.return.order"]._return_transit_location(self.warehouse)
        self._add(damaged, 9.0)
        self._add(transit, 6.0)
        self.assertEqual(self._qty_at(damaged), 9.0)
        self.assertEqual(self._qty_at(transit), 6.0)
        self.assertEqual(self._export_qty(), 4)
        company_qty = float(self.product.qty_available or 0.0)
        self.assertGreater(company_qty, 4.0)

    def test_shared_maps_receive_the_same_integer(self):
        self._add(self.warehouse.lot_stock_id, 8.0)
        self._enable_maps()
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ):
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        quantities = [c["quantity"] for c in calls]
        self.assertEqual(quantities, [8, 8])
        self.assertEqual(result["quantity"], 8)
        self.assertEqual(len(result["updated"]), 2)

    def test_negative_free_qty_exports_zero(self):
        class FakeCtx:
            _fields = {"free_qty": True}
            qty_available = 0.0
            outgoing_qty = 0.0
            incoming_qty = 0.0
            free_qty = -5.0

        with patch.object(type(self.product), "with_context", return_value=FakeCtx()):
            qty = self.env["shopify.stock.service"]._compute_export_quantity(
                self.store, self.product
            )
        self.assertEqual(qty, 0)

    def test_empty_export_warehouses_publish_nothing(self):
        self.location.export_stock_warehouse_ids = [(5, 0, 0)]
        self._enable_maps()
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        logger_name = (
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service"
        )
        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(
            ShopifyStockService,
            "_compute_base_quantity",
            side_effect=AssertionError("company-wide stock must not be calculated"),
        ), self.assertLogs(logger_name, level="WARNING") as logs:
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        self.assertFalse(calls)
        self.assertTrue(result["skipped_unconfigured"])
        self.assertIsNone(result["quantity"])
        message = "\n".join(logs.output)
        self.assertIn("export_stock_warehouse_ids is empty", message)
        self.assertIn("no inventory SET", message)
        self.assertNotIn("dummy", message)

    def test_empty_warehouse_queue_does_not_publish(self):
        self.location.export_stock_warehouse_ids = [(5, 0, 0)]
        self._enable_maps()
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        line = self.env["shopify.stock.service"].schedule_stock_export(self.product)
        self.assertTrue(line)
        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ):
            line.queue_id._process_queue()
        line.invalidate_recordset()
        self.assertEqual(line.state, "failed")
        self.assertIn("not published", line.error_message or "")
        self.assertFalse(calls)

    def _qty_at(self, location):
        quants = self.env["stock.quant"].search(
            [("product_id", "=", self.product.id), ("location_id", "=", location.id)]
        )
        return sum(quants.mapped("quantity"))
