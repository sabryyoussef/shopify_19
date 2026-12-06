# -*- coding: utf-8 -*-
"""Bosta Customer Return Pickup (CRP) on the post-delivery return workflow.

Direction is never inferred from a status word, a timeline word, or maskedState.
A payload may update izone.return.order only when it is explicitly CRP:

- API ``type.code == 25``, or
- webhook ``type == "CUSTOMER_RETURN_PICKUP"`` (the display value
  "Customer Return Pickup" is the same type, not a status).

Outbound Send (type code 10) stays on the existing shipment flow even when the
numeric state is 23 or 41. Those codes exist in both directions.

If a CRP event arrives before a Shopify return request, it is stored as an
unmatched carrier event. That record does not create a return, a stock move,
or a credit note. Automatic binding requires one sale order, exactly one
return ever for that order, and a tracking number that is not already bound.
A later event whose business reference points at a different order is stored
as a conflict and does not update the tracking-bound return. The normalized
reference is not treated as a foreign key.

State 46 marks the carrier leg arrived at the business. It does not set
received quantities. Warehouse confirmation remains the only receipt.
"""
import hashlib
import json
import logging
import re

from psycopg2 import IntegrityError

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

_logger = logging.getLogger(__name__)

_CANONICAL_REFERENCE = re.compile(r"#[^#\s]+#")
_SECRET_KEYS = ("secret", "token", "password", "authorization", "api_key", "access_token")
_CARRIER_RANK = {
    "pending": 1,
    "picked_up": 2,
    "in_transit": 3,
    "out_for_return": 4,
    "arrived_business": 5,
}
_PICKUP_PENDING_CODES = (10, 20, 22)
_TRANSIT_CODES = (24, 30)
_TERMINAL_RETURN_STATES = ("cancelled", "completed")


