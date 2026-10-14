# -*- coding: utf-8 -*-
"""Dedicated Bosta Customer Return Pickup webhook.

This route does not collect COD and does not update the outbound shipment.
Outbound Send events are rejected here so they stay on /posta/webhook/cod.

Authentication fails closed. The shared secret is read only from the
X-Bosta-Secret header. A missing configuration, a missing header, or a wrong
header returns 403 and stores nothing. A secret in the JSON body is ignored.
"""
import json
import logging

from odoo import http
from odoo.http import request

_logger = logging.getLogger(__name__)


class BostaReturnWebhookController(http.Controller):
    @http.route(
        "/bosta/webhook/customer_return",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def bosta_customer_return(self, **kwargs):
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
        if not isinstance(payload, dict):
            return request.make_response(
                json.dumps({"ok": False, "error": "invalid_json"}),
                status=400,
                headers=[("Content-Type", "application/json")],
            )

        if "izone.return.order" not in request.env:
            return request.make_response(
                json.dumps({"ok": False, "error": "return_workflow_not_installed"}),
                status=404,
                headers=[("Content-Type", "application/json")],
            )
        ReturnOrder = request.env["izone.return.order"].sudo()
        header_secret = req.headers.get("X-Bosta-Secret") or ""
        accepted, event, error = ReturnOrder.accept_bosta_return_webhook(payload, header_secret)
        if error == "unauthorized":
            _logger.warning("Bosta customer return webhook rejected: unauthorized")
            return request.make_response(
                json.dumps({"ok": False, "error": "unauthorized"}),
                status=403,
                headers=[("Content-Type", "application/json")],
            )
        if error == "not_customer_return_pickup" or not accepted:
            return request.make_response(
                json.dumps(
                    {
                        "ok": False,
                        "error": error or "not_customer_return_pickup",
                        "routed": "ignored",
                    }
                ),
                status=422,
                headers=[("Content-Type", "application/json")],
            )
        return request.make_response(
            json.dumps(
                {
                    "ok": True,
                    "event_id": event.id if event else False,
                    "event_key": event.event_key if event else False,
                    "event_type": event.event_type if event else False,
                    "state": event.state if event else False,
                    "return_order_id": event.return_order_id.id if event and event.return_order_id else False,
                    "message": event.result_message if event else False,
                }
            ),
            status=200,
            headers=[("Content-Type", "application/json")],
        )
