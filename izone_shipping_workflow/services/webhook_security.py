# -*- coding: utf-8 -*-
"""Webhook auth helpers (constant-time secret compare)."""

import hmac


def secrets_equal(expected, provided):
    expected = (expected or "").strip()
    provided = (provided or "").strip()
    if not expected or not provided:
        return False
    return hmac.compare_digest(expected.encode("utf-8"), provided.encode("utf-8"))


def parse_company_id(header_value):
    text = (header_value or "").strip()
    if not text or not text.isdigit():
        return None
    return int(text)


def outbound_webhook_secret_param(company_id):
    return "izone_shipping_workflow.bosta_outbound_webhook_secret.company_%s" % int(company_id)
