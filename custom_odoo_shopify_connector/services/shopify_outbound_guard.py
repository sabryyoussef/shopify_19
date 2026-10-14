# -*- coding: utf-8 -*-
"""Fail-closed Shopify Admin API outbound mutation guard (Training inbound-only)."""

from __future__ import annotations

import re
from typing import Any, Optional

from odoo import _
from odoo.exceptions import UserError

# Databases that may perform outbound Shopify Admin API mutations.
PRODUCTION_OUTBOUND_DATABASES = frozenset({"izone_fresh"})

# Training: real inbound webhooks/imports OK; no outbound Shopify API writes.
TRAINING_INBOUND_ONLY_DATABASES = frozenset({"odoo_test"})

ICP_OUTBOUND_POLICY = "custom_odoo_shopify_connector.shopify_outbound_policy"
POLICY_INBOUND_ONLY = "inbound_only"
POLICY_FULL = "full"

MUTATION_HTTP_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})

_GRAPHQL_MUTATION = re.compile(r"\bmutation\b", re.IGNORECASE)


class ShopifyOutboundMutationBlocked(UserError):
    """Outbound Shopify API write blocked by database policy."""


def is_outbound_shopify_http_call(method: str, path: str = "", data: Any = None) -> bool:
    """True when the HTTP call would mutate Shopify (not a safe read)."""
    verb = (method or "").upper()
    if verb in ("GET", "HEAD", "OPTIONS"):
        return False
    if verb == "POST" and isinstance(data, dict) and "query" in data:
        return _graphql_payload_is_mutation(data)
    if verb in MUTATION_HTTP_METHODS:
        return True
    return True


def _graphql_payload_is_mutation(data: Any) -> bool:
    if not isinstance(data, dict):
        return False
    query = data.get("query") or data.get("mutation") or ""
    if not isinstance(query, str):
        return False
    stripped = query.lstrip()
    return bool(_GRAPHQL_MUTATION.search(stripped))


def _config_policy(env) -> Optional[str]:
    if env is None:
        return None
    try:
        value = env["ir.config_parameter"].sudo().get_param(ICP_OUTBOUND_POLICY)
    except Exception:
        return None
    if value in (POLICY_INBOUND_ONLY, POLICY_FULL):
        return value
    return None


def resolve_outbound_policy(env=None, dbname: Optional[str] = None) -> str:
    """
    Return POLICY_FULL or POLICY_INBOUND_ONLY.

    Fail closed: unknown database, missing env, or ambiguous config → inbound_only.
    Database name is authoritative over config for Training/Production lists.
    """
    name = (dbname or "").strip()
    if not name and env is not None and getattr(env, "cr", None):
        name = (env.cr.dbname or "").strip()

    if name in TRAINING_INBOUND_ONLY_DATABASES:
        return POLICY_INBOUND_ONLY
    if name in PRODUCTION_OUTBOUND_DATABASES:
        return POLICY_FULL

    cfg = _config_policy(env)
    if cfg == POLICY_FULL and name in PRODUCTION_OUTBOUND_DATABASES:
        return POLICY_FULL
    if cfg == POLICY_INBOUND_ONLY:
        return POLICY_INBOUND_ONLY
    if cfg == POLICY_FULL:
        # Config alone cannot enable outbound on non-production DB names.
        return POLICY_INBOUND_ONLY

    if not name:
        return POLICY_INBOUND_ONLY

    lowered = name.lower()
    if any(token in lowered for token in ("disposable", "test", "qualification", "wp6", "wp7", "wp3")):
        return POLICY_INBOUND_ONLY

    return POLICY_INBOUND_ONLY


def assert_shopify_outbound_allowed(env, method: str, path: str = "", data: Any = None) -> None:
    """Raise ShopifyOutboundMutationBlocked before any outbound HTTP transmission."""
    if not is_outbound_shopify_http_call(method, path=path, data=data):
        return
    policy = resolve_outbound_policy(env=env)
    if policy == POLICY_FULL:
        return
    dbname = getattr(getattr(env, "cr", None), "dbname", None) or "unknown"
    raise ShopifyOutboundMutationBlocked(
        _(
            "Shopify outbound API mutation blocked (policy=%(policy)s, database=%(db)s, "
            "method=%(method)s, path=%(path)s). Training allows inbound webhooks and "
            "read-only Admin API calls only."
        )
        % {
            "policy": policy,
            "db": dbname,
            "method": (method or "").upper(),
            "path": path or "/",
        }
    )
