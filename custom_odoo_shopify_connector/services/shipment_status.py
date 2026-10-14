# -*- coding: utf-8 -*-
"""Extract Shopify fulfillment shipment_status (carrier tracking), not fulfillment_status."""

from __future__ import annotations

# Shopify Admin REST Fulfillment.shipment_status values:
# https://shopify.dev/docs/api/admin-rest/latest/resources/fulfillment
SHOPIFY_SHIPMENT_RANK = {
    "failure": 10,
    "attempted_delivery": 20,
    "confirmed": 30,
    "label_printed": 30,
    "label_purchased": 30,
    "ready_for_pickup": 35,
    "in_transit": 40,
    "out_for_delivery": 50,
    "delivered": 60,
}

# Normalized Odoo selection keys
NORMALIZE_MAP = {
    "confirmed": "confirmed",
    "label_printed": "ready",
    "label_purchased": "ready",
    "ready_for_pickup": "ready",
    "in_transit": "in_transit",
    "out_for_delivery": "out_for_delivery",
    "attempted_delivery": "attempted_delivery",
    "delivered": "delivered",
    "failure": "failed_delivery",
}


def normalize_shopify_shipment_status(raw):
    """Return (normalized_key, raw_lower) or (False, False)."""
    if raw is None:
        return False, False
    raw_s = str(raw).strip()
    if not raw_s:
        return False, False
    raw_l = raw_s.lower().replace(" ", "_").replace("-", "_")
    return NORMALIZE_MAP.get(raw_l, False), raw_l


def extract_shipment_status_from_payload(payload):
    """Pick the most advanced shipment_status from order.fulfillments[].

    Uses Shopify fulfillment ``shipment_status`` only. Never infers from
    Odoo picking state or order.fulfillment_status (fulfilled/partial/...).

    Returns dict with keys: shopify_shipment_status, shopify_shipment_status_raw,
    shopify_shipment_tracking_number (optional).
    """
    payload = payload or {}
    fulfillments = payload.get("fulfillments") or []
    if not isinstance(fulfillments, list):
        return {}

    best = None
    best_rank = -1
    best_tracking = False
    best_raw = False

    for ful in fulfillments:
        if not isinstance(ful, dict):
            continue
        # Prefer top-level shipment_status; fall back to latest event status if present.
        raw = ful.get("shipment_status")
        if not raw:
            events = ful.get("events") or ful.get("shipment_status_events") or []
            if isinstance(events, list) and events:
                # events may be newest-last or newest-first; take highest ranked among them
                for ev in events:
                    if isinstance(ev, dict):
                        cand = ev.get("status") or ev.get("shipment_status") or ev.get("message")
                        norm, raw_l = normalize_shopify_shipment_status(cand)
                        if norm and SHOPIFY_SHIPMENT_RANK.get(raw_l, 0) >= best_rank:
                            best_rank = SHOPIFY_SHIPMENT_RANK.get(raw_l, 0)
                            best = norm
                            best_raw = raw_l
                continue
        norm, raw_l = normalize_shopify_shipment_status(raw)
        if not norm:
            continue
        rank = SHOPIFY_SHIPMENT_RANK.get(raw_l, 0)
        if rank >= best_rank:
            best_rank = rank
            best = norm
            best_raw = raw_l
            tracking = ful.get("tracking_number") or False
            if isinstance(ful.get("tracking_numbers"), list) and ful["tracking_numbers"]:
                tracking = ful["tracking_numbers"][0]
            best_tracking = tracking or best_tracking

    if not best:
        return {}
    vals = {
        "shopify_shipment_status": best,
        "shopify_shipment_status_raw": best_raw,
    }
    if best_tracking:
        vals["shopify_shipment_tracking_number"] = str(best_tracking)
    return vals
