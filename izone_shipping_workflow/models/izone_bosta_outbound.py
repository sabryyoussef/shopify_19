# -*- coding: utf-8 -*-
"""Bosta outbound mapping — status ingestion; creation disabled by default."""

import json
import logging
from dataclasses import replace
from psycopg2 import OperationalError

from odoo import _, api, fields, models
from odoo.osv import expression
from odoo.exceptions import UserError

from ..services import bosta_address, bosta_api_client, bosta_outbox_durable, bosta_search
from ..services import bosta_outbound_contract as bosta_contract
from ..services import lifecycle_core as lc
from ..services import shopify_bosta_correlation as sbc
from . import izone_shipment_event as ev_mod
from ..services import webhook_security
from .izone_bosta_outbox import (
    OUTBOX_STATE_PENDING,
    OUTBOX_STATE_REMOTE_LOCKED,
    OUTBOX_STATE_REMOTE_SUBMITTED,
)

_logger = logging.getLogger(__name__)


class IzoneBostaOutboundShipment(models.Model):
    _name = "izone.bosta.outbound.shipment"
    _description = "Bosta outbound shipment mapping"
    _order = "id desc"

    name = fields.Char(required=True, default=lambda self: _("Bosta outbound"))
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company, index=True)
    shipment_id = fields.Many2one("izone.shipment", required=True, ondelete="cascade", index=True)
    sale_order_id = fields.Many2one(related="shipment_id.sale_order_id", store=True, index=True)
    business_reference = fields.Char(
        index=True,
        copy=False,
        help="Human order reference (Shopify/Odoo). Not used as the Bosta reconciliation key.",
    )
    global_reconciliation_ref = fields.Char(
        required=True,
        copy=False,
        index=True,
        help="Globally unique Bosta businessReference for durable reconciliation.",
    )
    reconciliation_key = fields.Char(required=True, index=True, copy=False)
    tracking_number = fields.Char(index=True, copy=False)
    bosta_delivery_id = fields.Char(copy=False)
    api_state = fields.Selection(
        [
            ("draft", "Draft"),
            ("submitting", "Submitting"),
            ("submitted", "Submitted"),
            ("reconcile_pending", "Reconcile pending"),
            ("error", "Error"),
            ("cancelled", "Cancelled"),
        ],
        default="draft",
        required=True,
        index=True,
    )
    last_error = fields.Text(copy=False)
    last_raw_status = fields.Char(copy=False)
    last_sync_at = fields.Datetime(copy=False)
    last_search_result_count = fields.Integer(copy=False)

    _reconciliation_company_uniq = models.Constraint(
        "unique(company_id, reconciliation_key)",
        "This reconciliation key was already used for a Bosta outbound shipment.",
    )
    _global_reconciliation_ref_uniq = models.Constraint(
        "unique(global_reconciliation_ref)",
        "Bosta global reconciliation reference must be unique.",
    )
    _tracking_company_uniq = models.Constraint(
        "unique(company_id, tracking_number)",
        "This Bosta tracking number is already linked in this company.",
    )

    @api.model
    def _config_param(self, key, default=None):
        return self.env["ir.config_parameter"].sudo().get_param(key, default)

    @api.model
    def _outbound_create_enabled(self):
        return (
            self._config_param("izone_shipping_workflow.bosta_outbound_create_enabled", "False") == "True"
        )

    @api.model
    def _use_mock_client(self):
        return self._config_param("izone_shipping_workflow.bosta_use_mock_client", "True") == "True"

    @api.model
    def _api_client(self):
        if self._use_mock_client():
            return bosta_api_client.shared_mock_client()
        api_key = (self._config_param("izone_shipping_workflow.bosta_api_key") or "").strip()
        api_base = (
            self._config_param("izone_shipping_workflow.bosta_api_base") or bosta_contract.BOSTA_API_BASE_DEFAULT
        ).strip()
        if not api_key:
            raise bosta_api_client.BostaApiError("Bosta API key is not configured.", retryable=False)
        return bosta_api_client.BostaApiClient(api_base=api_base, api_key=api_key)

    @api.model
    def _admin_state_code_map(self):
        raw = self._config_param("izone_shipping_workflow.bosta_outbound_state_code_map") or "{}"
        try:
            parsed = json.loads(raw)
        except (TypeError, ValueError):
            _logger.warning("Invalid bosta_outbound_state_code_map JSON; ignoring.")
            parsed = {}
        return bosta_contract.combined_send_state_code_map(parsed)

    @api.model
    def map_bosta_outbound_lifecycle(self, type_code, type_label, state_code, state_value):
        if not bosta_contract.payload_is_outbound_send(type_code, type_label):
            return None
        code_map = self._admin_state_code_map()
        code = state_code
        if code in (None, "", False) and state_value and str(state_value).strip().isdigit():
            code = int(state_value)
        if code not in (None, "", False):
            try:
                token = code_map.get(int(code))
            except (TypeError, ValueError):
                token = None
            if token:
                return lc.normalize_status(token) or token
            return None
        if state_value:
            mapped = lc.normalize_status(state_value)
            if mapped:
                return mapped
        return None

    @api.model
    def _build_reconciliation_key(self, shipment, picking=None):
        picking_id = picking.id if picking else 0
        return "bosta:outbound:%s:%s:%s" % (shipment.company_id.id, shipment.id, picking_id)

    @api.model
    def _business_reference_for_order(self, order):
        return (order.client_order_ref or order.name or "").strip()

    @api.model
    def _delivery_payload_from_order(self, order, global_ref):
        partner = order.partner_shipping_id or order.partner_id
        product_lines = order.order_line.filtered(lambda line: not line.display_type and line.product_id)
        payload = {
            "deliveryType": bosta_contract.BOSTA_TYPE_SEND_CODE,
            "businessReference": global_ref,
            "receiver": bosta_address.build_receiver(partner),
            "dropOffAddress": bosta_address.build_drop_off_address(partner),
            "specs": bosta_address.build_goods_specs(
                order.name,
                len(product_lines) or 1,
            ),
        }
        cod = sum(product_lines.mapped("price_total"))
        if cod > 0:
            payload["cod"] = cod
        return payload

    def _apply_remote_record(self, remote_body):
        self.ensure_one()
        record = bosta_api_client.parse_delivery_record(remote_body)
        tracking = bosta_api_client.extract_tracking_number(record)
        delivery_id = bosta_api_client.extract_delivery_id(record)
        self.write(
            {
                "tracking_number": tracking or self.tracking_number,
                "bosta_delivery_id": delivery_id or self.bosta_delivery_id,
                "api_state": "submitted",
                "last_error": False,
                "last_sync_at": fields.Datetime.now(),
            }
        )
        return tracking

    def _search_deliveries_all(self):
        self.ensure_one()
        client = self._api_client()
        response = client.search_deliveries(
            business_reference=self.global_reconciliation_ref,
            tracking_number=self.tracking_number,
        )
        full_list = bosta_search.parse_search_deliveries_list(response)
        scoped = bosta_search.filter_by_business_reference(full_list, self.global_reconciliation_ref)
        self.last_search_result_count = len(full_list)
        return scoped, full_list

    def _outbox_snapshot(self):
        self.ensure_one()
        return self.env["izone.bosta.outbound.outbox"].read_committed_snapshot(
            self.company_id.id,
            self.reconciliation_key,
            self.global_reconciliation_ref,
        )

    def _durable_outbox_state(self, state):
        self.ensure_one()
        ok = self.env["izone.bosta.outbound.outbox"].durable_set_state(
            self.company_id.id,
            self.reconciliation_key,
            self.global_reconciliation_ref,
            state,
        )
        if not ok:
            raise UserError(_("Bosta durable outbox state could not be persisted."))

    def _schedule_outbox_outbound_link(self):
        self.ensure_one()
        ref = self.global_reconciliation_ref
        outbound_id = self.id
        registry = self.env.registry

        def _link():
            if not bosta_outbox_durable.link_outbound_id(registry, ref, outbound_id):
                _logger.warning("Outbox outbound link failed for reconciliation ref %s", ref)

        self.env.cr.postcommit.add(_link)

    def _reconcile_from_carrier(self):
        """Fail closed unless exactly one delivery matches ``global_reconciliation_ref``."""
        self.ensure_one()
        scoped, full_list = self._search_deliveries_all()
        if len(scoped) == 1:
            self._durable_outbox_state(OUTBOX_STATE_REMOTE_SUBMITTED)
            return self._apply_remote_record(scoped[0])
        if len(scoped) > 1:
            message = _("Multiple Bosta deliveries match reconciliation ref %s.") % self.global_reconciliation_ref
            self.write({"api_state": "reconcile_pending", "last_error": message[:2000]})
            raise UserError(message)
        if len(full_list) > 1:
            message = _(
                "Bosta search returned %(count)s deliveries but none match reconciliation ref %(ref)s."
            ) % {"count": len(full_list), "ref": self.global_reconciliation_ref}
            self.write({"api_state": "reconcile_pending", "last_error": message[:2000]})
            raise UserError(message)
        message = _(
            "No Bosta delivery found for reconciliation ref %(ref)s yet. Retry later."
        ) % {"ref": self.global_reconciliation_ref}
        self.write({"api_state": "reconcile_pending", "last_error": message[:2000]})
        raise UserError(message)

    def action_create_on_carrier(self, picking=None):
        self.ensure_one()
        if not self._outbound_create_enabled():
            raise UserError(
                _(
                    "Direct Bosta shipment creation is disabled. "
                    "Shopify fulfills orders to Bosta; use status webhooks only."
                )
            )
        self._lock_for_submit()
        snapshot = self._outbox_snapshot()
        if snapshot and snapshot["state"] in (OUTBOX_STATE_REMOTE_LOCKED, OUTBOX_STATE_REMOTE_SUBMITTED):
            if self.tracking_number and self.api_state == "submitted":
                return self.tracking_number
            return self._reconcile_from_carrier()
        if self.tracking_number and self.api_state == "submitted":
            return self.tracking_number
        if self.api_state == "reconcile_pending":
            raise UserError(
                _("Bosta reconciliation is pending. Do not create another shipment until resolved.")
            )
        if self.api_state in ("error", "submitting"):
            self._reconcile_from_carrier()

        if not snapshot:
            try:
                ref = self.env["izone.bosta.outbound.outbox"].allocate_identity(
                    self.company_id.id,
                    self.reconciliation_key,
                )
            except bosta_outbox_durable.BostaOutboxPersistenceError as exc:
                raise UserError(_("Bosta outbox identity persistence failed: %s") % exc) from exc
            if ref != self.global_reconciliation_ref:
                raise UserError(_("Bosta reconciliation identity mismatch with durable outbox."))
            snapshot = self._outbox_snapshot()
        if not snapshot:
            raise UserError(_("Bosta durable outbox row is missing for this shipment."))
        if snapshot["state"] != OUTBOX_STATE_PENDING:
            return self._reconcile_from_carrier()

        try:
            payload = self._delivery_payload_from_order(self.sale_order_id, self.global_reconciliation_ref)
        except bosta_contract.BostaPayloadValidationError as exc:
            self.write({"api_state": "error", "last_error": str(exc)[:2000]})
            raise UserError(str(exc)) from exc

        client = self._api_client()
        self.write(
            {
                "api_state": "submitting",
                "business_reference": self._business_reference_for_order(self.sale_order_id),
            }
        )
        self._durable_outbox_state(OUTBOX_STATE_REMOTE_LOCKED)
        try:
            response = client.create_delivery(payload)
        except bosta_api_client.BostaApiError as exc:
            scoped, _full = self._search_deliveries_all()
            if len(scoped) == 1:
                self._durable_outbox_state(OUTBOX_STATE_REMOTE_SUBMITTED)
                return self._apply_remote_record(scoped[0])
            self.write(
                {
                    "api_state": "reconcile_pending",
                    "last_error": str(exc)[:2000],
                }
            )
            raise UserError(_("Bosta shipment creation failed: %s") % exc) from exc
        self._durable_outbox_state(OUTBOX_STATE_REMOTE_SUBMITTED)
        tracking = self._apply_remote_record(response)
        if not tracking:
            self.write(
                {
                    "api_state": "reconcile_pending",
                    "last_error": "Missing tracking in Bosta response.",
                }
            )
            raise UserError(_("Bosta response did not include a tracking number."))
        return tracking

    def _lock_for_submit(self):
        self.ensure_one()
        try:
            self.env.cr.execute(
                "SELECT id FROM izone_bosta_outbound_shipment WHERE id = %s FOR UPDATE NOWAIT",
                [self.id],
            )
        except OperationalError:
            raise UserError(_("Another process is submitting this Bosta shipment. Retry shortly.")) from None

    @api.model
    def create_for_shipment(self, shipment, picking=None, force=False):
        shipment.ensure_one()
        key = self._build_reconciliation_key(shipment, picking)
        existing = self.search(
            [("company_id", "=", shipment.company_id.id), ("reconciliation_key", "=", key)],
            limit=1,
        )
        if existing:
            return existing
        try:
            global_ref = self.env["izone.bosta.outbound.outbox"].allocate_identity(
                shipment.company_id.id,
                key,
            )
        except bosta_outbox_durable.BostaOutboxPersistenceError as exc:
            raise UserError(_("Bosta outbox identity persistence failed: %s") % exc) from exc
        mapping = self.create(
            {
                "name": _("Bosta %s") % shipment.sale_order_id.name,
                "company_id": shipment.company_id.id,
                "shipment_id": shipment.id,
                "reconciliation_key": key,
                "global_reconciliation_ref": global_ref,
                "business_reference": self._business_reference_for_order(shipment.sale_order_id),
            }
        )
        mapping._schedule_outbox_outbound_link()
        return mapping

    def action_cancel_on_carrier(self):
        self.ensure_one()
        if not self.bosta_delivery_id and not self.tracking_number:
            raise UserError(_("No Bosta delivery id or tracking number to cancel."))
        client = self._api_client()
        delivery_id = self.bosta_delivery_id
        try:
            if delivery_id:
                client.terminate_delivery(delivery_id)
            else:
                tracking = self.tracking_number
                remote = client.get_delivery_tracking(tracking)
                delivery_id = bosta_api_client.extract_delivery_id(
                    bosta_api_client.parse_delivery_record(remote)
                )
                if delivery_id:
                    client.terminate_delivery(delivery_id)
        except bosta_api_client.BostaApiError as exc:
            self.write({"api_state": "error", "last_error": str(exc)[:2000]})
            raise UserError(_("Bosta cancellation failed: %s") % exc) from exc
        self.write({"api_state": "cancelled", "last_sync_at": fields.Datetime.now()})
        self.env["izone.shipment"].apply_carrier_status(
            self.sale_order_id,
            "cancelled",
            carrier="bosta",
            event_key="bosta:cancel:%s:%s" % (self.company_id.id, self.tracking_number or self.id),
            tracking_ref=self.tracking_number,
        )
        return True

    @api.model
    def _company_from_webhook_secret(self, header_secret):
        """Derive company only from per-company webhook secrets (optional legacy single-company fallback)."""
        provided = (header_secret or "").strip()
        if not provided:
            return self.env["res.company"].browse(), "unauthorized"
        ICP = self.env["ir.config_parameter"].sudo()
        Company = self.env["res.company"].sudo()
        matched = Company.browse()
        for company in Company.search([]):
            param = webhook_security.outbound_webhook_secret_param(company.id)
            secret = (ICP.get_param(param) or "").strip()
            if webhook_security.secrets_equal(secret, provided):
                matched |= company
        if len(matched) == 1:
            return matched, False
        if len(matched) > 1:
            return Company.browse(), "ambiguous_company"
        legacy = (ICP.get_param("izone_shipping_workflow.bosta_outbound_webhook_secret") or "").strip()
        if webhook_security.secrets_equal(legacy, provided):
            companies = Company.search([])
            if len(companies) == 1:
                return companies, False
        return Company.browse(), "unauthorized"

    @api.model
    def accept_bosta_outbound_webhook(self, payload, header_secret, claimed_company_id=None):
        company, company_error = self._company_from_webhook_secret(header_secret)
        if company_error:
            return company_error, False, False
        if claimed_company_id is not None:
            try:
                claimed = int(claimed_company_id)
            except (TypeError, ValueError):
                claimed = None
            if claimed and claimed != company.id:
                return "company_mismatch", False, False
        with ev_mod.authenticated_bosta_webhook(company.id):
            ok, message = self.with_company(company).ingest_outbound_webhook(payload or {})
        if not ok:
            return "unmapped", False, message
        return False, True, False

    @api.model
    def _outbound_business_reference_token(self, payload):
        ReturnOrder = self.env["izone.return.order"]
        raw_reference = (payload or {}).get("businessReference") or (payload or {}).get("business_reference")
        canonical = ReturnOrder.normalize_business_reference(raw_reference)
        if not canonical and isinstance(raw_reference, str):
            canonical = raw_reference.strip() or False
        return raw_reference, canonical

    @api.model
    def _records_to_correlation_candidates(self, outbounds):
        candidates = []
        for outbound in outbounds:
            order = outbound.sale_order_id
            candidates.append(
                sbc.ShipmentCorrelationCandidate(
                    company_id=outbound.company_id.id,
                    shipment_id=outbound.shipment_id.id,
                    sale_order_id=order.id,
                    shopify_order_id=getattr(order, "shopify_order_id", None) or None,
                    shopify_fulfillment_id=None,
                    global_reconciliation_ref=outbound.global_reconciliation_ref,
                    bosta_tracking_number=outbound.tracking_number,
                    bosta_delivery_id=outbound.bosta_delivery_id,
                    business_reference=outbound.business_reference,
                    client_order_ref=order.client_order_ref,
                    order_name=order.name,
                )
            )
        return candidates

    @api.model
    def _correlation_tracking_conflict(self, company_id, tracking, canonical):
        if not tracking:
            return None
        if canonical:
            ref_rows = self.search(
                [("company_id", "=", company_id), ("global_reconciliation_ref", "=", canonical)]
            )
            for outbound in ref_rows:
                if outbound.tracking_number and outbound.tracking_number != tracking:
                    return sbc.CorrelationResult(
                        outcome=sbc.OUTCOME_NEEDS_REVIEW,
                        reason=sbc.REASON_TRACKING_CONFLICT,
                        message="businessReference matches outbound with different tracking.",
                        candidate_shipment_ids=(outbound.shipment_id.id,),
                    )
        return None

    @api.model
    def _search_correlation_outbound_rows(self, company_id, payload):
        ReturnOrder = self.env["izone.return.order"]
        tracking = ReturnOrder._bosta_tracking_number(payload or {})
        delivery_id = (payload or {}).get("_id") or (payload or {}).get("id") or (payload or {}).get("deliveryId")
        _raw, canonical = self._outbound_business_reference_token(payload)
        or_domains = []
        if tracking:
            or_domains.append([("tracking_number", "=", tracking)])
        if delivery_id:
            or_domains.append([("bosta_delivery_id", "=", str(delivery_id).strip())])
        if canonical:
            or_domains.append([("global_reconciliation_ref", "=", canonical)])
            legacy_token = sbc.normalize_business_reference(canonical) or (
                canonical if isinstance(canonical, str) and canonical.startswith("#") else False
            )
            if legacy_token:
                orders = ReturnOrder._sale_orders_for_business_reference(legacy_token)
                orders = orders.filtered(lambda order: order.company_id.id == company_id)
                if orders:
                    or_domains.append([("sale_order_id", "in", orders.ids)])
        if not or_domains:
            return self.browse(), canonical
        company_rows = self.search(
            expression.AND([[("company_id", "=", company_id)], expression.OR(or_domains)])
        )
        collision_rows = self.search(
            expression.AND([[("company_id", "!=", company_id)], expression.OR(or_domains)])
        )
        return company_rows | collision_rows, canonical

    @api.model
    def _record_outbound_correlation_review(
        self, payload, lifecycle, tracking, state_code, state_value, canonical_hint, correlation
    ):
        company_id = self.env.company.id
        reason = correlation.message or correlation.reason
        if correlation.reason in (
            sbc.REASON_MULTIPLE_CANDIDATES,
            sbc.REASON_CONFLICTING_IDENTIFIERS,
            sbc.REASON_CROSS_COMPANY_COLLISION,
        ):
            reason = _("Ambiguous outbound correlation (%s)") % correlation.reason
        elif correlation.reason == sbc.REASON_MISSING_IDENTIFIERS:
            reason = _("Carrier event has no correlation identifiers.")
        elif correlation.reason == sbc.REASON_UNMATCHED:
            reason = _("No outbound mapping for tracking %s") % (tracking or "-")
        elif correlation.reason == sbc.REASON_TRACKING_CONFLICT:
            reason = _("Tracking number conflicts with known outbound shipment tracking.")
        event_key = "bosta:outbound-review:%s:%s:%s:%s" % (
            company_id,
            tracking or canonical_hint or "missing",
            state_code if state_code is not False else "nostate",
            (state_value or "").strip().lower().replace(" ", "_")[:40],
        )
        Event = self.env["izone.shipment.event"].sudo()
        event = Event.search([("event_key", "=", event_key)], limit=1)
        vals = {
            "name": "bosta:%s" % event_key,
            "event_key": event_key,
            "carrier": "bosta",
            "tracking_ref": tracking,
            "raw_status": state_value or str(state_code or ""),
            "lifecycle_state": lifecycle,
            "state": "needs_review",
            "result_message": (reason or correlation.reason)[:500],
            "payload": json.dumps(payload or {}, default=str)[:8000],
        }
        if correlation.candidate_shipment_ids:
            vals["result_message"] = ("%s candidates=%s") % (
                vals["result_message"],
                ",".join(str(sid) for sid in correlation.candidate_shipment_ids),
            )[:500]
        if event:
            event.write({k: v for k, v in vals.items() if k not in ("name", "event_key")})
        else:
            Event.create(vals)
        return False, reason

    @api.model
    def ingest_outbound_webhook(self, payload):
        """Apply a Bosta Send status event. Never creates carrier shipments."""
        ReturnOrder = self.env["izone.return.order"]
        if ReturnOrder._payload_is_customer_return_pickup(payload or {}):
            return False, _("Payload is Customer Return Pickup; use return webhook.")

        type_code, type_label = ReturnOrder._bosta_type_parts(payload or {})
        state_code, state_value, _timeline = ReturnOrder._bosta_state_parts(payload or {})
        if isinstance(payload.get("state"), int) and state_code in (None, "", False):
            state_code = payload.get("state")
        tracking = ReturnOrder._bosta_tracking_number(payload or {})
        lifecycle = self.map_bosta_outbound_lifecycle(type_code, type_label, state_code, state_value)
        if not lifecycle:
            return False, _("Unmapped Bosta outbound status.")

        company_id = self.env.company.id
        _raw_ref, canonical = self._outbound_business_reference_token(payload)
        correlation_rows, _canonical = self._search_correlation_outbound_rows(company_id, payload)
        candidates = self._records_to_correlation_candidates(correlation_rows)
        event = sbc.carrier_event_from_bosta_payload(company_id, payload)
        if canonical:
            business_reference = (_raw_ref if isinstance(_raw_ref, str) else None) or event.business_reference
            event = replace(
                event,
                global_reconciliation_ref=str(canonical),
                business_reference=business_reference,
            )

        tracking_conflict = self._correlation_tracking_conflict(company_id, tracking, canonical)
        if tracking_conflict:
            return self._record_outbound_correlation_review(
                payload,
                lifecycle,
                tracking,
                state_code,
                state_value,
                canonical,
                tracking_conflict,
            )

        correlation = sbc.correlate_carrier_event(
            event,
            candidates,
            allow_weak_identifiers=False,
        )
        if correlation.outcome != sbc.OUTCOME_MATCHED:
            return self._record_outbound_correlation_review(
                payload,
                lifecycle,
                tracking,
                state_code,
                state_value,
                canonical,
                correlation,
            )

        outbound = self.search(
            [("company_id", "=", company_id), ("shipment_id", "=", correlation.shipment_id)],
            limit=1,
        )
        if not outbound:
            correlation = sbc.CorrelationResult(
                outcome=sbc.OUTCOME_NEEDS_REVIEW,
                reason=sbc.REASON_UNMATCHED,
                message="Correlated shipment has no outbound mapping.",
            )
            return self._record_outbound_correlation_review(
                payload,
                lifecycle,
                tracking,
                state_code,
                state_value,
                canonical,
                correlation,
            )

        event_key = "bosta:outbound:%s:%s:%s:%s" % (
            company_id,
            tracking or outbound.id,
            state_code if state_code is not False else "nostate",
            (state_value or "").strip().lower().replace(" ", "_")[:40],
        )
        enriched = dict(payload or {})
        Shipment = self.env["izone.shipment"]
        enriched.update(
            Shipment.bosta_pickup_provenance_payload(
                correlation.reason,
                physical_pickup=(lifecycle == lc.STATE_HANDED),
            )
        )
        provenance = None
        if ev_mod.authenticated_bosta_company() == company_id:
            provenance = {
                "outbound_id": outbound.id,
                "shipment_id": outbound.shipment_id.id,
                "physical": lifecycle == lc.STATE_HANDED,
            }
        with ev_mod.bosta_provenance(provenance):
            Shipment.apply_carrier_status(
                outbound.sale_order_id,
                lifecycle,
                carrier="bosta",
                event_key=event_key,
                tracking_ref=tracking,
                payload=enriched,
            )
        outbound.write(
            {
                "last_raw_status": state_value or str(state_code or ""),
                "last_sync_at": fields.Datetime.now(),
            }
        )
        return True, False