class IzoneReturnOrder(models.Model):
    _inherit = "izone.return.order"

    bosta_return_tracking_number = fields.Char(
        string="Bosta return tracking number",
        index=True,
        copy=False,
    )
    business_reference = fields.Char(
        string="Business reference",
        index=True,
        copy=False,
        help="Normalized #order# reference used to link a Bosta CRP. Not a foreign key.",
    )
    carrier_return_state = fields.Selection(
        [
            ("pending", "Pending"),
            ("picked_up", "Picked up"),
            ("in_transit", "In transit"),
            ("out_for_return", "Out for return"),
            ("arrived_business", "Arrived at business"),
            ("exception", "Exception"),
            ("cancelled", "Cancelled"),
        ],
        string="Carrier return state",
        copy=False,
        index=True,
    )
    warehouse_receipt_pending = fields.Boolean(
        string="Warehouse receipt pending",
        copy=False,
        help="The carrier delivered the parcel to the business. Line quantities still need warehouse confirmation.",
    )
    bosta_type_code = fields.Integer(string="Bosta type code", copy=False)
    bosta_type = fields.Char(string="Bosta type", copy=False)
    bosta_state_code = fields.Integer(string="Bosta state code", copy=False)
    bosta_state_value = fields.Char(string="Bosta state", copy=False)
    bosta_timeline_value = fields.Char(string="Bosta timeline", copy=False)

    _bosta_tracking_company_uniq = models.Constraint(
        "unique(company_id, bosta_return_tracking_number)",
        "This Bosta return tracking number is already linked to a return in this company.",
    )

    def write(self, vals):
        tracking = vals.get("bosta_return_tracking_number")
        if tracking:
            tracking = str(tracking).strip()
            for order in self:
                conflict = self.search(
                    [
                        ("id", "!=", order.id),
                        ("company_id", "=", order.company_id.id),
                        ("bosta_return_tracking_number", "=", tracking),
                    ],
                    limit=1,
                )
                if conflict:
                    raise ValidationError(
                        _(
                            "Bosta tracking %(tracking)s is already linked to %(return_name)s."
                        )
                        % {"tracking": tracking, "return_name": conflict.name}
                    )
        return super().write(vals)

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        for record in records:
            if record.state not in ("cancelled", "completed", "exception"):
                record._reconcile_unmatched_bosta_events()
        return records

    def action_confirm_receipt(self, quantities=None, damaged_quantities=None):
        res = super().action_confirm_receipt(quantities, damaged_quantities=damaged_quantities)
        for order in self:
            if order.state in ("warehouse_received", "completed", "cancelled"):
                order.warehouse_receipt_pending = False
            elif order.carrier_return_state == "arrived_business" and order.state == "partially_received":
                order.warehouse_receipt_pending = True
        return res

    def action_reconcile_bosta_events(self):
        """Link stored unmatched CRP events when this return is unambiguous."""
        self.ensure_one()
        before = set(self.event_ids.ids)
        self._reconcile_unmatched_bosta_events()
        if set(self.event_ids.ids) == before:
            raise UserError(_("No unmatched Bosta customer-return event could be linked."))
        return True

    @api.model
    def normalize_business_reference(self, value):
        """Extract the single ``#order#`` token from a Bosta business reference.

        ``#23220#`` and ``izone-eg:#23220#`` both become ``#23220#``.
        More than one token, or no token, fails closed and returns False.
        The store prefix is not hardcoded.
        """
        if value in (None, False):
            return False
        text = str(value).strip()
        if not text:
            return False
        matches = _CANONICAL_REFERENCE.findall(text)
        if len(matches) != 1:
            return False
        return matches[0]

    @api.model
    def _canonical_reference_core(self, canonical):
        """Inner token without wrapping hashes (e.g. ``#25975#`` -> ``25975``)."""
        if not canonical:
            return False
        core = str(canonical).strip().strip("#").strip()
        return core or False

    @api.model
    def _value_matches_canonical_reference(self, value, canonical):
        """Match Bosta ``#order#`` tokens to Shopify-origin strings like ``#PH2-123``."""
        if not value or not canonical:
            return False
        if value == canonical:
            return True
        if self.normalize_business_reference(value) == canonical:
            return True
        core = self._canonical_reference_core(canonical)
        stripped = str(value).strip().strip("#").strip()
        return bool(core and stripped and stripped == core)

    @api.model
    def _payload_is_customer_return_pickup(self, payload):
        """True only for an explicit CRP type. Status text is not consulted."""
        code, label = self._bosta_type_parts(payload or {})
        if code == 25:
            return True
        normalized = (label or "").strip().upper().replace(" ", "_").replace("-", "_")
        return normalized == "CUSTOMER_RETURN_PICKUP"

    @api.model
    def _bosta_type_parts(self, payload):
        raw = payload.get("type")
        code = payload.get("type_code", payload.get("bosta_type_code"))
        label = ""
        if isinstance(raw, dict):
            if raw.get("code") not in (None, "", False):
                code = raw.get("code")
            label = raw.get("value") or raw.get("name") or raw.get("type") or ""
        elif isinstance(raw, str):
            label = raw
        elif isinstance(raw, int) and code in (None, "", False):
            code = raw
        return self._as_int(code), str(label or "")

    @api.model
    def _bosta_state_parts(self, payload):
        """Numeric state only. maskedState is intentionally unread."""
        raw = payload.get("state")
        code = payload.get("state_code", payload.get("bosta_state_code"))
        value = payload.get("state_value") or payload.get("bosta_state_value") or ""
        if isinstance(raw, dict):
            if raw.get("code") not in (None, "", False):
                code = raw.get("code")
            value = raw.get("value") or raw.get("name") or value or ""
        elif isinstance(raw, int) and code in (None, "", False):
            code = raw
        elif isinstance(raw, str) and str(raw).strip().isdigit() and code in (None, "", False):
            code = raw
        timeline = payload.get("timeline", payload.get("bosta_timeline_value"))
        if isinstance(timeline, dict):
            timeline = timeline.get("value") or timeline.get("name") or ""
        elif isinstance(timeline, list) and timeline:
            last = timeline[-1]
            if isinstance(last, dict):
                timeline = last.get("value") or last.get("name") or ""
            else:
                timeline = str(last)
        elif timeline in (None, False):
            timeline = ""
        return self._as_int(code), str(value or ""), str(timeline or "")

    @api.model
    def _as_int(self, value):
        if value in (None, "", False):
            return False
        try:
            return int(value)
        except (TypeError, ValueError):
            return False

    @api.model
    def _bosta_tracking_number(self, payload):
        raw = (
            payload.get("trackingNumber")
            or payload.get("tracking_number")
            or payload.get("trackingNo")
            or ""
        )
        text = str(raw).strip()
        return text or False

    @api.model
    def _bosta_business_reference_raw(self, payload):
        raw = (
            payload.get("businessReference")
            or payload.get("business_reference")
            or payload.get("order_reference")
            or ""
        )
        text = str(raw).strip()
        return text or False

    @api.model
    def _parse_event_timestamp(self, payload):
        raw = (
            payload.get("event_timestamp")
            or payload.get("time")
            or payload.get("timestamp")
            or payload.get("updatedAt")
            or payload.get("date")
        )
        if not raw or isinstance(raw, (dict, list)):
            return False
        text = str(raw).strip().replace("Z", "").replace("T", " ")
        if "+" in text:
            text = text.split("+", 1)[0]
        text = text.split(".", 1)[0].strip()
        try:
            return fields.Datetime.to_datetime(text)
        except (TypeError, ValueError):
            return False

    @api.model
    def _redact_payload(self, value):
        if isinstance(value, dict):
            redacted = {}
            for key, item in value.items():
                if any(secret in str(key).lower() for secret in _SECRET_KEYS):
                    redacted[key] = "***"
                else:
                    redacted[key] = self._redact_payload(item)
            return redacted
        if isinstance(value, list):
            return [self._redact_payload(item) for item in value]
        return value

    @api.model
    def _payload_text_and_hash(self, payload):
        redacted = self._redact_payload(payload or {})
        text = json.dumps(redacted, sort_keys=True, default=str, ensure_ascii=False)
        digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
        if len(text) > 20000:
            text = text[:20000]
        return text, digest

    @api.model
    def _crp_event_key(self, tracking, state_code, payload_hash):
        if tracking and state_code is not False:
            return "bosta:crp:%s:%s" % (tracking, int(state_code))
        if tracking:
            return "bosta:crp:%s:nostate:%s" % (tracking, (payload_hash or "")[:16])
        if state_code is not False:
            return "bosta:crp:nostate:%s:%s" % (int(state_code), (payload_hash or "")[:16])
        return "bosta:crp:payload:%s" % (payload_hash or "empty")

    @api.model
    def ingest_bosta_crp(self, payload):
        """Persist a CRP event and apply it only when the type discriminator matches.

        Returns an empty recordset when the payload is not CRP. Callers must
        leave that payload on the outbound flow.
        """
        payload = payload or {}
        if not self._payload_is_customer_return_pickup(payload):
            _logger.info("Bosta payload is not Customer Return Pickup; return flow ignored.")
            return self.env["izone.return.event"]

        type_code, type_label = self._bosta_type_parts(payload)
        state_code, state_value, timeline = self._bosta_state_parts(payload)
        tracking = self._bosta_tracking_number(payload)
        raw_reference = self._bosta_business_reference_raw(payload)
        canonical = self.normalize_business_reference(raw_reference)
        event_timestamp = self._parse_event_timestamp(payload)
        payload_text, payload_hash = self._payload_text_and_hash(payload)
        event_key = self._crp_event_key(tracking, state_code, payload_hash)

        Event = self.env["izone.return.event"]
        existing = Event.search([("event_key", "=", event_key)], limit=1)
        if existing:
            if existing.event_type == "crp_unmatched" and not existing.return_order_id:
                resolved, reason = self._resolve_crp_return(tracking, canonical)
                if resolved and not reason:
                    self._attach_and_apply_events(existing, resolved)
                    existing.write(
                        {
                            "state": "processed",
                            "result_message": "Reconciled to %s on replay." % resolved.name,
                            "processed_at": fields.Datetime.now(),
                        }
                    )
                    return existing
            if existing.state != "duplicate":
                existing.write(
                    {
                        "state": "duplicate",
                        "result_message": existing.result_message or "Duplicate Bosta CRP event ignored.",
                    }
                )
            return existing

        resolved, reason = self._resolve_crp_return(tracking, canonical)
        base_vals = {
            "name": "Bosta CRP %s state %s" % (tracking or canonical or "unmatched", state_code if state_code is not False else "-"),
            "event_key": event_key,
            "bosta_type_code": type_code or 0,
            "bosta_type": type_label or False,
            "bosta_state_code": state_code or 0,
            "bosta_state_value": state_value or False,
            "bosta_timeline_value": timeline or False,
            "tracking_number": tracking or False,
            "raw_business_reference": raw_reference or False,
            "business_reference": canonical or False,
            "event_timestamp": event_timestamp,
            "payload": payload_text,
            "payload_hash": payload_hash,
        }
        if not resolved or reason:
            return self._create_unmatched_crp_event(base_vals, reason, raw_reference, canonical, tracking)

        if tracking and resolved.bosta_return_tracking_number and resolved.bosta_return_tracking_number != tracking:
            return self._create_unmatched_crp_event(
                base_vals,
                "return_tracking_conflict",
                raw_reference,
                canonical,
                tracking,
            )

        resolved._bind_crp_identity(tracking, canonical, type_code, type_label)
        event = self._create_crp_event(base_vals, resolved, "crp")
        message = self._apply_resolved_crp(resolved, state_code, state_value, timeline)
        event.write(
            {
                "state": "processed",
                "result_message": message,
                "processed_at": fields.Datetime.now(),
            }
        )
        return event

    @api.model
    def _create_crp_event(self, base_vals, return_order, event_type):
        vals = dict(base_vals)
        vals.update(
            {
                "event_type": event_type,
                "return_order_id": return_order.id if return_order else False,
                "sale_order_id": return_order.sale_order_id.id if return_order else False,
                "state": "received",
            }
        )
        try:
            with self.env.cr.savepoint():
                return self.env["izone.return.event"].create(vals)
        except IntegrityError:
            return self.env["izone.return.event"].search(
                [("event_key", "=", vals["event_key"])], limit=1
            )

    @api.model
    def _create_unmatched_crp_event(self, base_vals, reason, raw_reference, canonical, tracking):
        messages = {
            "tracking_ambiguous": "More than one return already uses this tracking number. No order was selected.",
            "ambiguous_sale_order": "Business reference matches more than one sale order. No order was selected.",
            "ambiguous_return": "More than one active return exists for this order. Tracking did not identify one.",
            "sale_order_not_found": "No sale order matches this business reference. Stored unmatched. No stock and no credit note.",
            "return_not_requested": "CRP arrived before a return request. Stored unmatched. No stock and no credit note.",
            "missing_reference": "CRP has no tracking match and no canonical business reference. Stored unmatched.",
            "return_tracking_conflict": "The matching return is already bound to a different tracking number.",
            "ambiguous_reference_token": "Business reference contains more than one order token.",
            "unrecognized_reference": "Business reference did not contain one #order# token. Stored unmatched.",
            "reference_conflict": "Tracking number is bound to a different sale order than this business reference. Manual reconciliation is required. No stock move.",
            "ambiguous_history": "More than one return has existed for this order. The CRP was not guessed. Manual reconciliation is required.",
            "tracking_conflict": "This tracking number is already bound to another return.",
        }
        if raw_reference and not canonical:
            reason = (
                "ambiguous_reference_token"
                if len(_CANONICAL_REFERENCE.findall(str(raw_reference))) > 1
                else "unrecognized_reference"
            )
        event = self._create_crp_event(base_vals, self.browse(), "crp_unmatched")
        if not event:
            return event
        event.write(
            {
                "state": "processed",
                "match_reason": reason or "unmatched",
                "result_message": messages.get(reason, "Stored unmatched. No stock and no credit note."),
                "processed_at": fields.Datetime.now(),
            }
        )
        _logger.info(
            "Unmatched Bosta CRP tracking=%s reference=%s reason=%s",
            tracking,
            canonical or raw_reference,
            reason,
        )
        return event

    def _bind_crp_identity(self, tracking, canonical, type_code, type_label):
        self.ensure_one()
        vals = {}
        if tracking and not self.bosta_return_tracking_number:
            vals["bosta_return_tracking_number"] = tracking
        if canonical and not self.business_reference:
            vals["business_reference"] = canonical
        if type_code and not self.bosta_type_code:
            vals["bosta_type_code"] = type_code
        if type_label and not self.bosta_type:
            vals["bosta_type"] = type_label
        if tracking and not self.carrier_reference:
            vals["carrier_reference"] = tracking
        if vals:
            self.write(vals)

    @api.model
    def _sale_orders_for_business_reference(self, canonical):
        if not canonical:
            return self.env["sale.order"]
        Sale = self.env["sale.order"]
        core = self._canonical_reference_core(canonical)
        found = Sale.search(
            [
                "|",
                "|",
                ("origin", "=", canonical),
                ("name", "=", canonical),
                ("client_order_ref", "=", canonical),
            ]
        )
        found |= Sale.search([("origin", "ilike", canonical)])
        found |= Sale.search([("name", "ilike", canonical)])
        found |= Sale.search([("client_order_ref", "ilike", canonical)])
        if core:
            found |= Sale.search(
                [
                    "|",
                    "|",
                    ("origin", "ilike", core),
                    ("name", "ilike", core),
                    ("client_order_ref", "ilike", core),
                ]
            )
        return found.filtered(
            lambda order: self._value_matches_canonical_reference(order.origin, canonical)
            or self._value_matches_canonical_reference(order.name, canonical)
            or self._value_matches_canonical_reference(order.client_order_ref, canonical)
        )

    def _return_matches_reference(self, canonical):
        """True when the normalized reference is this return's sale order."""
        self.ensure_one()
        if not canonical or not self.sale_order_id:
            return False
        order = self.sale_order_id
        for value in (self.business_reference, order.origin, order.name, order.client_order_ref):
            if self._value_matches_canonical_reference(value, canonical):
                return True
        return False

    @api.model
    def _bosta_return_webhook_authorized(self, header_secret):
        """Fail closed. The secret is accepted only from the X-Bosta-Secret header."""
        configured = (
            self.env["ir.config_parameter"].sudo().get_param("bosta.return_webhook_secret") or ""
        ).strip()
        provided = (header_secret or "").strip()
        if not configured or not provided or provided != configured:
            return False
        return True

    @api.model
    def accept_bosta_return_webhook(self, payload, header_secret):
        """Authenticate, then ingest. Authentication failure stores nothing."""
        if not self._bosta_return_webhook_authorized(header_secret):
            return False, self.env["izone.return.event"], "unauthorized"
        payload = payload or {}
        if not self._payload_is_customer_return_pickup(payload):
            return False, self.env["izone.return.event"], "not_customer_return_pickup"
        event = self.ingest_bosta_crp(payload)
        return True, event, False

    @api.model
    def _resolve_crp_return(self, tracking, canonical, shopify_refund_id=None):
        """Return ``(return, reason)``. ``reason`` is False only for a strong match.

        A tracking number that is already bound still has to agree with a supplied
        business reference. Multiple historical returns per sale order are allowed;
        only multiple *active* returns remain ambiguous.
        """
        refund_id = str(shopify_refund_id or "").strip() or False
        if refund_id:
            by_refund = self.search([("shopify_refund_id", "=", refund_id)], limit=2)
            if len(by_refund) > 1:
                return self.browse(), "ambiguous_return"
            if by_refund and by_refund.state not in _TERMINAL_RETURN_STATES:
                if tracking and by_refund.bosta_return_tracking_number and by_refund.bosta_return_tracking_number != tracking:
                    return self.browse(), "return_tracking_conflict"
                if canonical and not by_refund._return_matches_reference(canonical):
                    return self.browse(), "reference_conflict"
                return by_refund, False
        if tracking:
            bound = self.search([("bosta_return_tracking_number", "=", tracking)])
            if len(bound) > 1:
                return self.browse(), "tracking_ambiguous"
            if len(bound) == 1:
                if canonical and not bound._return_matches_reference(canonical):
                    return self.browse(), "reference_conflict"
                return bound, False
        if not canonical:
            return self.browse(), "missing_reference"
        orders = self._sale_orders_for_business_reference(canonical)
        if len(orders) > 1:
            return self.browse(), "ambiguous_sale_order"
        if not orders:
            return self.browse(), "sale_order_not_found"
        history = self.search([("sale_order_id", "in", orders.ids)])
        active = history.filtered(lambda ret: ret.state not in _TERMINAL_RETURN_STATES)
        if len(active) > 1:
            return self.browse(), "ambiguous_return"
        if tracking:
            owner = self.search(
                [
                    ("bosta_return_tracking_number", "=", tracking),
                    ("id", "not in", history.ids),
                ]
            )
            if owner:
                return self.browse(), "tracking_conflict"
        if not active:
            return self.browse(), "return_not_requested"
        if tracking and active.bosta_return_tracking_number and active.bosta_return_tracking_number != tracking:
            return self.browse(), "return_tracking_conflict"
        return active, False

    def _reconcile_unmatched_bosta_events(self):
        """Attach waiting CRP rows only when this return is the unique history match."""
        self.ensure_one()
        if self.state in ("cancelled", "completed", "exception"):
            return False
        canonical = (
            self.business_reference
            or self.normalize_business_reference(self.sale_order_id.origin)
            or self.normalize_business_reference(self.sale_order_id.name)
        )
        if not canonical:
            return False
        resolved, reason = self._resolve_crp_return(False, canonical)
        if reason or resolved != self:
            return False
        events = self.env["izone.return.event"].search(
            [
                ("event_type", "=", "crp_unmatched"),
                ("return_order_id", "=", False),
                ("business_reference", "=", canonical),
            ]
        )
        safe = self.env["izone.return.event"]
        for event in events:
            if event.business_reference and event.business_reference != canonical:
                continue
            if event.match_reason in ("reference_conflict", "tracking_conflict", "tracking_ambiguous"):
                continue
            if event.tracking_number:
                owner = self.search(
                    [
                        ("bosta_return_tracking_number", "=", event.tracking_number),
                        ("id", "!=", self.id),
                    ]
                )
                if owner:
                    continue
                if self.bosta_return_tracking_number and self.bosta_return_tracking_number != event.tracking_number:
                    continue
            safe |= event
        if not safe:
            return False
        trackings = {event.tracking_number for event in safe if event.tracking_number}
        if len(trackings) > 1:
            return False
        self._attach_and_apply_events(safe, self)
        return True

    def _attach_and_apply_events(self, events, return_order):
        ordered = events.sorted(key=lambda event: (int(event.bosta_state_code or 0), event.id))
        tracking = next((event.tracking_number for event in ordered if event.tracking_number), False)
        canonical = next((event.business_reference for event in ordered if event.business_reference), False)
        type_code = next((event.bosta_type_code for event in ordered if event.bosta_type_code), False)
        type_label = next((event.bosta_type for event in ordered if event.bosta_type), False)
        if tracking and return_order.bosta_return_tracking_number and return_order.bosta_return_tracking_number != tracking:
            return False
        return_order._bind_crp_identity(tracking, canonical, type_code, type_label)
        for event in ordered:
            event.write(
                {
                    "return_order_id": return_order.id,
                    "sale_order_id": return_order.sale_order_id.id,
                    "event_type": "crp",
                    "result_message": "Reconciled to %s." % return_order.name,
                }
            )
            message = self._apply_resolved_crp(
                return_order,
                event.bosta_state_code or False,
                event.bosta_state_value,
                event.bosta_timeline_value,
            )
            event.write(
                {
                    "state": "processed",
                    "result_message": message,
                    "processed_at": fields.Datetime.now(),
                }
            )
        return True

    @api.model
    def _apply_resolved_crp(self, return_order, state_code, state_value, timeline):
        try:
            return return_order._apply_bosta_crp_state(state_code, state_value, timeline)
        except UserError as exc:
            return_order._mark_crp_exception(str(exc))
            return str(exc)

    def _apply_bosta_crp_state(self, state_code, state_value, timeline):
        self.ensure_one()
        code = self._as_int(state_code)
        self.write(
            {
                "bosta_state_code": code or 0,
                "bosta_state_value": state_value or False,
                "bosta_timeline_value": timeline or False,
            }
        )
        if code is False:
            return "CRP type confirmed but the numeric state code is missing. No stock move."
        if self.state in _TERMINAL_RETURN_STATES and code not in (47, 48, 49):
            return "Ignored. Return %s is already %s." % (self.name, self.state)
        if code in _PICKUP_PENDING_CODES:
            self._set_carrier_return_state("pending")
            if self.state == "requested":
                self.state = "pickup_pending"
            return "pickup_pending"
        if code == 23:
            return self._apply_crp_pickup()
        if code in _TRANSIT_CODES:
            return self._apply_crp_transit("in_transit")
        if code == 41:
            return self._apply_crp_transit("out_for_return")
        if code == 46:
            return self._apply_crp_arrived()
        if code == 47:
            return self._mark_crp_exception("Bosta CRP state 47 exception.")
        if code == 48:
            return self._mark_crp_exception(
                "Bosta CRP state 48 terminated. Stock was not cancelled automatically."
            )
        if code == 49:
            self.action_cancel()
            self._set_carrier_return_state("cancelled" if self.state == "cancelled" else "exception")
            if self.state == "cancelled":
                return "cancelled"
            return "exception_after_pickup"
        return self._mark_crp_exception("Unsupported Bosta CRP state %s. No stock move." % code)

    def _apply_crp_pickup(self):
        self.ensure_one()
        if self.state not in ("requested", "pickup_pending"):
            self._set_carrier_return_state("picked_up")
            return "already_picked"
        if not self.sale_order_id:
            return self._mark_crp_exception("CRP pickup is not bound to a sale order. No stock move.")
        if not self._crp_pickup_quantities_ready():
            return self._mark_crp_exception(
                "CRP pickup quantities are not explicit on the return request. No stock move."
            )
        self.action_confirm_pickup()
        self._set_carrier_return_state("picked_up")
        return "picked_up"

    def _crp_pickup_quantities_ready(self):
        self.ensure_one()
        if not self.line_ids or not self.sale_order_id:
            return False
        if self.state in ("cancelled", "completed", "exception"):
            return False
        Line = self.env["izone.return.line"]
        for line in self.line_ids:
            if not line.sale_order_line_id or not line.qty_requested or line.qty_requested <= 0:
                return False
            if line.sale_order_line_id.order_id != self.sale_order_id:
                return False
            siblings = Line.search(
                [
                    ("sale_order_line_id", "=", line.sale_order_line_id.id),
                    ("return_order_id.state", "!=", "cancelled"),
                ]
            )
            requested = sum(siblings.mapped("qty_requested"))
            original = (line.sale_order_line_id.qty_delivered or 0.0) + sum(siblings.mapped("qty_received"))
            rounding = line.product_id.uom_id.rounding or 0.01
            if requested - original > rounding:
                return False
        return True

    def _apply_crp_transit(self, carrier_state):
        self.ensure_one()
        if self.state not in (
            "picked_up",
            "return_in_transit",
            "partially_received",
            "warehouse_received",
            "completed",
        ):
            return self._mark_crp_exception(
                "CRP transit state %s arrived before pickup. No stock move." % (self.bosta_state_code or "")
            )
        self._set_carrier_return_state(carrier_state)
        if self.state == "picked_up":
            self.state = "return_in_transit"
        return carrier_state

    def _apply_crp_arrived(self):
        """Carrier proof only. Received quantities stay at the warehouse-confirmed value."""
        self.ensure_one()
        if self.state not in (
            "picked_up",
            "return_in_transit",
            "partially_received",
            "warehouse_received",
            "completed",
        ):
            return self._mark_crp_exception(
                "CRP arrived before pickup. Received quantities were not invented."
            )
        self._set_carrier_return_state("arrived_business")
        if self.state == "picked_up":
            self.state = "return_in_transit"
        if self.state in ("picked_up", "return_in_transit", "partially_received"):
            self.warehouse_receipt_pending = True
        return "arrived_business"

    def _mark_crp_exception(self, reason):
        self.ensure_one()
        if self.state == "completed":
            return "ignored_completed"
        self.with_context(izone_return_manual_exception=True).write(
            {
                "state": "exception",
                "exception_reason": reason,
                "carrier_return_state": "exception",
            }
        )
        return "exception"

    def _set_carrier_return_state(self, new_state):
        self.ensure_one()
        if new_state in ("exception", "cancelled"):
            self.carrier_return_state = new_state
            return
        current = self.carrier_return_state
        if current in ("exception", "cancelled"):
            return
        if not current or _CARRIER_RANK.get(new_state, 0) >= _CARRIER_RANK.get(current, 0):
            self.carrier_return_state = new_state


