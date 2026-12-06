# -*- coding: utf-8 -*-
"""Bosta CRP (type 25) remote create — operator-initiated, idempotent."""

import logging

from psycopg2 import OperationalError

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import bosta_api_client, bosta_outbound_contract as bosta_contract
from ..services import bosta_crp_payload
from ..services import bosta_outbox_durable
from .izone_bosta_outbox import (
    OUTBOX_STATE_PENDING,
    OUTBOX_STATE_REMOTE_LOCKED,
    OUTBOX_STATE_REMOTE_SUBMITTED,
)

_logger = logging.getLogger(__name__)

CRP_API_DRAFT = "draft"
CRP_API_SUBMITTING = "submitting"
CRP_API_SUBMITTED = "submitted"
CRP_API_RECONCILE = "reconcile_pending"
CRP_API_ERROR = "error"


class IzoneBostaCrpShipment(models.Model):
    _name = "izone.bosta.crp.shipment"
    _description = "Bosta CRP shipment mapping"
    _order = "id desc"

    name = fields.Char(required=True, default=lambda self: _("Bosta CRP"))
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company, index=True)
    return_order_id = fields.Many2one(
        "izone.return.order",
        required=True,
        ondelete="cascade",
        index=True,
    )
    sale_order_id = fields.Many2one(related="return_order_id.sale_order_id", store=True, index=True)
    shopify_refund_id = fields.Char(related="return_order_id.shopify_refund_id", store=True)
    reconciliation_key = fields.Char(required=True, index=True, copy=False)
    global_reconciliation_ref = fields.Char(required=True, index=True, copy=False)
    tracking_number = fields.Char(index=True, copy=False)
    bosta_delivery_id = fields.Char(copy=False)
    api_state = fields.Selection(
        [
            (CRP_API_DRAFT, "Draft"),
            (CRP_API_SUBMITTING, "Submitting"),
            (CRP_API_SUBMITTED, "Submitted"),
            (CRP_API_RECONCILE, "Reconcile pending"),
            (CRP_API_ERROR, "Error"),
        ],
        default=CRP_API_DRAFT,
        required=True,
        index=True,
    )
    last_error = fields.Text(copy=False)
    last_sync_at = fields.Datetime(copy=False)

    _crp_return_uniq = models.Constraint(
        "unique(return_order_id)",
        "Each return may have only one Bosta CRP mapping.",
    )
    _crp_company_key_uniq = models.Constraint(
        "unique(company_id, reconciliation_key)",
        "This CRP reconciliation key is already in use.",
    )
    _crp_global_ref_uniq = models.Constraint(
        "unique(global_reconciliation_ref)",
        "CRP global reconciliation reference must be unique.",
    )

    @api.model
    def _config_param(self, key, default=None):
        return self.env["ir.config_parameter"].sudo().get_param(key, default)

    @api.model
    def crp_create_enabled(self):
        return self._config_param("izone_shipping_workflow.bosta_crp_create_enabled", "False") == "True"

    @api.model
    def _use_mock_client(self):
        return self._config_param("izone_shipping_workflow.bosta_use_mock_client", "True") == "True"

    @api.model
    def _api_client(self):
        if self._use_mock_client():
            return bosta_api_client.shared_mock_client()
        api_key = (self._config_param("izone_shipping_workflow.bosta_api_key") or "").strip()
        api_base = (
            self._config_param("izone_shipping_workflow.bosta_api_base")
            or bosta_contract.BOSTA_API_BASE_DEFAULT
        ).strip()
        if not api_key:
            raise bosta_api_client.BostaApiError("Bosta API key is not configured.", retryable=False)
        return bosta_api_client.BostaApiClient(api_base=api_base, api_key=api_key)

    @api.model
    def _build_reconciliation_key(self, return_order):
        return "bosta:crp:%s:%s" % (return_order.company_id.id, return_order.id)

    @api.model
    def create_for_return(self, return_order):
        return_order.ensure_one()
        key = self._build_reconciliation_key(return_order)
        existing = self.search([("return_order_id", "=", return_order.id)], limit=1)
        if existing:
            return existing
        global_ref = self.env["izone.bosta.outbound.outbox"].allocate_identity(
            return_order.company_id.id,
            key,
        )
        return self.create(
            {
                "name": _("CRP %s") % return_order.name,
                "company_id": return_order.company_id.id,
                "return_order_id": return_order.id,
                "reconciliation_key": key,
                "global_reconciliation_ref": global_ref,
            }
        )

    def _outbox_snapshot(self):
        self.ensure_one()
        return self.env["izone.bosta.outbound.outbox"].read_committed_snapshot(
            self.company_id.id,
            self.reconciliation_key,
        )

    def _durable_outbox_state(self, state):
        self.ensure_one()
        self.env["izone.bosta.outbound.outbox"].durable_set_state(
            self.company_id.id,
            self.reconciliation_key,
            self.global_reconciliation_ref,
            state,
        )

    def _search_remote(self):
        self.ensure_one()
        client = self._api_client()
        response = client.search_deliveries(
            business_reference=self.global_reconciliation_ref,
            tracking_number=self.tracking_number,
        )
        data = bosta_contract.parse_api_envelope(response)
        if isinstance(data, list):
            return data
        return [data] if data else []

    def _apply_remote_record(self, remote_body):
        self.ensure_one()
        record = bosta_api_client.parse_delivery_record(remote_body)
        tracking = bosta_api_client.extract_tracking_number(record)
        delivery_id = bosta_api_client.extract_delivery_id(record)
        self.write(
            {
                "tracking_number": tracking or self.tracking_number,
                "bosta_delivery_id": delivery_id or self.bosta_delivery_id,
                "api_state": CRP_API_SUBMITTED,
                "last_error": False,
                "last_sync_at": fields.Datetime.now(),
            }
        )
        ret = self.return_order_id
        if tracking:
            ret._bind_crp_identity(tracking, ret.business_reference, 25, "Customer Return Pickup")
            if ret.state in ("requested", "pickup_pending") and not ret.picking_ids:
                ret.write({"state": "pickup_pending", "carrier_reference": tracking})
        return tracking

    def _lock_row(self):
        self.ensure_one()
        try:
            self.env.cr.execute(
                "SELECT id FROM izone_bosta_crp_shipment WHERE id = %s FOR UPDATE NOWAIT",
                [self.id],
            )
        except OperationalError:
            raise UserError(_("Another process is submitting this Bosta CRP. Retry shortly.")) from None

    def action_submit_to_bosta(self):
        """Create CRP on Bosta (type 25). Operator-initiated only."""
        if not self.crp_create_enabled():
            raise UserError(
                _(
                    "Bosta CRP creation is disabled. "
                    "Enable izone_shipping_workflow.bosta_crp_create_enabled on TEST/UAT first."
                )
            )
        for mapping in self:
            ret = mapping.return_order_id
            if not ret.physical_return_required:
                raise UserError(_("Financial-only returns cannot create a Bosta pickup."))
            if ret.return_classification in ("financial_only", "goodwill", "shipping_only"):
                raise UserError(_("This return classification does not allow a physical Bosta pickup."))
            if ret.state not in ("requested", "pickup_pending"):
                raise UserError(_("CRP can only be created while the return awaits pickup."))
            if ret.bosta_return_tracking_number and mapping.api_state == CRP_API_SUBMITTED:
                return ret.bosta_return_tracking_number
            mapping._lock_row()
            snapshot = mapping._outbox_snapshot()
            if snapshot and snapshot["state"] == OUTBOX_STATE_REMOTE_SUBMITTED and mapping.tracking_number:
                return mapping.tracking_number
            if mapping.api_state == CRP_API_RECONCILE:
                remote = mapping._search_remote()
                if len(remote) == 1:
                    mapping._durable_outbox_state(OUTBOX_STATE_REMOTE_SUBMITTED)
                    return mapping._apply_remote_record(remote[0])
                raise UserError(
                    _("Bosta CRP reconciliation is still pending: %s")
                    % (mapping.last_error or _("unknown"))
                )
            try:
                payload = bosta_crp_payload.build_crp_create_payload(ret, mapping.global_reconciliation_ref)
            except bosta_contract.BostaPayloadValidationError as exc:
                mapping.write({"api_state": CRP_API_ERROR, "last_error": str(exc)[:2000]})
                raise UserError(str(exc)) from exc
            client = mapping._api_client()
            mapping.write({"api_state": CRP_API_SUBMITTING, "last_error": False})
            mapping._durable_outbox_state(OUTBOX_STATE_REMOTE_LOCKED)
            try:
                response = client.create_delivery(payload)
            except bosta_api_client.BostaApiError as exc:
                remote = mapping._search_remote()
                if len(remote) == 1:
                    mapping._durable_outbox_state(OUTBOX_STATE_REMOTE_SUBMITTED)
                    return mapping._apply_remote_record(remote[0])
                mapping.write(
                    {
                        "api_state": CRP_API_RECONCILE if exc.retryable else CRP_API_ERROR,
                        "last_error": str(exc)[:2000],
                    }
                )
                raise UserError(_("Bosta CRP creation failed: %s") % exc) from exc
            mapping._durable_outbox_state(OUTBOX_STATE_REMOTE_SUBMITTED)
            tracking = mapping._apply_remote_record(response)
            if not tracking:
                mapping.write(
                    {
                        "api_state": CRP_API_RECONCILE,
                        "last_error": "Missing tracking in Bosta response.",
                    }
                )
                raise UserError(_("Bosta response did not include a tracking number."))
            _logger.info(
                "Bosta CRP created return=%s tracking=%s ref=%s",
                ret.name,
                tracking,
                mapping.global_reconciliation_ref,
            )
        return mapping.tracking_number

    def action_retry_submit(self):
        for mapping in self:
            if mapping.api_state not in (CRP_API_ERROR, CRP_API_RECONCILE):
                raise UserError(_("Only failed or pending reconciliation CRP rows can be retried."))
            if mapping.api_state == CRP_API_ERROR:
                mapping.write({"api_state": CRP_API_DRAFT})
            mapping.action_submit_to_bosta()
        return True


