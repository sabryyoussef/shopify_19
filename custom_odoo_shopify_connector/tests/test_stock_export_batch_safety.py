# -*- coding: utf-8 -*-
"""Queue pages and partial Shopify SETs must not acknowledge unexported stock."""
from datetime import datetime, timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..models.shopify_stock_service import ShopifyStockService


class _FakeInventory:
    def __init__(self, env, calls, fail_ids=None):
        self.env = env
        self.calls = calls
        self.fail_ids = {str(item) for item in (fail_ids or [])}

    def update_inventory_to_shopify(self, **kwargs):
        item = str(kwargs["inventory_item_id"])
        self.calls.append(item)
        if item in self.fail_ids:
            raise RuntimeError("Shopify API error 500: boom")


@tagged("post_install", "-at_install", "shopify_stock_batch_safety")
class TestStockExportBatchSafety(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.warehouse = cls.env["stock.warehouse"].search(
            [("company_id", "=", cls.env.company.id)], limit=1
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Batch Safety Store",
                "shop_url": "https://batch-safety.myshopify.com",
                "access_token": "dummy",
                "active": True,
                "shopify_location_id": "63113363652",
                "shopify_stock_type": "free_qty",
                "export_stock_enabled": True,
                "export_stock_interval_number": 1,
                "export_stock_interval_type": "minutes",
                "last_stock_export_time": datetime(2026, 9, 1, 12, 0, 0),
            }
        )
        cls.env["shopify.location"].create(
            {
                "name": "Batch Safety",
                "shopify_location_id": cls.store.shopify_location_id,
                "shopify_store_id": cls.store.id,
                "export_stock_warehouse_ids": [(6, 0, cls.warehouse.ids)],
            }
        )

    def _products(self, count):
        products = self.env["product.product"]
        for index in range(count):
            product = self.env["product.product"].create(
                {
                    "name": "Batch %s" % index,
                    "type": "consu",
                    "is_storable": True,
                    "default_code": "BATCH-%s-%s" % (count, index),
                }
            )
            self.env["shopify.variant.map"].create(
                {
                    "store_id": self.store.id,
                    "product_id": product.id,
                    "shopify_product_id": str(800000 + index),
                    "shopify_variant_id": str(900000 + index),
                    "shopify_inventory_item_id": str(700000 + index),
                }
            )
            products |= product
        return products

    def _export(self, products, fail_ids=None):
        calls = []

        def factory(env):
            return _FakeInventory(env, calls, fail_ids)

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            side_effect=factory,
        ), patch.object(
            ShopifyStockService, "_compute_export_quantity", return_value=4
        ):
            queue = self.env["shopify.stock.service"].export_stock(
                self.store,
                export_from=False,
                products=products,
                operation_type="scheduler",
            )
        return queue, calls

    def test_zero_records_returns_false(self):
        queue = self.env["shopify.stock.service"].export_stock(
            self.store,
            export_from=datetime(2099, 1, 1, 0, 0, 0),
            products=None,
        )
        self.assertFalse(queue)

    def test_one_record_is_processed(self):
        products = self._products(1)
        queue, calls = self._export(products)
        self.assertEqual(queue.status, "done")
        self.assertEqual(len(calls), 1)
        self.assertTrue(all(line.state == "done" for line in queue.line_ids))

    def test_exactly_100_records_are_processed(self):
        products = self._products(100)
        queue, calls = self._export(products)
        self.assertEqual(len(queue.line_ids), 100)
        self.assertEqual(len(calls), 100)
        self.assertEqual(queue.status, "done")
        self.assertFalse(queue.line_ids.filtered(lambda line: line.state != "done"))

    def test_101_records_are_not_left_pending(self):
        products = self._products(101)
        queue, calls = self._export(products)
        self.assertEqual(len(queue.line_ids), 101)
        self.assertEqual(len(calls), 101)
        self.assertEqual(queue.status, "done")
        self.assertFalse(queue.line_ids.filtered(lambda line: line.state == "pending"))

    def test_more_than_200_records_are_all_processed(self):
        products = self._products(205)
        queue, calls = self._export(products)
        self.assertEqual(len(calls), 205)
        self.assertEqual(queue.status, "done")
        self.assertEqual(len(queue.line_ids.filtered(lambda line: line.state == "done")), 205)

    def test_failure_in_first_batch_stays_retryable(self):
        products = self._products(3)
        fail_id = "700000"
        queue, calls = self._export(products, fail_ids=[fail_id])
        failed = queue.line_ids.filtered(lambda line: line.product_id == products[0])
        done = queue.line_ids - failed
        self.assertEqual(failed.state, "pending")
        self.assertTrue(failed.next_retry_at)
        self.assertEqual(set(done.mapped("state")), {"done"})
        self.assertIn(fail_id, calls)
        self.assertFalse(
            self.env["shopify.stock.service"].stock_export_scope_settled(self.store)
        )

    def test_failure_on_later_batch_does_not_drop_the_line(self):
        products = self._products(101)
        fail_id = "700100"
        queue, calls = self._export(products, fail_ids=[fail_id])
        failed = queue.line_ids.filtered(
            lambda line: line.product_id.default_code == "BATCH-101-100"
        )
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed.state, "pending")
        self.assertEqual(len(queue.line_ids.filtered(lambda line: line.state == "done")), 100)
        self.assertIn(fail_id, calls)
        self.assertEqual(queue.status, "processing")

    def test_retry_after_failure_completes_the_scope(self):
        products = self._products(2)
        fail_id = "700000"
        queue, _calls = self._export(products, fail_ids=[fail_id])
        failed = queue.line_ids.filtered(lambda line: line.state == "pending")
        self.assertEqual(len(failed), 1)
        failed.next_retry_at = fields.Datetime.now() - timedelta(minutes=1)
        calls = []

        def factory(env):
            return _FakeInventory(env, calls, fail_ids=[])

        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_stock_service.InventoryService",
            side_effect=factory,
        ), patch.object(
            ShopifyStockService, "_compute_export_quantity", return_value=4
        ):
            self.env["shopify.stock.service"]._drain_queue(queue)
        failed.invalidate_recordset()
        self.assertEqual(failed.state, "done")
        self.assertEqual(calls, [fail_id])
        self.assertTrue(
            self.env["shopify.stock.service"].stock_export_scope_settled(self.store)
        )

    def test_watermark_does_not_advance_while_a_line_is_pending(self):
        products = self._products(1)
        self._export(products, fail_ids=["700000"])
        old = self.store.last_stock_export_time
        with patch(
            "odoo.addons.custom_odoo_shopify_connector.models.shopify_store.license_is_active_strict",
            return_value=True,
        ), patch.object(
            ShopifyStockService,
            "export_stock",
            return_value=False,
        ):
            self.env["ir.config_parameter"].sudo().set_param(
                "shopify.inventory.freeze", "False"
            )
            self.env["shopify.store"].cron_shopify_export_stock()
        self.assertEqual(self.store.last_stock_export_time, old)

    def test_partial_map_failure_is_not_marked_done(self):
        product = self._products(1)
        second = self.env["shopify.variant.map"].create(
            {
                "store_id": self.store.id,
                "product_id": product.id,
                "shopify_product_id": "800001",
                "shopify_variant_id": "900001",
                "shopify_inventory_item_id": "700001",
                "stock_sync_enabled": True,
            }
        )
        first = self.env["shopify.variant.map"].search(
            [
                ("store_id", "=", self.store.id),
                ("product_id", "=", product.id),
                ("shopify_inventory_item_id", "=", "700000"),
            ]
        )
        first.stock_sync_enabled = True
        queue, calls = self._export(product, fail_ids=["700001"])
        line = queue.line_ids
        self.assertNotEqual(line.state, "done")
        self.assertIn("Partial Shopify SET", line.error_message or "")
        self.assertEqual(first.last_synced_qty, 4)
        self.assertFalse(second.last_synced_qty)
        self.assertCountEqual(calls, ["700000", "700001"])

    def test_ineligible_enabled_map_sends_nothing(self):
        product = self._products(1)
        self.env["shopify.variant.map"].search(
            [("product_id", "=", product.id)]
        ).stock_sync_enabled = True
        self.env["shopify.variant.map"].create(
            {
                "store_id": self.store.id,
                "product_id": product.id,
                "shopify_product_id": "QUARANTINED:1",
                "shopify_variant_id": "900099",
                "shopify_inventory_item_id": "700099",
                "stock_sync_enabled": True,
            }
        )
        # The quarantined product id makes the second map ineligible.
        queue, calls = self._export(product)
        self.assertEqual(calls, ["700000"])
        self.assertEqual(queue.line_ids.state, "failed")
        self.assertIn("not export-eligible", queue.line_ids.error_message or "")
        synced = queue.line_ids.product_id.shopify_variant_map_ids.filtered("last_synced_at")
        self.assertEqual(synced.mapped("shopify_inventory_item_id"), ["700000"])
