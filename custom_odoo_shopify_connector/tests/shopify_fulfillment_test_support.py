# -*- coding: utf-8 -*-
"""Shared fixtures for Shopify fulfillment tests (go-live guard + timestamps)."""

GO_LIVE_CUTOFF = "2026-01-01T00:00:00Z"
FULFILLMENT_CREATED_AT = "2026-06-01T12:00:00Z"
GO_LIVE_CUTOFF_PARAM = "shopify.go_live_cutoff"


def set_go_live_cutoff(env, value=GO_LIVE_CUTOFF):
    env["ir.config_parameter"].sudo().set_param(GO_LIVE_CUTOFF_PARAM, value)


def configure_fulfillment_test_env(env, company):
    """Align disposable UAT with P4 fulfillment matrix (direct delivery, no transit)."""
    set_go_live_cutoff(env)
    env["ir.config_parameter"].sudo().set_param(
        "izone_shipping_workflow.use_transit", "False"
    )
    company.write(
        {
            "stock_confirmation_type": "sms",
            "stock_text_confirmation": True,
            "has_received_warning_stock_sms": False,
        }
    )


def stamp_fulfillment(fulfillment):
    row = dict(fulfillment or {})
    row.setdefault("created_at", FULFILLMENT_CREATED_AT)
    return row


def stamp_fulfillments(fulfillments):
    return [stamp_fulfillment(f) for f in (fulfillments or [])]
