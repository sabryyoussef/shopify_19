# -*- coding: utf-8 -*-
import hmac
import json
import logging
import time
from datetime import datetime, timezone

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


MAX_SKEW_PARAM = "posta.webhook_max_skew_seconds"


def _parse_posta_timestamp(value):
    """Epoch seconds / milliseconds or ISO-8601 → epoch seconds (float) or None."""
    text = (value or "").strip()
    if not text:
        return None
    try:
        number = float(text)
        return number / 1000.0 if number > 1e12 else number
    except ValueError:
        pass
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def posta_timestamp_ok(header_value, max_skew_seconds, now=None):
    """Optional replay window. Disabled (True) when max skew <= 0.

    When enabled, ``X-Posta-Timestamp`` is required and must be within
    ``max_skew_seconds`` of server time (either direction).
    """
    try:
        max_skew = int(max_skew_seconds or 0)
    except (TypeError, ValueError):
        max_skew = 0
    if max_skew <= 0:
        return True
    ts = _parse_posta_timestamp(header_value)
    if ts is None:
        return False
    now = time.time() if now is None else now
    return abs(now - ts) <= max_skew


class PostaCodWebhookController(http.Controller):
    """Receive Posta COD / shipment events.

    Authoritative cash collection is driven only by an explicit collection signal
    (collected / paid / settled / …), never by delivered / fulfilled alone.

    Authentication fails closed (FIX-SHIPPING-PAYMOB): the shared secret is
    read only from ``posta.webhook_secret`` and compared in constant time with
    the ``X-Posta-Secret`` header. No configured secret, a missing header or a
    wrong header returns 403 and stores nothing. A secret in the JSON body is
    ignored (same rule as the Bosta customer-return webhook).

    Replay protection (IZONE-COMPLETE-REMEDIATION): every accepted event is
    idempotent on its event id (``event_id``/``event_key``/``id``/
    ``transaction_id``; a replay is stored as ``duplicate`` and never
    re-processed). Optionally, when ``posta.webhook_max_skew_seconds`` > 0,
    the ``X-Posta-Timestamp`` header (epoch s/ms or ISO-8601) is required and
    must be within that window, otherwise 403 with no state change.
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

        max_skew = (
            request.env["ir.config_parameter"]
            .sudo()
            .get_param(MAX_SKEW_PARAM, default="0")
        )
        if not posta_timestamp_ok(req.headers.get("X-Posta-Timestamp"), max_skew):
            _logger.warning("Posta COD webhook rejected: stale or missing timestamp")
            return request.make_response(
                json.dumps({"ok": False, "error": "stale_request"}),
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
