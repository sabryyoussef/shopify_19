# -*- coding: utf-8 -*-
"""WP6-B3: fail-closed reconciliation, return verification, rollback, concurrency, CRP."""
import json
import threading
import uuid
from unittest.mock import patch

import odoo
from odoo import SUPERUSER_ID, api
from odoo.modules.registry import Registry
from odoo.sql_db import db_connect
from odoo.orm.environments import Transaction
from odoo.tests import BaseCase, TransactionCase, get_db_name, tagged

from odoo.addons.izone_shipping_workflow.models import izone_shipment as shipment_mod
from odoo.addons.izone_shipping_workflow.tests.bosta_trusted import trusted_bosta_ingest

FAKE_WIZARD = {"type": "ir.actions.act_window", "res_model": "confirm.stock.sms", "res_id": 1}


def _setup_company(env):
    env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
    env.company.write({"stock_confirmation_type": "sms", "stock_text_confirmation": True,
                       "has_received_warning_stock_sms": False})


@tagged("post_install", "-at_install", "izone_wp6b3")
class TestStockSafetyB3(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        _setup_company(cls.env)
        cls.wh = cls.env["stock.warehouse"].search([("company_id", "=", cls.env.company.id)], limit=1)
        cls.stock = cls.wh.lot_stock_id
        cls.customers = cls.env.ref("stock.stock_location_customers")
        cls.partner = cls.env["res.partner"].create({"name": "WP6B3 Test Customer", "phone": "+20100000000"})
        cls.Shipment = cls.env["izone.shipment"]

    def setUp(self):
        super().setUp()
        p = patch.object(odoo.modules.module, "current_test", False)
        p.start()
        self.addCleanup(p.stop)

    def _product(self, name, qty):
        product = self.env["product.product"].create({"name": name, "type": "consu", "is_storable": True})
        if qty:
            self.env["stock.quant"]._update_available_quantity(product, self.stock, qty)
        return product

    def _order(self, product, qty, confirm=True, ref=None):
        so = self.env["sale.order"].create({
            "partner_id": self.partner.id, "warehouse_id": self.wh.id, "client_order_ref": ref,
            "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": qty})],
        })
        if confirm:
            so.action_confirm()
        return so

    def _out(self, so):
        return so.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")

    def _event(self, sh, key, raw="delivered", state="delivered_to_customer"):
        return self.Shipment.ingest_event(key, "shopify", raw, state, order=sh.sale_order_id, shipment=sh)

    def _handover(self, sh, pickings, key=None):
        key = key or "test:bosta:handover:%s" % sh.id
        return trusted_bosta_ingest(sh, key)

    # 1. partial handover + open backorder -> Delivered needs review
    def test_b3_01_partial_backorder_delivered_needs_review(self):
        product = self._product("B3 partial", 3)
        so = self._order(product, 5)
        out = self._out(so)
        sh = self.Shipment.for_order(so)
        self._handover(sh, out)
        backorder = so.picking_ids.filtered(lambda p: p.backorder_id == out)
        self.assertEqual(len(backorder), 1)
        pickings_before = set(so.picking_ids.ids)
        moves_before = self.env["stock.move"].search_count([("sale_line_id", "in", so.order_line.ids)])
        ev = self._event(sh, "b3-partial")
        self.assertEqual(ev.state, "needs_review")
        self.assertIn("Delivery incomplete", ev.result_message)
        self.assertIn("outstanding", ev.result_message)
        self.assertFalse(sh.customer_delivered)
        self.assertEqual(sh.lifecycle_state, "handed_to_courier")
        self.assertFalse(sh.customer_picking_ids)
        self.assertEqual(set(so.picking_ids.ids), pickings_before)
        self.assertEqual(self.env["stock.move"].search_count([("sale_line_id", "in", so.order_line.ids)]), moves_before)
        self.assertEqual(so.order_line.qty_delivered, 0.0)
        rec = sh._izone_reconcile()[product.id]
        self.assertEqual((rec["ordered"], rec["handed"], rec["delivered"], rec["in_transit"]), (5.0, 3.0, 0.0, 3.0))

    # 2a. no outgoing picking
    def test_b3_02_delivered_without_outgoing_picking(self):
        product = self._product("B3 nopick", 5)
        so = self._order(product, 2, confirm=False)
        self.assertFalse(so.picking_ids)
        sh = self.Shipment.for_order(so)
        ev = self._event(sh, "b3-nopick")
        self.assertEqual(ev.state, "needs_review")
        self.assertFalse(sh.customer_delivered)
        self.assertNotEqual(sh.lifecycle_state, "delivered_to_customer")

    # 2b. cancelled pickings only
    def test_b3_03_delivered_with_cancelled_pickings_only(self):
        product = self._product("B3 cancel", 5)
        so = self._order(product, 2)
        out = self._out(so)
        out.action_cancel()
        self.assertEqual(out.state, "cancel")
        sh = self.Shipment.for_order(so)
        ev = self._event(sh, "b3-cancel")
        self.assertEqual(ev.state, "needs_review")
        self.assertFalse(sh.customer_delivered)
        self.assertEqual(so.order_line.qty_delivered, 0.0)

    # 2c. already fully delivered (idempotent) with no eligible picking is accepted
    def test_b3_04_already_delivered_no_eligible_picking_ok(self):
        product = self._product("B3 prior", 5)
        so = self._order(product, 2)
        out = self._out(so)
        out.move_ids.picked = True
        self.Shipment._izone_validate_picking(out)
        self.assertEqual(out.state, "done")
        sh = self.Shipment.for_order(so)
        ev = self._event(sh, "b3-prior")
        self.assertEqual(ev.state, "processed")
        self.assertTrue(sh.customer_delivered)
        self.assertIn(out, sh.customer_picking_ids)

    # 3a. return without anything handed over -> not returned
    def test_b3_05_return_zero_transit_not_returned(self):
        product = self._product("B3 ret0", 5)
        so = self._order(product, 2)
        sh = self.Shipment.for_order(so)
        sh.handover_pickings(self._out(so))  # fulfilled: ready only
        ev = self._event(sh, "b3-ret0", raw="returned", state="returned_to_stock")
        self.assertEqual(ev.state, "needs_review")
        self.assertIn("handed over", ev.result_message)
        self.assertFalse(sh.returned_to_stock)
        self.assertNotEqual(sh.lifecycle_state, "returned_to_stock")

    # 3b. transit inventory missing (inconsistent) -> not returned, no partial move
    def test_b3_06_return_missing_transit_stock_not_returned(self):
        product = self._product("B3 retmiss", 5)
        so = self._order(product, 2)
        sh = self.Shipment.for_order(so)
        self._handover(sh, self._out(so))
        transit = sh.transit_location_id
        self.env["stock.quant"]._update_available_quantity(product, transit, -2)
        ev = self._event(sh, "b3-retmiss", raw="returned", state="returned_to_stock")
        self.assertEqual(ev.state, "needs_review")
        self.assertIn("Courier/Transit holds", ev.result_message)
        self.assertFalse(sh.returned_to_stock)
        self.assertFalse(sh.return_picking_ids)

    # 3c. verified return
    def test_b3_07_return_verified(self):
        product = self._product("B3 retok", 5)
        so = self._order(product, 2)
        sh = self.Shipment.for_order(so)
        self._handover(sh, self._out(so))
        ev = self._event(sh, "b3-retok", raw="returned", state="returned_to_stock")
        self.assertEqual(ev.state, "processed")
        self.assertTrue(sh.returned_to_stock)
        self.assertEqual(sh.return_picking_ids.state, "done")
        rec = sh._izone_reconcile()[product.id]
        self.assertEqual((rec["handed"], rec["returned"], rec["in_transit"]), (2.0, 2.0, 0.0))
        self.assertEqual(product.with_context(location=self.stock.id).qty_available, 5.0)

    # 4. multi-picking rollback
    def test_b3_08_multi_picking_rollback(self):
        product = self._product("B3 multi", 10)
        so1, so2 = self._order(product, 2), self._order(product, 3)
        out1, out2 = self._out(so1), self._out(so2)
        sh = self.Shipment.for_order(so1)
        Picking = type(self.env["stock.picking"])
        orig = Picking.button_validate
        calls = []

        def second_fails(picking):
            calls.append(picking.id)
            return orig(picking) if len(calls) == 1 else FAKE_WIZARD

        event = trusted_bosta_ingest(sh, "b3:multi-rollback", process=False)
        with patch.object(Picking, "button_validate", second_fails):
            with self.assertRaises(shipment_mod.IzonePickingNotDone):
                sh.handover_pickings(out1 | out2, source_event=event)
        self.assertEqual(len(calls), 2)
        self.assertEqual(out1.state, "assigned")
        self.assertEqual(out2.state, "assigned")
        self.assertEqual(out1.location_dest_id, self.customers)
        self.assertFalse(out1.izone_transit_handover)
        self.assertFalse(sh.handover_picking_ids)
        self.assertEqual(self.env["stock.move"].search_count(
            [("picking_id", "in", (out1 | out2).ids), ("state", "=", "done")]), 0)
        self.assertEqual(product.with_context(location=sh.transit_location_id.id).qty_available, 0.0)

    # 5. CRP pickup + split good/damaged receipt (existing behaviour)
    def test_b3_09_crp_pickup_and_split_receipt(self):
        product = self._product("B3 crp", 5)
        so = self._order(product, 2, ref="#WP6B3CRP1#")
        sh = self.Shipment.for_order(so)
        self.assertEqual(self._event(sh, "b3-crp-deliv").state, "processed")
        self.assertEqual(so.order_line.qty_delivered, 2.0)
        ret = self.env["izone.return.order"].create({
            "sale_order_id": so.id,
            "line_ids": [(0, 0, {"product_id": product.id, "sale_order_line_id": so.order_line.id, "qty_requested": 2})],
        })
        Crp = self.env["izone.return.order"]
        not_crp = Crp.ingest_bosta_crp({"type": {"code": 10}, "state": {"code": 23}, "trackingNumber": "B3T1"})
        self.assertFalse(not_crp)
        ev = Crp.ingest_bosta_crp({"type": {"code": 25, "value": "CUSTOMER_RETURN_PICKUP"}, "state": {"code": 23},
                                   "trackingNumber": "B3T1", "businessReference": "#WP6B3CRP1#"})
        self.assertEqual(ev.state, "processed")
        self.assertEqual(ev.result_message, "picked_up")
        self.assertEqual(ret.state, "picked_up")
        pickup = ret.picking_ids.filtered("izone_return_pickup")
        self.assertEqual(pickup.state, "done")
        self.assertEqual(pickup.location_id, self.customers)
        dup = Crp.ingest_bosta_crp({"type": {"code": 25, "value": "CUSTOMER_RETURN_PICKUP"}, "state": {"code": 23},
                                    "trackingNumber": "B3T1", "businessReference": "#WP6B3CRP1#"})
        self.assertEqual(dup, ev)
        self.assertEqual(len(ret.picking_ids.filtered("izone_return_pickup")), 1)
        ret.action_confirm_receipt({ret.line_ids.id: {"good": 1, "damaged": 1}})
        line = ret.line_ids
        self.assertEqual((line.qty_received_good, line.qty_received_damaged, line.qty_received), (1.0, 1.0, 2.0))
        receipts = ret.picking_ids.filtered("izone_return_receipt")
        self.assertEqual(len(receipts), 2)
        self.assertTrue(all(p.state == "done" for p in receipts))
        damaged = receipts.filtered("izone_return_damaged")
        self.assertNotEqual(damaged.location_dest_id, self.stock)
        self.assertEqual(product.with_context(location=self.stock.id).qty_available, 4.0)
        self.assertEqual(ret.state, "warehouse_received")
        # the outbound shipment stays delivered; CRP receipts do not reopen it
        self.assertTrue(sh.customer_delivered)
        ret.action_confirm_receipt({ret.line_ids.id: {"good": 1, "damaged": 1}})
        self.assertEqual(len(ret.picking_ids.filtered("izone_return_receipt")), 2)


