"""INV-02 shared-stock export: explicit flags, no SKU auto-enable."""
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..models.shopify_stock_service import ShopifyStockService
from ..services.order_service import OrderService


@tagged("post_install", "-at_install", "shopify_inv02_shared_stock")
class TestInv02SharedStock(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "INV02 Store",
                "shop_url": "https://inv02.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "shopify_location_id": "63113363652",
                "shopify_stock_type": "free_qty",
                "export_stock_enabled": True,
                "export_stock_interval_number": 1,
                "export_stock_interval_type": "minutes",
            }
        )
        cls.product = cls.env["product.product"].create(
            {
                "name": "Shared Case",
                "type": "consu",
                "is_storable": True,
                "default_code": "INV02-SHARED-CASE",
                "list_price": 990.0,
            }
        )
        cls.map_17 = cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": cls.product.id,
                "shopify_product_id": "8433751326916",
                "shopify_variant_id": "45415812202692",
                "shopify_inventory_item_id": "47579403354308",
                "stock_sync_enabled": False,
            }
        )
        cls.map_18 = cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": cls.product.id,
                "shopify_product_id": "8433751326916",
                "shopify_variant_id": "46734166556868",
                "shopify_inventory_item_id": "48923490746564",
                "stock_sync_enabled": False,
            }
        )
        cls.draft_map = cls.env["shopify.variant.map"].create(
            {
                "store_id": cls.store.id,
                "product_id": cls.product.id,
                "shopify_product_id": "8160151699652",
                "shopify_variant_id": "45221180571844",
                "shopify_inventory_item_id": "47346608996548",
                "stock_sync_enabled": False,
            }
        )

    def setUp(self):
        super().setUp()
        self.env["ir.config_parameter"].sudo().set_param(
            "shopify.inventory.freeze", "False"
        )
        self.env.registry.clear_cache()

    def _maps(self):
        return self.env["shopify.variant.map"]

    def _configure_export_warehouse(self):
        """Point this store at one warehouse so export stays location-scoped."""
        warehouse = self.env["stock.warehouse"].search(
            [("company_id", "=", self.env.company.id)], limit=1
        )
        self.store.shopify_stock_type = "free_qty"
        self.env["shopify.location"].create(
            {
                "name": "INV02 Export",
                "shopify_location_id": self.store.shopify_location_id,
                "shopify_store_id": self.store.id,
                "export_stock_warehouse_ids": [(6, 0, warehouse.ids)],
            }
        )
        return warehouse

    def test_legacy_limit1_when_zero_enabled(self):
        targets = self._maps().get_stock_export_maps(self.store, self.product)
        self.assertEqual(targets.ids, [self.map_17.id])

    def test_two_enabled_maps_same_free_qty(self):
        self.map_17.stock_sync_enabled = True
        self.map_18.stock_sync_enabled = True
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(
            ShopifyStockService,
            "_compute_export_quantity",
            return_value=77,
        ):
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        items = {str(c["inventory_item_id"]) for c in calls}
        self.assertEqual(items, {"47579403354308", "48923490746564"})
        self.assertTrue(all(c["quantity"] == 77 for c in calls))
        self.assertEqual(result["quantity"], 77)
        self.assertEqual(len(result["updated"]), 2)
        self.assertEqual(self.map_17.last_synced_qty, 77)
        self.assertEqual(self.map_18.last_synced_qty, 77)
        self.assertTrue(self.map_17.last_synced_at)
        self.assertTrue(self.map_18.last_synced_at)

    def test_enabled_plus_disabled_draft_only_enabled_receives_stock(self):
        self.map_17.stock_sync_enabled = True
        targets = self._maps().get_stock_export_maps(self.store, self.product)
        self.assertEqual(targets.ids, [self.map_17.id])
        self.assertNotIn(self.draft_map.id, targets.ids)
        self.assertNotIn(self.map_18.id, targets.ids)

    def test_enabled_valid_and_quarantined_skips_invalid(self):
        self.map_17.stock_sync_enabled = True
        self.map_18.write(
            {
                "stock_sync_enabled": True,
                "shopify_inventory_item_id": "QUARANTINED:48923490746564",
            }
        )
        targets = self._maps().get_stock_export_maps(self.store, self.product)
        self.assertEqual(targets.ids, [self.map_17.id])

        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(
            ShopifyStockService,
            "_compute_export_quantity",
            return_value=5,
        ):
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        self.assertEqual(len(calls), 1)
        self.assertEqual(str(calls[0]["inventory_item_id"]), "47579403354308")
        self.assertFalse(result["errors"])

    def test_empty_inventory_item_id_no_set(self):
        self.map_17.shopify_inventory_item_id = False
        self.map_18.unlink()
        self.draft_map.unlink()
        targets = self._maps().get_stock_export_maps(self.store, self.product)
        self.assertFalse(targets)
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)
                raise AssertionError("SET must not run")

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ):
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        self.assertTrue(result["missing_targets"])
        self.assertFalse(calls)

    def test_order_import_missing_map_stores_inventory_item_disabled(self):
        svc = OrderService(self.env)
        product2 = self.env["product.product"].create(
            {
                "name": "Other",
                "type": "consu",
                "is_storable": True,
                "default_code": "INV02-SHARED-CASE",
            }
        )
        item = {
            "variant_id": 999000111,
            "product_id": 8433751326916,
            "sku": "INV02-OTHER-CASE",
            "inventory_item_id": 111222333,
        }
        vals = svc._build_missing_variant_map_vals(item, self.store, product2, {})
        self.assertEqual(vals["stock_sync_enabled"], False)
        self.assertEqual(vals["shopify_inventory_item_id"], "111222333")
        self.assertEqual(vals["product_id"], product2.id)
        map_row = self.env["shopify.variant.map"].create(vals)
        self.assertFalse(map_row.stock_sync_enabled)

    def test_missing_map_without_inventory_item_stays_empty(self):
        svc = OrderService(self.env)
        item = {
            "variant_id": 999000112,
            "product_id": 8433751326916,
            "sku": "INV02-SHARED-CASE",
        }
        vals = svc._build_missing_variant_map_vals(
            item, self.store, self.product, {}
        )
        self.assertNotIn("shopify_inventory_item_id", vals)
        self.assertFalse(vals["stock_sync_enabled"])

    def test_no_sku_based_auto_enablement(self):
        self.assertFalse(self.map_17.stock_sync_enabled)
        self.assertFalse(self.map_18.stock_sync_enabled)
        self.assertEqual(self.map_17.product_id.default_code, "INV02-SHARED-CASE")
        self.assertEqual(self.map_18.product_id.default_code, "INV02-SHARED-CASE")
        targets = self._maps().get_stock_export_maps(self.store, self.product)
        self.assertEqual(len(targets), 1)

    def _patch_inventory_set(self, calls):
        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        return patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        )

    def test_enabling_two_shared_maps_performs_zero_shopify_set(self):
        calls = []
        with self._patch_inventory_set(calls):
            self.map_17.stock_sync_enabled = True
            self.map_18.stock_sync_enabled = True
        self.assertFalse(calls)
        self.assertFalse(
            self.env["shopify.stock.queue.line"].search(
                [("product_id", "=", self.product.id)]
            )
        )

    def test_shared_stock_import_does_not_double_apply(self):
        self.map_17.stock_sync_enabled = True
        self.map_18.stock_sync_enabled = True
        location = self.env.ref("stock.stock_location_stock")
        quant = self.env["stock.quant"].with_context(
            shopify_skip_stock_export=True
        ).create(
            {
                "product_id": self.product.id,
                "location_id": location.id,
                "quantity": 10.0,
            }
        )
        before = quant.quantity

        class DummyAPI:
            def get_inventory(self, **params):
                return [
                    {
                        "inventory_item_id": "47579403354308",
                        "available": 80,
                        "location_id": "63113363652",
                    },
                    {
                        "inventory_item_id": "48923490746564",
                        "available": 80,
                        "location_id": "63113363652",
                    },
                ]

        queue = self.env["shopify.stock.import.queue"].create(
            {"store_id": self.store.id, "status": "pending"}
        )
        self.store.default_unshipped_order_warehouse_id = self.env[
            "stock.warehouse"
        ].search([("company_id", "=", self.env.company.id)], limit=1)
        with patch.object(type(self.store), "_get_api_client", return_value=DummyAPI()):
            self.env["shopify.service"].import_stock_from_queue(queue)
        after = self.env["stock.quant"].browse(quant.id).quantity
        self.assertEqual(after, before)
        pending = queue.line_ids.filtered(lambda l: l.state == "done")
        self.assertFalse(pending)
        export_lines = self.env["shopify.stock.queue.line"].search(
            [("product_id", "=", self.product.id)]
        )
        self.assertFalse(export_lines)

    def test_stock_quant_write_performs_zero_synchronous_shopify_set(self):
        calls = []
        location = self.env.ref("stock.stock_location_stock")
        StockService = type(self.env["shopify.stock.service"])
        with self._patch_inventory_set(calls), patch.object(
            StockService,
            "push_product_stock_to_shopify",
            side_effect=AssertionError("quant write must not SET"),
        ):
            self.env["stock.quant"]._update_available_quantity(
                self.product, location, 3.0
            )
        self.assertFalse(calls)
        lines = self.env["shopify.stock.queue.line"].search(
            [("product_id", "=", self.product.id), ("state", "=", "pending")]
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.queue_id.operation_type, "live")
        self.assertEqual(lines.queue_id.status, "pending")

    def test_repeated_quant_changes_coalesce_pending_queue_line(self):
        calls = []
        location = self.env.ref("stock.stock_location_stock")
        with self._patch_inventory_set(calls):
            Quant = self.env["stock.quant"]
            Quant._update_available_quantity(self.product, location, 5.0)
            Quant._update_available_quantity(self.product, location, -1.0)
            Quant._update_available_quantity(self.product, location, -1.0)
        self.assertFalse(calls)
        lines = self.env["shopify.stock.queue.line"].search(
            [("product_id", "=", self.product.id)]
        )
        self.assertEqual(len(lines), 1)
        self.assertEqual(lines.state, "pending")

    def test_step12b_config_and_quant_writes_zero_set_then_manual_export(self):
        calls = []
        location = self._configure_export_warehouse().lot_stock_id
        with self._patch_inventory_set(calls):
            self.map_17.stock_sync_enabled = True
            self.map_18.stock_sync_enabled = True
            Quant = self.env["stock.quant"]
            Quant._update_available_quantity(self.product, location, 10.0)
            Quant._update_available_quantity(self.product, location, -2.0)
            Quant._update_available_quantity(self.product, location, -1.0)
            self.assertFalse(calls)
            pending = self.env["shopify.stock.queue.line"].search(
                [("product_id", "=", self.product.id), ("state", "=", "pending")]
            )
            self.assertEqual(len(pending), 1)
            qty = self.env["shopify.stock.service"]._compute_export_quantity(
                self.store, self.product
            )
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        items = {str(c["inventory_item_id"]) for c in calls}
        self.assertEqual(items, {"47579403354308", "48923490746564"})
        self.assertTrue(calls)
        self.assertTrue(all(c["quantity"] == qty for c in calls))
        self.assertEqual(result["quantity"], qty)
        self.assertNotIn("47346608996548", items)
        self.assertNotIn(self.draft_map, result["updated"])

    def test_export_quantity_is_free_qty_not_on_hand(self):
        self._configure_export_warehouse()
        captured = {}

        def fake_base(product, store, location=None):
            captured["used"] = True
            qty_available = 10.0
            reserved = 4.0
            return qty_available - reserved

        with patch.object(
            ShopifyStockService,
            "_compute_base_quantity",
            side_effect=fake_base,
        ):
            qty = self.env["shopify.stock.service"]._compute_export_quantity(
                self.store, self.product
            )
        self.assertTrue(captured.get("used"))
        self.assertEqual(qty, 6)

    def test_per_map_last_synced_skip(self):
        self.map_17.stock_sync_enabled = True
        self.map_18.stock_sync_enabled = True
        now = fields.Datetime.now()
        past = now - timedelta(hours=2)
        self.map_17.write({"last_synced_qty": 6, "last_synced_at": now})
        self.map_18.write({"last_synced_qty": 0, "last_synced_at": past})
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(str(kwargs["inventory_item_id"]))

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(
            ShopifyStockService,
            "_compute_export_quantity",
            return_value=6,
        ):
            self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product, last_movement_date=past
            )
        self.assertEqual(calls, ["48923490746564"])

    def test_last_stock_export_time_not_advanced_on_hard_failure(self):
        old = datetime(2026, 9, 1, 12, 0, 0)
        self.store.last_stock_export_time = old

        def boom(**kwargs):
            raise RuntimeError("batch failed")

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_store.license_is_active_strict",
            return_value=True,
        ), patch.object(
            ShopifyStockService,
            "export_stock",
            side_effect=boom,
        ):
            self.env["shopify.store"].cron_shopify_export_stock()
        self.assertEqual(self.store.last_stock_export_time, old)

    def test_last_stock_export_time_advances_on_success(self):
        old = datetime(2026, 9, 1, 12, 0, 0)
        self.store.last_stock_export_time = old
        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_store.license_is_active_strict",
            return_value=True,
        ), patch.object(
            ShopifyStockService,
            "export_stock",
            return_value=False,
        ):
            self.env["shopify.store"].cron_shopify_export_stock()
        self.assertTrue(self.store.last_stock_export_time)
        self.assertGreater(self.store.last_stock_export_time, old)

    def test_one_sibling_set_failure_does_not_block_other(self):
        self.map_17.stock_sync_enabled = True
        self.map_18.stock_sync_enabled = True
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                item = str(kwargs["inventory_item_id"])
                if item == "47579403354308":
                    raise RuntimeError("Shopify API error 500: boom")
                calls.append(item)

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(
            ShopifyStockService,
            "_compute_export_quantity",
            return_value=3,
        ):
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product
            )
        self.assertEqual(calls, ["48923490746564"])
        self.assertEqual(len(result["errors"]), 1)
        self.assertIn(self.map_18, result["updated"])

    def test_inventory_freeze_skips_cron_and_watermark(self):
        old = datetime(2026, 9, 1, 12, 0, 0)
        self.store.last_stock_export_time = old
        self.env["ir.config_parameter"].sudo().set_param(
            "shopify.inventory.freeze", "True"
        )
        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_store.license_is_active_strict",
            return_value=True,
        ), patch.object(
            ShopifyStockService,
            "export_stock",
            side_effect=AssertionError("export must not run while frozen"),
        ):
            self.env["shopify.store"].cron_shopify_export_stock()
        self.assertEqual(self.store.last_stock_export_time, old)
        self.env.registry.clear_cache()

    def test_phase8d_empty_movement_skips_push(self):
        self.map_17.write(
            {
                "last_synced_qty": 6,
                "last_synced_at": fields.Datetime.now(),
            }
        )
        calls = []

        class FakeInv:
            def __init__(self, env):
                self.env = env

            def update_inventory_to_shopify(self, **kwargs):
                calls.append(kwargs)

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            FakeInv,
        ), patch.object(
            ShopifyStockService,
            "_compute_export_quantity",
            return_value=6,
        ):
            result = self.env["shopify.stock.service"].push_product_stock_to_shopify(
                self.store, self.product, last_movement_date=False
            )
        self.assertFalse(calls)
        self.assertIn(self.map_17, result["skipped_unchanged"])