class IzoneReturnEvent(models.Model):
    _inherit = "izone.return.event"

    return_order_id = fields.Many2one(required=False)
    event_type = fields.Selection(
        selection_add=[
            ("crp", "Bosta CRP"),
            ("crp_unmatched", "Unmatched Bosta CRP"),
        ],
        ondelete={"crp": "cascade", "crp_unmatched": "cascade"},
    )
    bosta_type_code = fields.Integer(string="Bosta type code", copy=False)
    bosta_type = fields.Char(string="Bosta type", copy=False)
    bosta_state_code = fields.Integer(string="Bosta state code", copy=False)
    bosta_state_value = fields.Char(string="Bosta state", copy=False)
    bosta_timeline_value = fields.Char(string="Bosta timeline", copy=False)
    tracking_number = fields.Char(string="Tracking number", index=True, copy=False)
    raw_business_reference = fields.Char(string="Business reference", copy=False)
    business_reference = fields.Char(string="Normalized reference", index=True, copy=False)
    match_reason = fields.Char(string="Match reason", copy=False, index=True)

    def action_open_link_wizard(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Link to Return Order"),
            "res_model": "izone.bosta.link.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_event_id": self.id},
        }

    def action_link_to_return(self, return_order, allow_closed=False):
        """Bind one unmatched CRP after the manual checks. Does not replay other events."""
        self.ensure_one()
        if not self.env.user.has_group("stock.group_stock_user"):
            raise UserError(_("Only warehouse users can link a carrier return."))
        if self.event_type != "crp_unmatched" or self.return_order_id:
            raise UserError(_("Only an unmatched carrier return can be linked."))
        if not return_order:
            raise UserError(_("Select a return order."))
        if return_order.company_id and return_order.company_id not in self.env.user.company_ids:
            raise UserError(_("The return belongs to another company."))
        if return_order.company_id and return_order.sale_order_id.company_id and return_order.company_id != return_order.sale_order_id.company_id:
            raise UserError(_("The return and its sale order are not in the same company."))
        if return_order.state in ("cancelled", "completed") and not allow_closed:
            raise UserError(
                _("Return %s is %s. Closed returns stay unmatched unless explicitly allowed.")
                % (return_order.name, return_order.state)
            )
        canonical = self.business_reference
        if canonical and not return_order._return_matches_reference(canonical):
            raise UserError(_("The business reference does not match this return's sale order."))
        tracking = (self.tracking_number or "").strip()
        if tracking:
            owner = self.env["izone.return.order"].search(
                [
                    ("bosta_return_tracking_number", "=", tracking),
                    ("id", "!=", return_order.id),
                ]
            )
            if owner:
                raise UserError(_("Tracking number %s is already linked to %s.") % (tracking, owner[0].name))
            if return_order.bosta_return_tracking_number and return_order.bosta_return_tracking_number != tracking:
                raise UserError(_("This return already has a different tracking number."))
        event = self.sudo()
        target = return_order.sudo()
        target._bind_crp_identity(tracking, canonical, event.bosta_type_code, event.bosta_type)
        event.write(
            {
                "return_order_id": target.id,
                "sale_order_id": target.sale_order_id.id,
                "event_type": "crp",
                "state": "processed",
                "match_reason": "manual",
                "processed_at": fields.Datetime.now(),
            }
        )
        message = target._apply_resolved_crp(
            target, event.bosta_state_code, event.bosta_state_value, event.bosta_timeline_value
        )
        event.result_message = message
        return True
    event_timestamp = fields.Datetime(string="Event timestamp", copy=False)
    payload = fields.Text(string="Redacted payload", copy=False)
    payload_hash = fields.Char(string="Payload hash", copy=False, index=True)


