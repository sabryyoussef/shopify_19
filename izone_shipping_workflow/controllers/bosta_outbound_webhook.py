# -*- coding: utf-8 -*-
"""Plain JSON HTTP webhook for Bosta Send status (Odoo 19)."""

import json
import logging

from odoo import http
from odoo.http import request

from ..services.webhook_security import parse_company_id  # impersonation guard only

_logger = logging.getLogger(__name__)


def build_webhook_http_response(status_code, payload):
    body = json.dumps(payload)
    return request.make_response(
        body,
        headers=[("Content-Type", "application/json")],
        status=status_code,
    )


class BostaOutboundWebhookController(http.Controller):
    @http.route(
        "/izone/bosta/webhook/outbound",
        type="http",
        auth="public",
        methods=["POST"],
        csrf=False,
    )
    def bosta_outbound(self, **kwargs):
        req = request.httprequest
        header_secret = req.headers.get("X-Bosta-Secret") or ""
        claimed_company_id = parse_company_id(req.headers.get("X-Izone-Company-Id"))
        raw = req.get_data(as_text=True) or "{}"
        try:
            payload = json.loads(raw) if raw.strip() else {}
        except json.JSONDecodeError:
            return build_webhook_http_response(400, {"ok": False, "error": "invalid_json"})

        Outbound = request.env["izone.bosta.outbound.shipment"].sudo()
        error, applied, detail = Outbound.accept_bosta_outbound_webhook(
            payload, header_secret, claimed_company_id
        )
        if error == "unauthorized":
            _logger.warning("Bosta outbound webhook rejected: unauthorized")
            return build_webhook_http_response(401, {"ok": False, "error": "unauthorized"})
        if error == "company_mismatch":
            return build_webhook_http_response(403, {"ok": False, "error": "company_mismatch"})
        if error == "ambiguous_company":
            return build_webhook_http_response(409, {"ok": False, "error": "ambiguous_company"})
        if error == "unmapped":
            return build_webhook_http_response(422, {"ok": False, "error": "unmapped", "detail": detail})
        return build_webhook_http_response(200, {"ok": True, "applied": bool(applied)})
