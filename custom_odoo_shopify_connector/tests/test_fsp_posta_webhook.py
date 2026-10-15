# -*- coding: utf-8 -*-
"""FIX-SHIPPING-PAYMOB: /posta/webhook/cod authentication fails closed."""
import json

from odoo.tests import HttpCase, TransactionCase, tagged

from ..controllers import posta_webhook

URL = "/posta/webhook/cod"
PARAM = "posta.webhook_secret"


@tagged("post_install", "-at_install", "fsp_shipping")
class TestFspPostaSecret(TransactionCase):
    def test_secret_compare_fails_closed(self):
        posta_secret_ok = getattr(posta_webhook, "posta_secret_ok", None)
        self.assertTrue(posta_secret_ok, "fail-closed secret helper missing")
        self.assertFalse(posta_secret_ok("", ""))
        self.assertFalse(posta_secret_ok("", "anything"))
        self.assertFalse(posta_secret_ok(False, None))
        self.assertFalse(posta_secret_ok("s3cret", ""))
        self.assertFalse(posta_secret_ok("s3cret", "wrong"))
        self.assertTrue(posta_secret_ok("s3cret", "s3cret"))


@tagged("post_install", "-at_install", "fsp_shipping")
class TestFspPostaWebhookHttp(HttpCase):
    def _post(self, payload, header=None):
        headers = {"Content-Type": "application/json"}
        if header is not None:
            headers["X-Posta-Secret"] = header
        return self.url_open(URL, data=json.dumps(payload).encode(), headers=headers)

    def _count(self, key):
        return self.env["posta.cod.event"].sudo().search_count([("event_key", "=", key)])

    def test_unconfigured_secret_rejects(self):
        self.env["ir.config_parameter"].sudo().set_param(PARAM, "")
        res = self._post({"event_id": "fsp-posta-1", "shipment_status": "delivered"})
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self._count("fsp-posta-1"), 0)
        res = self._post({"event_id": "fsp-posta-2", "shipment_status": "delivered"}, header="x")
        self.assertEqual(res.status_code, 403)
        self.assertEqual(self._count("fsp-posta-2"), 0)

    def test_wrong_or_body_secret_rejects_and_header_accepts(self):
        self.env["ir.config_parameter"].sudo().set_param(PARAM, "fsp-test-secret")
        res = self._post({"event_id": "fsp-posta-3", "shipment_status": "delivered"}, header="nope")
        self.assertEqual(res.status_code, 403)
        res = self._post({"event_id": "fsp-posta-4", "shipment_status": "delivered", "secret": "fsp-test-secret"})
        self.assertEqual(res.status_code, 403, "body secret is ignored")
        self.assertEqual(self._count("fsp-posta-3") + self._count("fsp-posta-4"), 0)
        res = self._post({"event_id": "fsp-posta-5", "shipment_status": "in_transit"}, header="fsp-test-secret")
        self.assertEqual(res.status_code, 200)
        self.assertEqual(self._count("fsp-posta-5"), 1)
