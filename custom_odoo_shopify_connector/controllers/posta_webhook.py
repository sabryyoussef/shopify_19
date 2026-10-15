# -*- coding: utf-8 -*-
import hmac
import json
import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


def posta_secret_ok(configured, provided):
    """Fail closed: True only for a configured secret equal to the header."""
    configured = (configured or "").strip()
    provided = (provided or "").strip()
    if not configured or not provided:
        return False
    return hmac.compare_digest(configured.encode("utf-8"), provided.encode("utf-8"))


class PostaCodWebhookController(http.Controller):
    """Receive Posta COD / shipment events.

    Authoritative cash collection is driven only by an explicit collection signal
    (collected / paid / settled / …), never by delivered / fulfilled alone.

    Authentication fails closed (FIX-SHIPPING-PAYMOB): the shared secret is
    read only from ``posta.webhook_secret`` and compared in constant time with
    the ``X-Posta-Secret`` header. No configured secret, a missing header or a
    wrong header returns 403 and stores nothing. A secret in the JSON body is
    ignored (same rule as the Bosta customer-return webhook).
    """

    @http.route(
        "/posta/webhook/cod",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def posta_cod_webhook(self, **kwargs):
        req = request.httprequest
        raw = req.get_data()
        try:
            payload = json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw or "{}")
        except Exception:
            return request.make_response(
                json.dumps({"ok": False, "error": "invalid_json"}),
                status=400,
                headers=[("Content-Type", "application/json")],
            )

        secret = (
            request.env["ir.config_parameter"]
            .sudo()
            .get_param("posta.webhook_secret", default="")
        )
        if not posta_secret_ok(secret, req.headers.get("X-Posta-Secret")):
            _logger.warning("Posta COD webhook rejected: unauthorized")
            return request.make_response(
                json.dumps({"ok": False, "error": "unauthorized"}),
                status=403,
                headers=[("Content-Type", "application/json")],
            )

        try:
            event = request.env["posta.cod.event"].sudo().ingest_event(payload, source="webhook")
        except Exception as exc:
            _logger.exception("Posta COD webhook failed")
            return request.make_response(
                json.dumps({"ok": False, "error": str(exc)}),
                status=400,
                headers=[("Content-Type", "application/json")],
            )

        return request.make_response(
            json.dumps(
                {
                    "ok": True,
                    "event_id": event.id,
                    "event_key": event.event_key,
                    "state": event.state,
                    "message": event.result_message,
                    "payment_id": event.payment_id.id if event.payment_id else False,
                }
            ),
            status=200,
            headers=[("Content-Type", "application/json")],
        )
