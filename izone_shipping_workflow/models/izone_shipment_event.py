# -*- coding: utf-8 -*-
"""Shipment lifecycle events.

HIGH-2: Bosta physical-pickup authority lives ONLY in server-side protected
fields on this model. They are stamped exclusively inside the authenticated
Bosta webhook path (secret-validated ``accept_bosta_outbound_webhook`` ->
positively correlated ``izone.bosta.outbound.shipment``). Authority is carried
by Python ``contextvars`` (not reachable through RPC, not the Odoo context),
so no ORM create/write, context key or JSON payload can grant it.
"""
import contextvars
from contextlib import contextmanager

from odoo import api, fields, models

# Set only by accept_bosta_outbound_webhook after the shared secret matched.
_BOSTA_AUTH_COMPANY = contextvars.ContextVar("izone_bosta_auth_company", default=None)
# Set only by ingest_outbound_webhook after positive correlation under auth.
_BOSTA_PROVENANCE = contextvars.ContextVar("izone_bosta_provenance", default=None)
# Set only around the internal stamping write.
_BOSTA_STAMP = contextvars.ContextVar("izone_bosta_stamp", default=False)

PROTECTED_FIELDS = (
    "bosta_outbound_id",
    "bosta_webhook_verified",
    "bosta_physical_pickup",
    "bosta_verified_shipment_id",
)
# Changing any of these on a verified event voids its verification.
CORE_FIELDS = ("shipment_id", "lifecycle_state", "carrier", "tracking_ref", "sale_order_id", "event_key")


@contextmanager
def authenticated_bosta_webhook(company_id):
    token = _BOSTA_AUTH_COMPANY.set(company_id)
    try:
        yield
    finally:
        _BOSTA_AUTH_COMPANY.reset(token)


def authenticated_bosta_company():
    return _BOSTA_AUTH_COMPANY.get()


@contextmanager
def bosta_provenance(provenance):
    token = _BOSTA_PROVENANCE.set(provenance)
    try:
        yield
    finally:
        _BOSTA_PROVENANCE.reset(token)


def current_bosta_provenance():
    return _BOSTA_PROVENANCE.get()


class IzoneShipmentEvent(models.Model):
    _name = "izone.shipment.event"
    _description = "Shipment Lifecycle Event (idempotent)"
    _order = "id desc"

    name = fields.Char(required=True)
    event_key = fields.Char(required=True, index=True)
    carrier = fields.Char(default="unknown", index=True)
    tracking_ref = fields.Char(index=True)
    raw_status = fields.Char()
    lifecycle_state = fields.Char(index=True)
    received_at = fields.Datetime(default=fields.Datetime.now)
    processed_at = fields.Datetime()
    state = fields.Selection(
        [
            ("received", "Received"),
            ("processed", "Processed"),
            ("duplicate", "Duplicate"),
            ("skipped", "Skipped"),
            ("error", "Error"),
            ("needs_review", "Needs review / retry"),
        ],
        default="received",
        required=True,
        index=True,
    )
    result_message = fields.Char()
    shipment_id = fields.Many2one("izone.shipment", index=True, ondelete="cascade")
    sale_order_id = fields.Many2one("sale.order", index=True, ondelete="set null")
    picking_id = fields.Many2one("stock.picking", ondelete="set null")
    payload = fields.Text()
    # Server-side provenance (HIGH-2). Never trusted from payload/context.
    bosta_outbound_id = fields.Many2one(
        "izone.bosta.outbound.shipment", readonly=True, copy=False, ondelete="set null", index=True
    )
    bosta_verified_shipment_id = fields.Many2one(
        "izone.shipment", readonly=True, copy=False, ondelete="set null"
    )
    bosta_webhook_verified = fields.Boolean(readonly=True, copy=False)
    bosta_physical_pickup = fields.Boolean(readonly=True, copy=False)

    _event_key_uniq = models.Constraint(
        "unique(event_key)",
        "Duplicate shipment lifecycle event.",
    )

    @api.model
    def _izone_stamp_allowed(self):
        return bool(_BOSTA_STAMP.get()) and self.env.su

    @api.model_create_multi
    def create(self, vals_list):
        if not self._izone_stamp_allowed():
            vals_list = [{k: v for k, v in vals.items() if k not in PROTECTED_FIELDS} for vals in vals_list]
        return super().create(vals_list)

    def write(self, vals):
        if not self._izone_stamp_allowed():
            vals = {k: v for k, v in vals.items() if k not in PROTECTED_FIELDS}
            if any(k in vals for k in CORE_FIELDS) and any(self.sudo().mapped("bosta_webhook_verified")):
                vals.update({"bosta_webhook_verified": False, "bosta_physical_pickup": False})
        return super().write(vals)

    def copy_data(self, default=None):
        default = {k: v for k, v in (default or {}).items() if k not in PROTECTED_FIELDS}
        return super().copy_data(default)

    def _izone_stamp_bosta_provenance(self, provenance):
        """Internal: stamp server-side Bosta proof. Only from the trusted path."""
        self.ensure_one()
        token = _BOSTA_STAMP.set(True)
        try:
            self.sudo().write(
                {
                    "bosta_outbound_id": provenance["outbound_id"],
                    "bosta_verified_shipment_id": provenance["shipment_id"],
                    "bosta_webhook_verified": True,
                    "bosta_physical_pickup": bool(provenance.get("physical")),
                }
            )
        finally:
            _BOSTA_STAMP.reset(token)