class IzoneReturnOrderBostaCrpCreate(models.Model):
    _inherit = "izone.return.order"

    bosta_crp_shipment_id = fields.Many2one(
        "izone.bosta.crp.shipment",
        string="Bosta CRP mapping",
        compute="_compute_bosta_crp_shipment",
    )
    bosta_crp_api_state = fields.Selection(
        selection=[
            ("draft", "Draft"),
            ("submitting", "Submitting"),
            ("submitted", "Submitted"),
            ("reconcile_pending", "Reconcile pending"),
            ("error", "Error"),
        ],
        string="Bosta CRP API status",
        compute="_compute_bosta_crp_shipment",
    )
    bosta_crp_last_error = fields.Text(compute="_compute_bosta_crp_shipment")
    bosta_crp_last_sync_at = fields.Datetime(compute="_compute_bosta_crp_shipment")
    bosta_crp_provider_ref = fields.Char(string="Bosta provider reference", compute="_compute_bosta_crp_shipment")
    bosta_crp_create_enabled = fields.Boolean(
        compute="_compute_bosta_crp_flags",
    )
    bosta_crp_can_create = fields.Boolean(compute="_compute_bosta_crp_flags")

    def _compute_bosta_crp_shipment(self):
        Crp = self.env["izone.bosta.crp.shipment"]
        by_return = {
            row.return_order_id.id: row
            for row in Crp.search([("return_order_id", "in", self.ids)])
        }
        for order in self:
            mapping = by_return.get(order.id)
            order.bosta_crp_shipment_id = mapping
            order.bosta_crp_api_state = mapping.api_state if mapping else False
            order.bosta_crp_last_error = mapping.last_error if mapping else False
            order.bosta_crp_last_sync_at = mapping.last_sync_at if mapping else False
            order.bosta_crp_provider_ref = mapping.global_reconciliation_ref if mapping else False

    @api.depends("physical_return_required", "state", "bosta_return_tracking_number", "return_classification")
    def _compute_bosta_crp_flags(self):
        enabled = self.env["izone.bosta.crp.shipment"].crp_create_enabled()
        for order in self:
            order.bosta_crp_create_enabled = enabled
            order.bosta_crp_can_create = bool(
                enabled
                and order.physical_return_required
                and order.return_classification == "physical_product"
                and order.state in ("requested", "pickup_pending")
                and not order.bosta_return_tracking_number
            )

    def action_create_bosta_return_pickup(self):
        self.ensure_one()
        mapping = self.env["izone.bosta.crp.shipment"].create_for_return(self)
        mapping.action_submit_to_bosta()
        return True

    def action_retry_bosta_crp_pickup(self):
        for order in self:
            mapping = order.bosta_crp_shipment_id
            if not mapping:
                mapping = self.env["izone.bosta.crp.shipment"].search(
                    [("return_order_id", "=", order.id)], limit=1
                )
            if not mapping:
                raise UserError(_("No Bosta CRP mapping exists for %s.") % order.name)
            mapping.action_retry_submit()
        return True