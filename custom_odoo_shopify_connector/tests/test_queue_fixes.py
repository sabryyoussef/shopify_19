# -*- coding: utf-8 -*-
"""Regression tests for product-queue fixes (19.0.1.9.15):

a) Operations wizard "Specific Product" called a non-existent
   ``ProductQueueService._create_queue_line`` (AttributeError).
b) Retry Failed / Reset to Pending could reopen a line whose product already
   has an open line -> IntegrityError on shopify_product_queue_line_open_uniq.
c) Concurrent enqueue race: a line committed by another transaction after the
   pre-check made ``fetch_products_into_queue`` raise and made
   ``_enqueue_products`` roll back the whole transaction.
The race is simulated deterministically by hiding the conflicting open line
from the pre-check (as a concurrent, not-yet-visible commit would be).
"""
from unittest.mock import patch

from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from odoo.addons.custom_odoo_shopify_connector.services.product_service import ProductService
from odoo.addons.custom_odoo_shopify_connector.services.queue_service import ProductQueueService

INDEX = "shopify_product_queue_line_open_uniq"


class _FakeApi:
    def __init__(self, payload):
        self.payload = payload

    def get_product_by_id(self, product_id):
        return {"product": self.payload}


@tagged("post_install", "-at_install", "izone_finance", "queue_fixes")
class TestProductQueueFixes(TransactionCase):
    def setUp(self):
        super().setUp()
        self.env.cr.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (INDEX,))
        self.assertTrue(self.env.cr.fetchone(), "open-line unique index must exist")
        self.store = self.env["shopify.store"].sudo().create(
            {"name": "QFix Store", "shop_url": "https://qfix.myshopify.com", "access_token": "x", "active": True}
        )
        self.Queue = self.env["shopify.product.queue"].sudo()
        self.Line = self.env["shopify.product.queue.line"].sudo()
        self.service = ProductQueueService(self.env)

    def _queue(self):
        return self.Queue.create({"store_id": self.store.id})

    def _line(self, queue, pid, state, message=False):
        return self.Line.create(
            {"queue_id": queue.id, "shopify_product_id": pid, "state": state, "title": "T", "message": message}
        )

    def _count(self):
        return self.Line.search_count([("store_id", "=", self.store.id)])

    @staticmethod
    def _payload(pid):
        return {"id": int(pid), "title": "Prod %s" % pid, "variants": [{"sku": "SKU-%s" % pid, "price": "10.0"}]}

    # ---- a) specific product -------------------------------------------------
    def test_specific_product_records_done_line_even_with_open_job(self):
        open_line = self._line(self._queue(), "9001", "pending")
        wizard = self.env["shopify.operations.wizard"].sudo().create(
            {"store_id": self.store.id, "operation": "specific_product", "shopify_product_id": "9001"}
        )
        with patch.object(type(self.store), "_get_api_client", return_value=_FakeApi(self._payload("9001"))), \
                patch.object(ProductService, "import_shopify_product", return_value={}) as imp:
            action = wizard._execute_specific_product()
        imp.assert_called_once()
        queue = self.Queue.browse(action["res_id"])
        self.assertEqual(len(queue.line_ids), 1)
        line = queue.line_ids
        self.assertEqual((line.state, line.shopify_product_id, line.shopify_sku), ("done", "9001", "SKU-9001"))
        self.assertEqual(line.message, "Imported via Specific Product")
        self.assertEqual(open_line.state, "pending", "existing open job untouched")

    # ---- b) retry failed / reset to pending ------------------------------------
    def test_retry_failed_skips_product_with_open_line(self):
        open_line = self._line(self._queue(), "P1", "pending")
        q = self._queue()
        dup = self._line(q, "P1", "failed", "boom")
        free = self._line(q, "P2", "failed", "boom2")
        before = self._count()
        res = q.action_retry_failed()
        self.assertEqual(res["tag"], "display_notification")
        self.assertEqual(free.state, "pending")
        self.assertFalse(free.message)
        self.assertEqual(dup.state, "done")
        self.assertTrue(dup.message.startswith("Superseded by open line %s" % open_line.id))
        self.assertIn("boom", dup.message)
        self.assertEqual(open_line.state, "pending")
        self.assertEqual(self._count(), before, "no rows deleted or created")

    def test_retry_failed_without_conflict_keeps_old_behaviour(self):
        q = self._queue()
        a = self._line(q, "R1", "failed", "x")
        self.assertIs(q.action_retry_failed(), True)
        self.assertEqual((a.state, a.message), ("pending", False))

    def test_reset_to_pending_keeps_one_open_line_per_product(self):
        q = self._queue()
        hist = self._line(q, "P3", "done", "Processed successfully.")
        f_old = self._line(q, "P3", "failed", "e1")
        f_new = self._line(q, "P3", "failed", "e2")
        proc = self._line(q, "P4", "processing")
        f4 = self._line(q, "P4", "failed", "e4")
        before = self._count()
        res = q.action_reset_to_pending()
        msg = res["params"]["message"]
        self.assertIn("2 line(s) set to pending", msg)
        self.assertIn("2 failed line(s) closed as superseded", msg)
        self.assertIn("1 line(s) left unchanged", msg)
        self.assertEqual(f_new.state, "pending", "highest id reopened")
        self.assertEqual(f_old.state, "done")
        self.assertIn("Superseded by open line %s" % f_new.id, f_old.message)
        self.assertEqual((hist.state, hist.message), ("done", "Processed successfully."), "history untouched")
        self.assertEqual(proc.state, "pending", "already-open line survives")
        self.assertEqual(f4.state, "done")
        self.assertIn("Superseded by open line %s" % proc.id, f4.message)
        self.assertEqual(self._count(), before)
        self.env.cr.execute(
            """SELECT count(*) FROM (SELECT 1 FROM shopify_product_queue_line
               WHERE store_id=%s AND state IN ('pending','processing')
               GROUP BY shopify_product_id HAVING count(*) > 1) s""",
            (self.store.id,),
        )
        self.assertEqual(self.env.cr.fetchone()[0], 0)

    def test_retry_failed_race_fallback_never_raises(self):
        open_line = self._line(self._queue(), "P5", "processing")
        q = self._queue()
        dup = self._line(q, "P5", "failed", "e5")
        ok = self._line(q, "P6", "failed", "e6")
        # Stale view: the open line is invisible to the pre-check, so the bulk
        # write hits the index and the per-line fallback must handle it.
        with patch.object(type(self.Queue), "_open_lines_by_key_outside", return_value={}), \
                mute_logger("odoo.sql_db"):
            res = q.action_retry_failed()
        self.assertEqual(res["tag"], "display_notification")
        self.assertEqual(ok.state, "pending")
        self.assertEqual(dup.state, "done")
        self.assertTrue(dup.message.startswith("Superseded by open line"))
        self.assertEqual(open_line.state, "processing")

    # ---- c) concurrent enqueue race --------------------------------------------
    def test_enqueue_race_skips_conflict_without_rollback(self):
        other = self._line(self._queue(), "7001", "pending")
        marker = self._queue()  # work done earlier in the same transaction
        with patch.object(ProductQueueService, "_open_product_ids", return_value=set()), \
                mute_logger("odoo.sql_db"):
            queue = self.service._enqueue_products(
                self.store, [self._payload("7001"), self._payload("7002")], "update_date", False, False
            )
        self.assertEqual(queue.line_ids.mapped("shopify_product_id"), ["7002"])
        self.assertTrue(marker.exists(), "earlier work in the transaction was not rolled back")
        self.assertEqual(other.state, "pending")

    def test_fetch_products_into_queue_race(self):
        other = self._line(self._queue(), "8001", "processing")
        queue = self._queue()
        with patch.object(ProductQueueService, "_fetch_products",
                          return_value=[self._payload("8001"), self._payload("8002"), self._payload("8003")]), \
                patch.object(ProductQueueService, "_open_product_ids", return_value=set()), \
                mute_logger("odoo.sql_db"):
            added = self.service.fetch_products_into_queue(queue)
        self.assertEqual(added, 2)
        self.assertEqual(sorted(queue.line_ids.mapped("shopify_product_id")), ["8002", "8003"])
        self.assertEqual(other.state, "processing")

    def test_guarded_create_reraises_other_errors(self):
        queue = self._queue()

        class _OtherUnique(Exception):
            pgcode = "23505"

            class diag:
                constraint_name = "some_other_constraint"

        for exc in (ValueError("boom"), _OtherUnique("dup")):
            with patch.object(type(self.Line), "create", side_effect=exc):
                with self.assertRaises(type(exc)):
                    self.service._create_lines_guarded(
                        [{"queue_id": queue.id, "shopify_product_id": "X1", "state": "pending"}]
                    )
        created, skipped = self.service._create_lines_guarded(
            [{"queue_id": queue.id, "shopify_product_id": "X2", "state": "pending"}]
        )
        self.assertEqual((len(created), skipped), (1, 0))
