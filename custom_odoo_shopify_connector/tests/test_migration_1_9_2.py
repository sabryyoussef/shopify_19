# -*- coding: utf-8 -*-
"""Regression test for migration 19.0.1.9.2 (duplicate open product queue lines).

Before the fix, databases holding several open lines for the same
(store, shopify product) aborted the upgrade on the unique index
``shopify_product_queue_line_open_uniq``. The index is dropped inside the
test transaction (PostgreSQL DDL is transactional, so it is restored on
rollback).
"""
import importlib.util
import os

from odoo.tests import tagged
from odoo.tests.common import TransactionCase

INDEX = "shopify_product_queue_line_open_uniq"


def _load_migration():
    path = os.path.join(
        os.path.dirname(__file__), "..", "migrations", "19.0.1.9.2", "post-migrate.py"
    )
    spec = importlib.util.spec_from_file_location("izone_mig_1_9_2", os.path.abspath(path))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@tagged("post_install", "-at_install", "izone_finance", "migration_1_9_2")
class TestMigration1192OpenDuplicates(TransactionCase):
    def setUp(self):
        super().setUp()
        self.mig = _load_migration()
        self.cr = self.env.cr
        self.cr.execute("DROP INDEX IF EXISTS %s" % INDEX)
        Store = self.env["shopify.store"].sudo()
        self.store = Store.create(
            {"name": "Mig Store A", "shop_url": "https://mig-a.myshopify.com", "access_token": "x", "active": True}
        )
        self.store_b = Store.create(
            {"name": "Mig Store B", "shop_url": "https://mig-b.myshopify.com", "access_token": "x", "active": True}
        )
        Queue = self.env["shopify.product.queue"].sudo()
        self.queues = [Queue.create({"store_id": self.store.id}) for _i in range(4)]
        self.queue_b = Queue.create({"store_id": self.store_b.id})
        self.Line = self.env["shopify.product.queue.line"].sudo()

    def _line(self, queue, pid, state, message=False):
        return self.Line.create(
            {"queue_id": queue.id, "shopify_product_id": pid, "state": state, "title": "T", "message": message}
        )

    def _index_exists(self):
        self.cr.execute("SELECT 1 FROM pg_indexes WHERE indexname = %s", (INDEX,))
        return bool(self.cr.fetchone())

    def test_dedupe_keeps_one_open_line_and_creates_index(self):
        q1, q2, q3, q4 = self.queues
        # key P1: three processing duplicates -> highest id survives
        p1 = [self._line(q, "P1", "processing") for q in (q1, q2, q3)]
        # key P2: processing beats a newer pending line
        p2_proc = self._line(q1, "P2", "processing")
        p2_pend = self._line(q2, "P2", "pending", message="earlier note")
        p2_pend2 = self._line(q3, "P2", "pending")
        # history rows (not open) must stay untouched
        hist_done = self._line(q4, "P1", "done", message="Processed successfully.")
        hist_failed = self._line(q4, "P2", "failed", message="boom")
        # same product id on another store is a different key
        other_store = self._line(self.queue_b, "P1", "pending")
        # single open line: untouched
        single = self._line(q4, "P3", "pending")
        self.env.flush_all()
        self.cr.execute("SELECT count(*) FROM shopify_product_queue_line")
        total_before = self.cr.fetchone()[0]

        self.mig.migrate(self.cr, "19.0.1.5.0")
        self.env.invalidate_all()

        self.assertTrue(self._index_exists())
        self.cr.execute("SELECT count(*) FROM shopify_product_queue_line")
        self.assertEqual(self.cr.fetchone()[0], total_before, "no row may be deleted")

        survivor_p1 = p1[-1]
        self.assertEqual(survivor_p1.state, "processing")
        for loser in p1[:-1]:
            self.assertEqual(loser.state, "done")
            self.assertIn("Superseded by open line %s" % survivor_p1.id, loser.message)
            self.assertIn("migration 19.0.1.9.2", loser.message)

        self.assertEqual(p2_proc.state, "processing")
        for loser in (p2_pend, p2_pend2):
            self.assertEqual(loser.state, "done")
            self.assertIn("Superseded by open line %s" % p2_proc.id, loser.message)
        self.assertTrue(p2_pend.message.endswith("earlier note"), "previous message is preserved")

        self.assertEqual((hist_done.state, hist_done.message), ("done", "Processed successfully."))
        self.assertEqual((hist_failed.state, hist_failed.message), ("failed", "boom"))
        self.assertEqual(other_store.state, "pending")
        self.assertEqual(single.state, "pending")
        self.assertFalse(other_store.message)

        # exactly one open line per (store, product)
        self.cr.execute(
            """SELECT store_id, shopify_product_id, count(*) FROM shopify_product_queue_line
               WHERE state IN ('pending', 'processing') AND id = ANY(%s)
               GROUP BY 1, 2 HAVING count(*) > 1""",
            ([l.id for l in p1 + [p2_proc, p2_pend, p2_pend2, other_store, single]],),
        )
        self.assertFalse(self.cr.fetchall())

    def test_second_run_is_noop(self):
        q1, q2 = self.queues[:2]
        a = self._line(q1, "P9", "pending")
        b = self._line(q2, "P9", "pending")
        self.env.flush_all()
        self.mig.migrate(self.cr, "19.0.1.5.0")
        self.env.invalidate_all()
        self.assertEqual((a.state, b.state), ("done", "pending"))
        snapshot = (a.message, a.write_date, b.message, b.state)
        closed = self.mig.dedupe_open_queue_lines(self.cr)
        self.mig.migrate(self.cr, "19.0.1.5.0")
        self.env.invalidate_all()
        self.assertEqual(closed, 0)
        self.assertEqual((a.message, a.write_date, b.message, b.state), snapshot)
        self.assertEqual(a.message.count("Superseded"), 1)
        self.assertTrue(self._index_exists())

    def test_migration_without_duplicates_only_ensures_index(self):
        line = self._line(self.queues[0], "P5", "pending")
        self.env.flush_all()
        self.assertEqual(self.mig.dedupe_open_queue_lines(self.cr), 0)
        self.mig.ensure_open_unique_index(self.cr)
        self.env.invalidate_all()
        self.assertEqual(line.state, "pending")
        self.assertTrue(self._index_exists())
