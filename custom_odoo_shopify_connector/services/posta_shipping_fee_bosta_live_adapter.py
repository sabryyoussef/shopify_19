# -*- coding: utf-8 -*-
"""Live Bosta → WP1060 settlement / fee shapes (read-only, no writes to Bosta)."""

import re

from . import izone_finance_core as core
from .posta_shipping_fee_batch_core import ALLOC_WEIGHTED

LIVE_ADAPTER_LABEL = "WP1060_LIVE_BOSTA_API_V2_READONLY"


def settlement_ref_from_cycle_label(label):
    """Stable settlement idempotency source from Bosta cash-cycle label."""
    slug = re.sub(r"[^a-z0-9]+", "-", (label or "").strip().lower()).strip("-")
    return "bosta-cash-cycle:%s" % (slug or "unknown")


def normalize_cash_cycle_row(row):
    label = (row.get("label") or "").strip()
    return {
        "settlement_ref": settlement_ref_from_cycle_label(label),
        "name": label,
        "carrier": "bosta",
        "total_bosta_fees": core.round_money(row.get("bostaFees")),
        "cash_collected": core.round_money(row.get("cashCollected")),
        "allocation_mode": ALLOC_WEIGHTED,
        "adapter": LIVE_ADAPTER_LABEL,
        "verified_production_contract": True,
        "source": "bosta_analytics_cash_cycles",
        "raw_cycle": {
            "label": label,
            "cashCollected": row.get("cashCollected"),
            "bostaFees": row.get("bostaFees"),
        },
    }


def normalize_delivery_row(delivery):
    """Map a Bosta delivery search row to WP1060 shipment allocation hints."""
    tracking = str(delivery.get("trackingNumber") or "").strip()
    cod = core.round_money(delivery.get("cod")) if delivery.get("cod") not in (None, "") else 0.0
    shopify = delivery.get("shopifyInfo") or {}
    order_ref = (
        shopify.get("orderNumber")
        or delivery.get("businessReference")
        or delivery.get("uniqueBusinessReference")
        or False
    )
    return {
        "shipment_ref": tracking,
        "order_ref": order_ref,
        "gross_collected": cod,
        "net_collected": core.round_money(cod) if cod else 0.0,
        "invoice_total": cod or 1.0,
        "raw_tracking": tracking,
    }


def build_settlement_batch_payload(cycle_row, deliveries, *, membership_verified=False):
    """Compose mock-compatible settlement batch dict for ``ingest_settlement_payload``."""
    batch = normalize_cash_cycle_row(cycle_row)
    shipments = []
    if membership_verified:
        for d in deliveries or []:
            norm = normalize_delivery_row(d)
            if norm.get("shipment_ref"):
                shipments.append(norm)
    batch["membership_verified"] = membership_verified
    batch["shipments"] = shipments
    if not membership_verified:
        batch["message"] = (
            "Bosta cash-cycle totals only; shipment membership must be verified manually or via import."
        )
    elif not shipments:
        batch["message"] = "No deliveries supplied for verified import."
    return batch


def list_cash_cycles(client, start_date, end_date):
    payload = client.get_cash_cycles(start_date, end_date)
    return ((payload.get("data") or {}).get("cashCycles")) or []