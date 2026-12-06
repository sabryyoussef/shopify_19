# -*- coding: utf-8 -*-
"""Durable outbox writes on an isolated DB cursor (never the HTTP request transaction)."""

import logging
import uuid

from psycopg2 import IntegrityError

_logger = logging.getLogger(__name__)


def _is_unique_violation(exc):
    if isinstance(exc, IntegrityError):
        return True
    return getattr(exc, "pgcode", None) == "23505"


class BostaOutboxPersistenceError(RuntimeError):
    """Raised when durable outbox persistence could not be verified."""


def _apply_pg_timeouts(cr, lock_timeout="5s", statement_timeout="30s"):
    cr.execute("SET lock_timeout = %s", [lock_timeout])
    cr.execute("SET statement_timeout = %s", [statement_timeout])


def _outbox_env(registry):
    from odoo import api, SUPERUSER_ID

    cr = registry.cursor()
    _apply_pg_timeouts(cr)
    return cr, api.Environment(cr, SUPERUSER_ID, {})


def _verify_row(cr, global_ref):
    cr.execute(
        "SELECT id FROM izone_bosta_outbound_outbox WHERE global_reconciliation_ref = %s",
        [global_ref],
    )
    return cr.fetchone() is not None


def read_outbox_snapshot(registry, company_id, reconciliation_key, global_ref=None):
    """Read committed outbox state on a fresh cursor (visible across transactions)."""
    company_id = int(company_id)
    key = (reconciliation_key or "").strip()
    cr, env = _outbox_env(registry)
    try:
        Outbox = env["izone.bosta.outbound.outbox"].sudo()
        if global_ref:
            row = Outbox.search([("global_reconciliation_ref", "=", global_ref)], limit=1)
        else:
            row = Outbox.search(
                [("company_id", "=", company_id), ("reconciliation_key", "=", key)],
                limit=1,
            )
        if not row:
            return None
        return {
            "id": row.id,
            "state": row.state,
            "global_reconciliation_ref": row.global_reconciliation_ref,
            "outbound_id": row.outbound_id.id or False,
            "reconciliation_key": row.reconciliation_key,
        }
    finally:
        cr.close()


def allocate_identity(registry, company_id, reconciliation_key):
    """Persist reconciliation identity before any remote HTTP call."""
    company_id = int(company_id)
    key = (reconciliation_key or "").strip()
    if not key:
        raise ValueError("reconciliation_key is required")

    cr, env = _outbox_env(registry)
    try:
        Outbox = env["izone.bosta.outbound.outbox"].sudo()
        row = Outbox.search(
            [("company_id", "=", company_id), ("reconciliation_key", "=", key)],
            limit=1,
        )
        if row:
            ref = row.global_reconciliation_ref
            cr.commit()
            if not _verify_row(cr, ref):
                raise BostaOutboxPersistenceError("Outbox identity not visible after commit.")
            return ref
        ref = str(uuid.uuid4())
        try:
            Outbox.create(
                {
                    "company_id": company_id,
                    "reconciliation_key": key,
                    "global_reconciliation_ref": ref,
                    "state": "pending",
                }
            )
        except Exception as exc:
            if not _is_unique_violation(exc):
                cr.rollback()
                raise
            cr.rollback()
            Outbox = env["izone.bosta.outbound.outbox"].sudo()
            row = Outbox.search(
                [("company_id", "=", company_id), ("reconciliation_key", "=", key)],
                limit=1,
            )
            if not row:
                raise BostaOutboxPersistenceError(
                    "Concurrent outbox allocation lost race for key %s." % key
                )
            ref = row.global_reconciliation_ref
        cr.commit()
        if not _verify_row(cr, ref):
            raise BostaOutboxPersistenceError("Outbox identity not persisted for ref %s." % ref)
        return ref
    finally:
        cr.close()


def set_outbox_state(registry, company_id, reconciliation_key, global_ref, state):
    """Update outbox state on isolated cursor (never sets outbound_id)."""
    cr, env = _outbox_env(registry)
    try:
        Outbox = env["izone.bosta.outbound.outbox"].sudo()
        domain = [("global_reconciliation_ref", "=", global_ref)]
        if not global_ref:
            domain = [
                ("company_id", "=", int(company_id)),
                ("reconciliation_key", "=", (reconciliation_key or "").strip()),
            ]
        row = Outbox.search(domain, limit=1)
        if not row:
            cr.rollback()
            return False
        row.write({"state": state})
        cr.commit()
        if not _verify_row(cr, global_ref):
            return False
        return True
    finally:
        cr.close()


def link_outbound_id(registry, global_ref, outbound_id):
    """Attach outbound FK after the business transaction has committed."""
    cr, env = _outbox_env(registry)
    try:
        Outbox = env["izone.bosta.outbound.outbox"].sudo()
        row = Outbox.search([("global_reconciliation_ref", "=", global_ref)], limit=1)
        if not row:
            cr.rollback()
            return False
        row.write({"outbound_id": int(outbound_id)})
        cr.commit()
        return True
    finally:
        cr.close()
