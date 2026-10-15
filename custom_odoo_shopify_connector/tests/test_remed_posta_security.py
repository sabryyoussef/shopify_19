# -*- coding: utf-8 -*-
"""IZONE-COMPLETE-REMEDIATION: Posta webhook fail-closed auth, optional
timestamp window and replay safety (no state change on rejection/replay)."""
import json
import time

from odoo.tests import HttpCase, TransactionCase, tagged

from ..controllers import posta_webhook

URL = "/posta/webhook/cod"
SECRET_PARAM = "posta.webhook_secret"
SKEW_PARAM = "posta.webhook_max_skew_seconds"
SECRET = "remed-posta-test-secret"


@tagged("post_install", "-at_install", "remed")
class TestRemedPostaTimestamp(TransactionCase):
    def test_timestamp_window(self):
        ok = posta_webhook.posta_timestamp_ok
        now = 1_800_000_000.0
        self.assertTrue(ok(None, 0, now), "disabled by default")
        self.assertTrue(ok("garbage", "0", now))
        self.assertTrue(ok(None, "bad-int", now), "non-int config = disabled")
        self.assertFalse(ok(None, 300, now), "required when enabled")
        self.assertFalse(ok("", 300, now))
        self.assertFalse(ok("not-a-date", 300, now))
        self.assertTrue(ok(str(int(now) - 100), 300, now))
        self.assertTrue(ok(str(int(now * 1000) + 100000), 300, now), "milliseconds")
        self.assertFalse(ok(str(int(now) - 301), 300, now), "stale")
        self.assertFalse(ok(str(int(now) + 301), 300, now), "future")
        iso_now = "2027-01-15T08:00:00+00:00"
        from datetime import datetime
        epoch = datetime.fromisoformat(iso_now).timestamp()
        self.assertTrue(ok("2027-01-15T08:00:00Z", 300, epoch))
        self.assertTrue(ok("2027-01-15T08:04:00", 300, epoch), "naive ISO = UTC")
        self.assertFalse(ok("2027-01-15T09:00:00Z", 300, epoch))


