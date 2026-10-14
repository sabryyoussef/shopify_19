# -*- coding: utf-8 -*-
"""Fail-closed Paymob outbound HTTP guard (Training inbound-only).

Mirrors the Shopify inbound-only guard: only databases listed in
``shopify_outbound_guard.PRODUCTION_OUTBOUND_DATABASES`` (izone_fresh) may
contact the Paymob API. Training (odoo_test), disposable/test databases,
unknown names, or a missing env are blocked before any HTTP request.
Configuration alone can never enable outbound Paymob calls on a
non-production database name.
"""

from __future__ import annotations

from odoo import _
from odoo.exceptions import UserError

from .shopify_outbound_guard import POLICY_FULL, resolve_outbound_policy


class PaymobOutboundBlocked(UserError):
    """Outbound Paymob HTTP call blocked by database policy."""


def assert_paymob_outbound_allowed(env, operation: str = "") -> None:
    """Raise PaymobOutboundBlocked unless this database is production-enabled."""
    policy = resolve_outbound_policy(env=env)
    if policy == POLICY_FULL:
        return
    dbname = getattr(getattr(env, "cr", None), "dbname", None) or "unknown"
    raise PaymobOutboundBlocked(
        _(
            "Paymob outbound API call blocked (policy=%(policy)s, database=%(db)s, "
            "operation=%(op)s). Training does not contact Paymob."
        )
        % {"policy": policy, "db": dbname, "op": operation or "unknown"}
    )
