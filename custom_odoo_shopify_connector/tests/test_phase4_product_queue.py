from datetime import timedelta
from unittest.mock import patch

from odoo import fields
from odoo.tests.common import TransactionCase

from odoo.addons.custom_odoo_shopify_connector.services.queue_service import ProductQueueService


class TestPhase4ProductQueue(TransactionCase):
    def setUp(self):
        super().setUp()
        Store = self.env["shopify.store"]
        self.store = Store.create(
            {
                "name": "Phase4 Test Store",
                "shop_url": "https://phase4-test.myshopify.com",
                "access_token": "test-token",
                "active": True,
                "product_claim_ttl_minutes": 1,
                "product_max_retries": 2,
                "product_sync_overlap_minutes": 5,
                "last_product_sync_at": fields.Datetime.now() - timedelta(hours=1),
            }
        )

    def test_duplicate_open_job_prevention(self):
        Queue = self.env["shopify.product.queue"]
        Line = self.env["shopify.product.queue.line"]
        q1 = Queue.create({"store_id": self.store.id})
        Line.create(
            {
                "queue_id": q1.id,
                "shopify_product_id": "111",
                "state": "pending",
                "store_id": self.store.id,
            }
        )
        service = ProductQueueService(self.env)
        products = [{"id": 111, "title": "A", "variants": [{"sku": "S1", "price": "1"}]}]
        q2 = service._enqueue_products(self.store, products, "update_date", False, False)
        open_count = Line.search_count(
            [
                ("store_id", "=", self.store.id),
                ("shopify_product_id", "=", "111"),
                ("state", "in", ["pending", "processing"]),
            ]
        )
        self.assertEqual(open_count, 1)
        self.assertFalse(q2.line_ids.filtered(lambda l: l.shopify_product_id == "111"))

    def test_stale_claim_recovery_and_retry_limit(self):
        Queue = self.env["shopify.product.queue"]
        Line = self.env["shopify.product.queue.line"]
        q = Queue.create({"store_id": self.store.id})
        line = Line.create(
            {
                "queue_id": q.id,
                "shopify_product_id": "222",
                "state": "processing",
                "store_id": self.store.id,
                "claimed_at": fields.Datetime.now() - timedelta(minutes=30),
                "heartbeat_at": fields.Datetime.now() - timedelta(minutes=30),
                "retry_count": 0,
                "max_retries": 2,
            }
        )
        service = ProductQueueService(self.env)
        recovered, failed = service.recover_stale_claims(store=self.store)
        self.assertEqual(recovered, 1)
        self.assertEqual(failed, 0)
        self.assertEqual(line.state, "pending")
        self.assertEqual(line.retry_count, 1)

        line.write(
            {
                "state": "processing",
                "claimed_at": fields.Datetime.now() - timedelta(minutes=30),
                "heartbeat_at": fields.Datetime.now() - timedelta(minutes=30),
                "retry_count": 2,
            }
        )
        recovered, failed = service.recover_stale_claims(store=self.store)
        self.assertEqual(recovered, 0)
        self.assertEqual(failed, 1)
        self.assertEqual(line.state, "failed")

    def test_incremental_cursor_and_overlap(self):
        service = ProductQueueService(self.env)
        cursor = self.store.last_product_sync_at
        products = [
            {
                "id": 333,
                "title": "Changed",
                "updated_at": "2099-01-01T00:00:00Z",
                "variants": [{"sku": "C1", "price": "2"}],
            }
        ]

        def fake_fetch(store, import_based_on, from_date, to_date):
            # overlap window must move from_date before cursor
            self.assertTrue(from_date)
            self.assertLess(from_date, cursor)
            return products

        with patch.object(ProductQueueService, "_fetch_products", side_effect=fake_fetch):
            queue = service.enqueue_products_incremental(self.store)
        self.assertEqual(len(queue.line_ids), 1)
        self.assertEqual(queue.line_ids.shopify_product_id, "333")
        self.assertTrue(self.store.last_product_sync_at)

    def test_incremental_bootstrap_sets_cursor_without_jobs(self):
        self.store.last_product_sync_at = False
        service = ProductQueueService(self.env)
        with patch.object(ProductQueueService, "_fetch_products") as mocked:
            queue = service.enqueue_products_incremental(self.store)
            mocked.assert_not_called()
        self.assertTrue(self.store.last_product_sync_at)
        self.assertFalse(queue.line_ids)

    def test_claim_sets_metadata(self):
        Queue = self.env["shopify.product.queue"]
        Line = self.env["shopify.product.queue.line"]
        q = Queue.create({"store_id": self.store.id})
        line = Line.create(
            {
                "queue_id": q.id,
                "shopify_product_id": "444",
                "state": "pending",
                "store_id": self.store.id,
            }
        )
        service = ProductQueueService(self.env)
        claimed = service._claim_pending_lines(q, limit=1)
        self.assertEqual(claimed, line)
        self.assertEqual(line.state, "processing")
        self.assertTrue(line.claimed_at)
        self.assertTrue(line.claimed_by)
        self.assertTrue(line.heartbeat_at)


    def test_worker_crash_recovery_single_reclaim(self):
        """Claim then abandon; after TTL only one recoverable pending line exists."""
        from datetime import timedelta
        Queue = self.env["shopify.product.queue"]
        Line = self.env["shopify.product.queue.line"]
        q = Queue.create({"store_id": self.store.id})
        line = Line.create(
            {
                "queue_id": q.id,
                "shopify_product_id": "555",
                "state": "pending",
                "max_retries": 5,
            }
        )
        service = ProductQueueService(self.env)
        claimed = service._claim_pending_lines(q, limit=1)
        self.assertEqual(claimed.id, line.id)
        line.write(
            {
                "claimed_at": fields.Datetime.now() - timedelta(minutes=30),
                "heartbeat_at": fields.Datetime.now() - timedelta(minutes=30),
            }
        )
        again = service._claim_pending_lines(q, limit=1)
        self.assertFalse(again)
        recovered, failed = service.recover_stale_claims(store=self.store)
        self.assertEqual(recovered, 1)
        self.assertEqual(failed, 0)
        self.assertEqual(line.state, "pending")
        reclaimed = service._claim_pending_lines(q, limit=1)
        self.assertEqual(reclaimed.id, line.id)
        open_count = Line.search_count(
            [
                ("store_id", "=", self.store.id),
                ("shopify_product_id", "=", "555"),
                ("state", "in", ["pending", "processing"]),
            ]
        )
        self.assertEqual(open_count, 1)

    def test_canonical_map_field_present(self):
        Map = self.env["shopify.product.map"]
        self.assertIn("is_canonical", Map._fields)
