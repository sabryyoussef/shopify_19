# -*- coding: utf-8 -*-
"""WP1: Shopify order uniqueness (DB enforcement + idempotent get-or-create)."""
from unittest.mock import patch

import psycopg2

from odoo.tests import tagged
from odoo.tests.common import TransactionCase
from odoo.tools import mute_logger

from ..services.order_service import OrderService, ShopifyOrderConcurrentImport


@tagged("post_install", "-at_install", "wp1")
class TestWp1OrderUniqueness(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        Store = cls.env["shopify.store"].sudo()
        ship = cls.env["product.product"].create({"name": "WP1 Ship", "type": "service"})
        vals = {
            "access_token": "dummy",
            "active": True,
            "auto_create_product_if_not_found": True,
            "delivery_product_id": ship.id,
        }
        cls.store_a = Store.create(dict(vals, name="WP1 A", shop_url="https://wp1-a.myshopify.com"))
        cls.store_b = Store.create(dict(vals, name="WP1 B", shop_url="https://wp1-b.myshopify.com"))
        cls.partner = cls.env["res.partner"].create({"name": "WP1 Customer"})
        cls.svc = OrderService(cls.env)

    def _payload(self, oid):
        return {
            "id": oid,
            "name": "#W%s" % oid,
            "email": "wp1@example.com",
            "customer": {"id": 7001, "email": "wp1@example.com", "first_name": "W", "last_name": "P"},
            "line_items": [
                {"id": 1, "variant_id": 7011, "sku": "WP1-SKU", "name": "WP1 Item", "price": "10.00", "quantity": 1}
            ],
            "financial_status": "pending",
            "total_price": "10.00",
        }

    def _count(self, oid, store=None):
        dom = [("shopify_order_id", "=", str(oid))]
        if store is not None:
            dom.append(("shopify_instance_id", "=", store.id if store else False))
        return self.env["sale.order"].search_count(dom)

    def _maps(self, oid, store):
        return self.env["shopify.order.map"].sudo().search_count(
            [("store_id", "=", store.id), ("shopify_order_id", "=", str(oid))]
        )

    def _raw_so(self, oid, store):
        return self.env["sale.order"].create({
            "partner_id": self.partner.id,
            "shopify_order_id": str(oid),
            "shopify_instance_id": store.id if store else False,
        })

    # --- schema -----------------------------------------------------------
    def test_00_schema_objects_exist(self):
        cr = self.env.cr
        cr.execute("SELECT indexdef FROM pg_indexes WHERE indexname=%s", (OrderService.SO_UNIQUE_CONSTRAINT,))
        row = cr.fetchone()
        self.assertTrue(row, "unique index missing on sale_order")
        self.assertIn("UNIQUE", row[0])
        self.assertIn("COALESCE(shopify_instance_id, 0)", row[0])
        self.assertIn("WHERE", row[0])
        cr.execute("SELECT pg_get_constraintdef(oid) FROM pg_constraint WHERE conname=%s",
                   (OrderService.MAP_UNIQUE_CONSTRAINT,))
        row = cr.fetchone()
        self.assertTrue(row, "unique constraint missing on shopify_order_map")
        self.assertIn("UNIQUE (store_id, shopify_order_id)", row[0])

    # --- import paths -------------------------------------------------------
    def test_01_first_import(self):
        so = self.svc.create_order_from_payload(self._payload("W1001"), self.store_a)
        self.assertEqual(so.shopify_order_id, "W1001")
        self.assertEqual(so.shopify_instance_id, self.store_a)
        self.assertEqual(self._count("W1001"), 1)
        self.assertEqual(self._maps("W1001", self.store_a), 1)

    def test_02_duplicate_webhook_is_idempotent(self):
        p = self._payload("W1002")
        first = self.svc.create_order_from_payload(p, self.store_a)
        second = self.svc.create_order_from_payload(dict(p), self.store_a)
        self.assertEqual(first, second)
        self.assertEqual(self._count("W1002"), 1)
        self.assertEqual(self._maps("W1002", self.store_a), 1)

    def test_03_same_id_different_stores(self):
        a = self.svc.create_order_from_payload(self._payload("W1003"), self.store_a)
        b = self.svc.create_order_from_payload(self._payload("W1003"), self.store_b)
        self.assertNotEqual(a, b)
        self.assertEqual(self._count("W1003", self.store_a), 1)
        self.assertEqual(self._count("W1003", self.store_b), 1)

    def test_04_existing_mapping_is_reused(self):
        target = self.env["sale.order"].create({"partner_id": self.partner.id})
        self.env["shopify.order.map"].sudo().create(
            {"store_id": self.store_a.id, "shopify_order_id": "W1004", "odoo_order_id": target.id}
        )
        got = self.svc.create_order_from_payload(self._payload("W1004"), self.store_a)
        self.assertEqual(got, target)
        self.assertEqual(self._maps("W1004", self.store_a), 1)

    def test_05_null_and_non_shopify_orders_unconstrained(self):
        SO = self.env["sale.order"]
        o1 = SO.create({"partner_id": self.partner.id})
        o2 = SO.create({"partner_id": self.partner.id, "shopify_instance_id": self.store_a.id})
        o3 = SO.create({"partner_id": self.partner.id, "shopify_order_id": ""})
        o4 = SO.create({"partner_id": self.partner.id, "shopify_order_id": ""})
        self.env.flush_all()
        self.assertEqual(len(o1 | o2 | o3 | o4), 4)

    def test_06_legacy_no_store_order_found(self):
        legacy = self._raw_so("W1006", None)
        got = self.svc.create_order_from_payload(self._payload("W1006"), self.store_a)
        self.assertEqual(got, legacy)
        self.assertEqual(self._count("W1006"), 1)

    # --- DB enforcement ------------------------------------------------------
    @mute_logger("odoo.sql_db")
    def test_07_db_rejects_duplicate_same_store(self):
        self._raw_so("W1007", self.store_a)
        self.env.flush_all()
        with self.assertRaises(psycopg2.errors.UniqueViolation) as cm:
            with self.env.cr.savepoint():
                self._raw_so("W1007", self.store_a)
                self.env.flush_all()
        self.assertEqual(cm.exception.diag.constraint_name, OrderService.SO_UNIQUE_CONSTRAINT)
        # transaction still usable after the failed savepoint
        self.assertEqual(self._count("W1007"), 1)

    @mute_logger("odoo.sql_db")
    def test_08_db_rejects_duplicate_without_store(self):
        self._raw_so("W1008", None)
        self.env.flush_all()
        with self.assertRaises(psycopg2.errors.UniqueViolation):
            with self.env.cr.savepoint():
                self._raw_so("W1008", None)
                self.env.flush_all()

    @mute_logger("odoo.sql_db")
    def test_09_map_constraint_enforced(self):
        so = self.env["sale.order"].create({"partner_id": self.partner.id})
        Map = self.env["shopify.order.map"].sudo()
        Map.create({"store_id": self.store_a.id, "shopify_order_id": "W1009", "odoo_order_id": so.id})
        self.env.flush_all()
        with self.assertRaises(psycopg2.errors.UniqueViolation) as cm:
            with self.env.cr.savepoint():
                Map.create({"store_id": self.store_a.id, "shopify_order_id": "W1009", "odoo_order_id": so.id})
                self.env.flush_all()
        self.assertEqual(cm.exception.diag.constraint_name, OrderService.MAP_UNIQUE_CONSTRAINT)
        # get-or-create never duplicates
        self.svc._ensure_order_mapping(self.store_a, "W1009", so)
        self.assertEqual(self._maps("W1009", self.store_a), 1)

    # --- race path (concurrent create simulated) ---------------------------
    @mute_logger("odoo.sql_db")
    def test_10_concurrent_create_returns_existing(self):
        """Another transaction inserted the order after our lookup: our create
        hits the unique index inside a savepoint and the existing order is
        returned; the outer transaction stays usable."""
        winner = self._raw_so("W1010", self.store_a)
        self.env.flush_all()
        real_find = OrderService._find_existing_order
        calls = {"n": 0}

        def fake_find(svc, payload, store):
            calls["n"] += 1
            if calls["n"] == 1:
                return False  # lookup happened "before" the other txn committed
            return real_find(svc, payload, store)

        with patch.object(OrderService, "_find_existing_order", fake_find):
            got = self.svc.create_order_from_payload(self._payload("W1010"), self.store_a)
        self.assertEqual(got, winner)
        self.assertGreaterEqual(calls["n"], 2)
        self.assertEqual(self._count("W1010"), 1)
        self.env.cr.execute("SELECT 1")  # cursor not aborted

    def test_11_other_integrity_errors_are_reraised(self):
        exc = psycopg2.errors.UniqueViolation()
        self.assertFalse(OrderService._is_unique_violation(exc, OrderService.SO_UNIQUE_CONSTRAINT))
        self.assertFalse(OrderService._is_unique_violation(ValueError(), OrderService.SO_UNIQUE_CONSTRAINT))

    def test_12_copy_does_not_duplicate_shopify_id(self):
        so = self._raw_so("W1012", self.store_a)
        dup = so.copy()
        self.assertFalse(dup.shopify_order_id)

    def test_13_advisory_lock_is_taken(self):
        self.svc._lock_shopify_order(self.store_a, "W1013")
        self.env.cr.execute(
            "SELECT count(*) FROM pg_locks WHERE locktype='advisory' AND pid=pg_backend_pid()"
        )
        self.assertGreaterEqual(self.env.cr.fetchone()[0], 1)

    @mute_logger("odoo.sql_db")
    def test_14_pre_migrate_aborts_on_duplicates_without_deleting(self):
        import importlib.util
        import os
        path = os.path.join(os.path.dirname(__file__), "..", "migrations", "19.0.1.9.31", "pre-migrate.py")
        spec = importlib.util.spec_from_file_location("wp1_pre_migrate", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        cr = self.env.cr
        mod.migrate(cr, "19.0.1.9.30")  # clean data: no exception
        class _Rollback(Exception):
            pass
        with self.assertRaises(_Rollback), cr.savepoint():
            cr.execute("DROP INDEX %s" % OrderService.SO_UNIQUE_CONSTRAINT)
            a = self._raw_so("W1014", self.store_a)
            self.env.flush_all()
            cr.execute("INSERT INTO sale_order (name, partner_id, partner_invoice_id, partner_shipping_id, company_id, date_order, state, shopify_order_id, shopify_instance_id, pricelist_id, currency_id, picking_policy) "
                       "SELECT name||'-dup', partner_id, partner_invoice_id, partner_shipping_id, company_id, date_order, state, shopify_order_id, shopify_instance_id, pricelist_id, currency_id, COALESCE(picking_policy, 'direct') FROM sale_order WHERE id=%s", (a.id,))
            with self.assertRaisesRegex(Exception, "WP1 uniqueness migration aborted"):
                mod.migrate(cr, "19.0.1.9.30")
            cr.execute("SELECT count(*) FROM sale_order WHERE shopify_order_id='W1014'")
            self.assertEqual(cr.fetchone()[0], 2, "pre-migrate must not delete")
            raise _Rollback()  # roll back the dropped index + dup row
        self.env.invalidate_all()
        cr.execute("SELECT 1 FROM pg_indexes WHERE indexname=%s", (OrderService.SO_UNIQUE_CONSTRAINT,))
        self.assertTrue(cr.fetchone(), "unique index restored after rollback")

    # --- WP1-F1: legacy constraint migration ----------------------------------
    def _premigrate(self):
        import importlib.util
        import os
        path = os.path.join(os.path.dirname(__file__), "..", "migrations", "19.0.1.9.31", "pre-migrate.py")
        spec = importlib.util.spec_from_file_location("wp1_pre_migrate_f1", path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod

    def _legacy_setup(self, cr, mod, oid):
        so = self._raw_so(oid, self.store_a)
        self.env.flush_all()
        cr.execute('DROP INDEX "%s"' % mod.NEW_INDEX)
        cr.execute('ALTER TABLE sale_order ADD CONSTRAINT "%s" UNIQUE (shopify_order_id)' % mod.LEGACY_CONSTRAINT)
        self.assertTrue(mod.legacy_constraint_exists(cr))
        self.assertFalse(mod.new_index_is_valid(cr))
        return so

    def _assert_index_restored(self, cr, mod):
        self.env.invalidate_all()
        self.assertTrue(mod.new_index_is_valid(cr), "per-store index restored after rollback")
        self.assertFalse(mod.legacy_constraint_exists(cr))

    def test_15_legacy_constraint_present_is_replaced_after_validation(self):
        mod, cr = self._premigrate(), self.env.cr

        class _Rollback(Exception):
            pass
        with self.assertRaises(_Rollback), cr.savepoint():
            so = self._legacy_setup(cr, mod, "W1015")
            cr.execute("SELECT count(*) FROM sale_order")
            before = cr.fetchone()[0]
            mod.migrate(cr, "19.0.1.9.30")
            self.assertFalse(mod.legacy_constraint_exists(cr), "legacy constraint dropped")
            self.assertTrue(mod.new_index_is_valid(cr), "new index valid")
            cr.execute("SELECT count(*) FROM sale_order")
            self.assertEqual(cr.fetchone()[0], before, "no rows deleted")
            # same id now allowed in another store, still rejected in same store
            with cr.savepoint():
                self._raw_so("W1015", self.store_b)
                self.env.flush_all()
            with self.assertRaises(psycopg2.errors.UniqueViolation), mute_logger("odoo.sql_db"), cr.savepoint():
                cr.execute("INSERT INTO sale_order (name, partner_id, partner_invoice_id, partner_shipping_id, company_id, date_order, state, shopify_order_id, shopify_instance_id, picking_policy) "
                           "SELECT name||'-dup', partner_id, partner_invoice_id, partner_shipping_id, company_id, date_order, state, shopify_order_id, shopify_instance_id, COALESCE(picking_policy, 'direct') FROM sale_order WHERE id=%s", (so.id,))
            raise _Rollback()
        self._assert_index_restored(cr, mod)

    def test_16_legacy_constraint_absent_is_noop(self):
        mod, cr = self._premigrate(), self.env.cr
        self.assertFalse(mod.legacy_constraint_exists(cr))
        self.assertFalse(mod.replace_legacy_constraint(cr))
        mod.migrate(cr, "19.0.1.9.30")
        self.assertTrue(mod.new_index_is_valid(cr))

    def test_17_legacy_kept_and_abort_when_index_invalid(self):
        mod, cr = self._premigrate(), self.env.cr

        class _Rollback(Exception):
            pass
        with self.assertRaises(_Rollback), cr.savepoint():
            self._legacy_setup(cr, mod, "W1017")
            cr.execute("SELECT count(*) FROM sale_order")
            before = cr.fetchone()[0]
            with patch.object(mod, "new_index_is_valid", return_value=False), \
                    self.assertRaisesRegex(mod.Wp1MigrationAbort, "not valid"), mute_logger(mod.__name__):
                mod.migrate(cr, "19.0.1.9.30")
            self.assertTrue(mod.legacy_constraint_exists(cr), "legacy constraint must be kept")
            cr.execute("SELECT count(*) FROM sale_order")
            self.assertEqual(cr.fetchone()[0], before, "no rows deleted")
            raise _Rollback()
        self._assert_index_restored(cr, mod)

    # --- WP1-F1: unique violation but conflicting row invisible -----------------
    def test_18_invisible_conflicting_order_raises_clear_error(self):
        self._raw_so("W1018", self.store_a)
        self.env.flush_all()
        with patch.object(OrderService, "_find_existing_order", return_value=False) as find, \
                mute_logger("odoo.sql_db"), self.assertRaisesRegex(ShopifyOrderConcurrentImport, "retry in a new transaction"):
            self.svc.create_order_from_payload(self._payload("W1018"), self.store_a)
        self.assertTrue(2 <= find.call_count <= 5, "bounded re-reads, no endless loop (%s)" % find.call_count)
        self.assertEqual(self._count("W1018"), 1)

    def test_19_invisible_conflicting_mapping_raises_clear_error(self):
        so = self._raw_so("W1019", self.store_a)
        Map = self.env["shopify.order.map"].sudo()
        Map.create({"store_id": self.store_a.id, "shopify_order_id": "W1019", "odoo_order_id": so.id})
        self.env.flush_all()
        with patch.object(type(Map), "search", return_value=Map.browse()), mute_logger("odoo.sql_db"), \
                self.assertRaisesRegex(ShopifyOrderConcurrentImport, "retry in a new transaction"):
            self.svc._ensure_order_mapping(self.store_a, "W1019", so)
        self.assertEqual(self._maps("W1019", self.store_a), 1)

    # --- WP1-F2: exact index definition validation -----------------------------
    def test_20_real_index_matches_expected_definition(self):
        mod = self._premigrate()
        self.assertEqual(mod.index_definition_problems(self.env.cr), [])

    def _mismatch_case(self, create_sql, expect):
        mod, cr = self._premigrate(), self.env.cr

        class _Rollback(Exception):
            pass
        with self.assertRaises(_Rollback), cr.savepoint():
            self._legacy_setup(cr, mod, "W2%03d" % (abs(hash(create_sql)) % 1000))
            cr.execute(create_sql % mod.NEW_INDEX)
            problems = mod.index_definition_problems(cr)
            self.assertTrue(any(expect in p for p in problems), problems)
            with self.assertRaisesRegex(mod.Wp1MigrationAbort, "does not match"), mute_logger(mod.__name__):
                mod.migrate(cr, "19.0.1.9.30")
            self.assertTrue(mod.legacy_constraint_exists(cr), "legacy constraint must be kept")
            raise _Rollback()
        self._assert_index_restored(cr, mod)

    def test_21_mismatch_not_unique(self):
        self._mismatch_case('CREATE INDEX "%s" ON sale_order (COALESCE(shopify_instance_id, 0), shopify_order_id) '
                            "WHERE shopify_order_id IS NOT NULL AND shopify_order_id <> ''", "not UNIQUE")

    def test_22_mismatch_missing_predicate(self):
        self._mismatch_case('CREATE UNIQUE INDEX "%s" ON sale_order (COALESCE(shopify_instance_id, 0), shopify_order_id)',
                            "partial predicate")

    def test_23_mismatch_wrong_expression_and_columns(self):
        self._mismatch_case('CREATE UNIQUE INDEX "%s" ON sale_order (shopify_instance_id, shopify_order_id) '
                            "WHERE shopify_order_id IS NOT NULL AND shopify_order_id <> ''", "key expression")

    def test_24_mismatch_wrong_predicate(self):
        self._mismatch_case('CREATE UNIQUE INDEX "%s" ON sale_order (COALESCE(shopify_instance_id, 0), shopify_order_id) '
                            "WHERE shopify_order_id IS NOT NULL", "partial predicate")

    # --- WP1-F2: retry classification / webhook intake -------------------------
    def test_25_concurrency_conflicts_are_transient(self):
        from ..services.retry_policy import classify_exception, is_db_concurrency_conflict
        for exc in (ShopifyOrderConcurrentImport("x"), psycopg2.errors.SerializationFailure("x"),
                    psycopg2.extensions.TransactionRollbackError("x"), psycopg2.errors.DeadlockDetected("x")):
            self.assertTrue(is_db_concurrency_conflict(exc), exc)
            self.assertTrue(classify_exception(exc)[0], exc)
        try:
            try:
                raise psycopg2.errors.SerializationFailure("inner")
            except Exception as inner:
                raise RuntimeError("wrapped") from inner
        except RuntimeError as wrapped:
            self.assertTrue(is_db_concurrency_conflict(wrapped))
        self.assertFalse(is_db_concurrency_conflict(ValueError("boom")))
        self.assertFalse(is_db_concurrency_conflict(psycopg2.errors.UniqueViolation("dup")))

    def test_26_webhook_conflict_is_reraised_without_failed_event(self):
        import json as _json
        Handler = self.env["shopify.webhook.handler"].sudo()
        body = _json.dumps(self._payload("W1026")).encode()
        with patch.object(type(Handler), "validate_webhook_request", return_value=(True, "")), \
                patch.object(type(Handler), "_route_operation", side_effect=ShopifyOrderConcurrentImport("conflict")), \
                self.assertRaises(ShopifyOrderConcurrentImport):
            Handler.ingest_webhook(store=self.store_a, raw_data=body, hmac_header="x", webhook_id="wp1-wh-26",
                                   topic="orders/create", shop_domain="wp1-a.myshopify.com")
        ev = self.env["shopify.webhook.event"].sudo().search([("webhook_id", "=", "wp1-wh-26")])
        self.assertNotIn("failed", ev.mapped("status"), "conflict must not be persisted as failed")
