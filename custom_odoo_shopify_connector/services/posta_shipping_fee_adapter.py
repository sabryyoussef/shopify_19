# -*- coding: utf-8 -*-
"""Route Posta fee settlement ingest to MOCK or live Bosta adapter."""

MOCK_ICP = "izone.posta_shipping_fee.use_mock_adapter"


def use_mock_adapter(env):
    return (
        env["ir.config_parameter"]
        .sudo()
        .get_param(MOCK_ICP, "True")
        .lower()
        in ("1", "true", "yes")
    )


def get_settlement_batch(env, settlement_key):
  if use_mock_adapter(env):
      from .posta_shipping_fee_mock_adapter import get_settlement_batch as mock_get

      return mock_get(settlement_key)
  raise NotImplementedError("Live settlement by fixture key requires ingest_live_cash_cycle")


def ingest_settlement_payload(env, payload):
    """Shared entry used by mock and live ingest (creates ``shopify.posta.shipping.fee.batch``)."""
    Batch = env["shopify.posta.shipping.fee.batch"].sudo()
    return Batch._ingest_settlement_payload(payload)