@tagged("post_install", "-at_install", "izone_wp6b3", "izone_wp6b3_concurrency")
class TestConcurrentDeliveredEvent(BaseCase):
    """Two independent PG connections deliver the same shipment. Commits to the disposable test DB."""

    def test_b3_10_concurrent_duplicate_delivered(self):
        # Registry.cursor() returns the shared TestCursor while tests run; use real,
        # independent PostgreSQL connections instead.
        dbname = get_db_name()
        real_registry = Registry(dbname)

        class _Conn:
            def cursor(self):
                cr = db_connect(dbname).cursor()
                cr.execute("SET lock_timeout = '10s'")
                # bind the registry here: Registry(dbname) in a thread would wait for
                # the registry lock held by the test runner's main thread
                cr.transaction = Transaction(real_registry)
                return cr

        registry = _Conn()
        with patch.object(odoo.modules.module, "current_test", False):
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                _setup_company(env)
                wh = env["stock.warehouse"].search([("company_id", "=", env.company.id)], limit=1)
                partner = env["res.partner"].create({"name": "WP6B3 Conc Customer", "phone": "+20100000001"})
                product = env["product.product"].create({"name": "B3 conc", "type": "consu", "is_storable": True})
                env["stock.quant"]._update_available_quantity(product, wh.lot_stock_id, 5)
                so = env["sale.order"].create({"partner_id": partner.id, "warehouse_id": wh.id,
                    "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 2})]})
                so.action_confirm()
                sh = env["izone.shipment"].for_order(so)
                Shipment = env["izone.shipment"]
                handover_key = "b3-conc-handover:%s" % uuid.uuid4().hex
                ev_handover = trusted_bosta_ingest(sh, handover_key)
                sh.invalidate_recordset()
                self.assertEqual(ev_handover.state, "processed")
                self.assertEqual(sh.lifecycle_state, "handed_to_courier")
                ids = (so.id, sh.id, product.id)
            run = uuid.uuid4().hex[:8]

            def ingest(cr, key):
                key = "%s-%s" % (key, run)
                env = api.Environment(cr, SUPERUSER_ID, {})
                so_, sh_ = env["sale.order"].browse(ids[0]), env["izone.shipment"].browse(ids[1])
                ev = env["izone.shipment"].ingest_event(
                    key, "shopify", "delivered", "delivered_to_customer", order=so_, shipment=sh_)
                return ev.id, ev.state

            def race(key_a, key_b, b_waits_for_commit):
                a_processed, b_finished = threading.Event(), threading.Event()
                out, errors = {}, []

                def run_a():
                    try:
                        with registry.cursor() as cr:
                            out["A"] = ingest(cr, key_a)
                            a_processed.set()
                            # hold the shipment lock / event row until B ran or blocked
                            b_finished.wait(3 if b_waits_for_commit else 60)
                    except Exception as exc:
                        errors.append("A: %r" % exc)
                        out["A"] = (False, "A failed: %r" % exc)
                    finally:
                        a_processed.set()

                def run_b():
                    try:
                        a_processed.wait(60)
                        with registry.cursor() as cr:
                            out["B"] = ingest(cr, key_b)
                    except Exception as exc:
                        out["B"] = (False, type(exc).__name__)
                    finally:
                        b_finished.set()

                threads = [threading.Thread(target=run_a), threading.Thread(target=run_b)]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(120)
                self.assertFalse(errors, errors)
                return out

            # (a) different keys: B hits the NOWAIT shipment lock -> needs_review, no stock
            out = race("b3-conc-1", "b3-conc-2", b_waits_for_commit=False)
            self.assertEqual(out["A"][1], "processed")
            self.assertEqual(out["B"][1], "needs_review")
            # (b) same key: the unique event_key index makes B wait for A's commit, then fail;
            # the webhook retry sees the stored event and marks it duplicate.
            out2 = race("b3-conc-3", "b3-conc-3", b_waits_for_commit=True)
            self.assertEqual(out2["A"][1], "processed")
            self.assertEqual(out2["B"][1], "UniqueViolation")
            with registry.cursor() as cr:
                self.assertEqual(ingest(cr, "b3-conc-3")[1], "duplicate")
            results = {"B": out["B"]}
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                so, sh = env["sale.order"].browse(ids[0]), env["izone.shipment"].browse(ids[1])
                self.assertTrue(sh.customer_delivered)
                legs = so.picking_ids.filtered("izone_customer_leg")
                self.assertEqual(len(legs), 1)
                self.assertEqual(legs.state, "done")
                cust_moves = env["stock.move"].search([("sale_line_id", "in", so.order_line.ids), ("state", "=", "done"),
                                                       ("location_dest_id.usage", "=", "customer")])
                self.assertEqual(len(cust_moves), 1)
                self.assertEqual(so.order_line.qty_delivered, 2.0)
                # B's stored event is retried later and finds the shipment already delivered
                ev_b = env["izone.shipment.event"].browse(results["B"][0])
                sh._izone_process_event(ev_b, "delivered_to_customer")
                self.assertEqual(ev_b.state, "processed")
                self.assertEqual(len(so.picking_ids.filtered("izone_customer_leg")), 1)
                self.assertEqual(env["stock.move"].search_count([("sale_line_id", "in", so.order_line.ids),
                    ("state", "=", "done"), ("location_dest_id.usage", "=", "customer")]), 1)