class IzoneBostaLinkWizard(models.TransientModel):
    _name = "izone.bosta.link.wizard"
    _description = "Link an unmatched Bosta CRP to a return"

    event_id = fields.Many2one("izone.return.event", required=True, readonly=True)
    return_order_id = fields.Many2one(
        "izone.return.order",
        string="Return order",
        required=True,
        domain="[('state', 'not in', ('cancelled', 'completed'))]",
    )
    allow_closed = fields.Boolean(
        string="Allow cancelled or completed return",
        help="Leave this off. A closed return is linked only when this box is checked.",
    )
    tracking_number = fields.Char(related="event_id.tracking_number")
    raw_business_reference = fields.Char(related="event_id.raw_business_reference")
    business_reference = fields.Char(related="event_id.business_reference")
    bosta_type = fields.Char(related="event_id.bosta_type")
    bosta_type_code = fields.Integer(related="event_id.bosta_type_code")
    bosta_state_code = fields.Integer(related="event_id.bosta_state_code")
    bosta_state_value = fields.Char(related="event_id.bosta_state_value")
    event_timestamp = fields.Datetime(related="event_id.event_timestamp")
    match_reason = fields.Char(related="event_id.match_reason")
    result_message = fields.Char(related="event_id.result_message")

    def action_link_to_return(self):
        self.ensure_one()
        self.event_id.action_link_to_return(self.return_order_id, allow_closed=self.allow_closed)
        return {"type": "ir.actions.act_window_close"}
