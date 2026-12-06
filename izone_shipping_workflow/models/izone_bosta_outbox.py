# -*- coding: utf-8 -*-
"""Durable outbox for Bosta remote create (isolated DB transactions)."""

import logging

from odoo import api, fields, models

from ..services import bosta_outbox_durable

_logger = logging.getLogger(__name__)

OUTBOX_STATE_PENDING = "pending"
OUTBOX_STATE_REMOTE_LOCKED = "remote_locked"
OUTBOX_STATE_REMOTE_SUBMITTED = "remote_submitted"
OUTBOX_STATE_FAILED = "failed"


class IzoneBostaOutboundOutbox(models.Model):
    _name = "izone.bosta.outbound.outbox"
    _description = "Bosta outbound remote create outbox"
    _order = "id desc"

    company_id = fields.Many2one("res.company", required=True, index=True)
    reconciliation_key = fields.Char(required=True, index=True)
    global_reconciliation_ref = fields.Char(required=True, index=True)
    outbound_id = fields.Many2one("izone.bosta.outbound.shipment", ondelete="set null")
    state = fields.Selection(
        [
            (OUTBOX_STATE_PENDING, "Pending remote submit"),
            (OUTBOX_STATE_REMOTE_LOCKED, "Remote create locked"),
            (OUTBOX_STATE_REMOTE_SUBMITTED, "Remote submit acknowledged"),
            (OUTBOX_STATE_FAILED, "Failed"),
        ],
        default=OUTBOX_STATE_PENDING,
        required=True,
        index=True,
    )
    last_error = fields.Text()

    _outbox_company_key_uniq = models.Constraint(
        "unique(company_id, reconciliation_key)",
        "An outbox row already exists for this reconciliation key.",
    )
    _outbox_global_ref_uniq = models.Constraint(
        "unique(global_reconciliation_ref)",
        "Outbox global reconciliation reference must be unique.",
    )

    @api.model
    def allocate_identity(self, company_id, reconciliation_key):
        """Persist identity before any remote HTTP call (isolated worker cursor)."""
        return bosta_outbox_durable.allocate_identity(
            self.env.registry,
            company_id,
            reconciliation_key,
        )

    @api.model
    def durable_set_state(self, company_id, reconciliation_key, global_ref, state):
        return bosta_outbox_durable.set_outbox_state(
            self.env.registry,
            company_id,
            reconciliation_key,
            global_ref,
            state,
        )

    @api.model
    def read_committed_snapshot(self, company_id, reconciliation_key, global_ref=None):
        return bosta_outbox_durable.read_outbox_snapshot(
            self.env.registry,
            company_id,
            reconciliation_key,
            global_ref=global_ref,
        )