@tagged("post_install", "-at_install", "remed")
class TestRemedPostaWebhookSecurity(HttpCase):
    def setUp(self):
        super().setUp()
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param(SECRET_PARAM, SECRET)
        ICP.set_param(SKEW_PARAM, "0")
        wh = self.env["stock.warehouse"].search([("company_id", "=", self.env.company.id)], limit=1)
        product = self.env["product.product"].create(
            {"name": "REMED Posta Product", "type": "consu", "is_storable": True}
        )
        self.env["stock.quant"]._update_available_quantity(product, wh.lot_stock_id, 5)
        partner = self.env["res.partner"].create({"name": "REMED Posta Customer"})
        self.order = self.env["sale.order"].create(
            {
                "partner_id": partner.id,
                "warehouse_id": wh.id,
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1})],
            }
        )
        self.order.action_confirm()
        self.shipment = False
        if "izone.shipment" in self.env:
            self.shipment = self.env["izone.shipment"].on_shopify_marked_fulfilled_ready_for_bosta(self.order)

    # helpers
    def _post(self, payload, secret=None, ts=None, raw=None):
        headers = {"Content-Type": "application/json"}
        if secret is not None:
            headers["X-Posta-Secret"] = secret
        if ts is not None:
            headers["X-Posta-Timestamp"] = ts
        data = raw if raw is not None else json.dumps(payload).encode()
        return self.url_open(URL, data=data, headers=headers)

    def _payload(self, key, status="delivered", collected=True):
        payload = {
            "event_id": key,
            "order_name": self.order.name,
            "shipment_status": status,
        }
        if collected:
            payload.update({"collection_status": "collected", "collected_amount": 100.0})
        return payload

    def _snapshot(self):
        self.env.invalidate_all()
        order = self.order
        snap = {
            "events": self.env["posta.cod.event"].sudo().search_count([]),
            "payments": self.env["account.payment"].sudo().search_count([("posta_event_key", "!=", False)]),
            "collection": order.posta_cod_collection_status,
            "last_key": order.posta_last_event_key,
            "done_moves": self.env["stock.move"].sudo().search_count(
                [("sale_line_id.order_id", "=", order.id), ("state", "=", "done")]
            ),
            "shipment_events": 0,
        }
        if self.shipment:
            snap["lifecycle"] = self.shipment.lifecycle_state
            snap["delivered"] = self.shipment.customer_delivered
            snap["shipment_events"] = self.env["izone.shipment.event"].sudo().search_count(
                [("sale_order_id", "=", order.id)]
            ) if "sale_order_id" in self.env["izone.shipment.event"]._fields else 0
        return snap

    # tests
    def test_rejections_change_nothing(self):
        before = self._snapshot()
        ICP = self.env["ir.config_parameter"].sudo()
        cases = [
            ("missing header", dict(secret=None)),
            ("wrong header", dict(secret="wrong")),
            ("empty header", dict(secret="")),
        ]
        for i, (label, kw) in enumerate(cases):
            res = self._post(self._payload("remed-rej-%s" % i), **kw)
            self.assertEqual(res.status_code, 403, label)
        body = self._payload("remed-rej-body")
        body["secret"] = SECRET
        body["webhook_secret"] = SECRET
        self.assertEqual(self._post(body).status_code, 403, "body secret ignored")
        ICP.set_param(SECRET_PARAM, "")
        self.assertEqual(self._post(self._payload("remed-rej-empty"), secret="").status_code, 403)
        self.assertEqual(self._post(self._payload("remed-rej-empty2"), secret=SECRET).status_code, 403)
        ICP.set_param(SECRET_PARAM, "   ")
        self.assertEqual(self._post(self._payload("remed-rej-ws"), secret="x").status_code, 403)
        ICP.set_param(SECRET_PARAM, SECRET)
        ICP.set_param(SKEW_PARAM, "300")
        self.assertEqual(self._post(self._payload("remed-rej-nots"), secret=SECRET).status_code, 403)
        stale = str(int(time.time()) - 3600)
        res = self._post(self._payload("remed-rej-stale"), secret=SECRET, ts=stale)
        self.assertEqual(res.status_code, 403)
        self.assertEqual(res.json().get("error"), "stale_request")
        self.assertEqual(self._snapshot(), before, "unauthorized requests must not change state")

    def test_valid_request_and_replay(self):
        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param(SKEW_PARAM, "300")
        before = self._snapshot()
        now = str(int(time.time()))
        res = self._post(self._payload("remed-ok-1", status="in_transit", collected=False), secret=SECRET, ts=now)
        self.assertEqual(res.status_code, 200, res.text)
        self.assertNotEqual(res.json()["state"], "duplicate")
        after_first = self._snapshot()
        self.assertEqual(after_first["events"], before["events"] + 1)
        # replay: same id, even with escalated content → duplicate, nothing re-processed
        res2 = self._post(self._payload("remed-ok-1", status="delivered", collected=True), secret=SECRET, ts=now)
        self.assertEqual(res2.status_code, 200)
        self.assertEqual(res2.json()["state"], "duplicate")
        self.assertEqual(res2.json()["event_id"], res.json()["event_id"])
        after_replay = self._snapshot()
        self.assertEqual(after_replay["events"], after_first["events"])
        self.assertEqual(after_replay["payments"], after_first["payments"])
        self.assertEqual(after_replay["collection"], after_first["collection"])
        self.assertEqual(after_replay["done_moves"], after_first["done_moves"])
        if self.shipment:
            self.assertEqual(after_replay["lifecycle"], after_first["lifecycle"])
            self.assertEqual(after_replay["delivered"], after_first["delivered"])
        # ISO timestamp accepted; missing event id → 400, nothing stored
        iso = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        res3 = self._post({"order_name": self.order.name, "shipment_status": "in_transit"}, secret=SECRET, ts=iso)
        self.assertEqual(res3.status_code, 400)
        self.assertEqual(self._snapshot()["events"], after_first["events"])
        # invalid JSON never authenticates anything
        self.assertEqual(self._post(None, secret=SECRET, ts=now, raw=b"{not json").status_code, 400)
