# -*- coding: utf-8 -*-
"""Bosta Customer Return Pickup (type 25) create-delivery payload.

Contract (docs.bosta.co — Create Your First Delivery):
- ``type``: ``25`` (CRP)
- ``pickupAddress``: required — customer address for pickup
- ``businessLocationId``: optional — business return location (default in Bosta account)
- ``returnSpecs`` or ``specs``: package description / items count
- ``businessReference``: unique idempotency key per return refund
- ``receiver``: customer contact (documented on return examples)
"""

from . import bosta_address
from . import bosta_outbound_contract as contract


def _items_count(return_order):
    lines = return_order.line_ids
    total = sum(int(line.qty_requested or 0) for line in lines)
    return max(total, 1)


def build_return_specs(return_order):
    order = return_order.sale_order_id
    description = "%s / %s" % (order.name, return_order.name)
    return {
        "packageType": "Small",
        "packageDetails": {
            "description": description[:250],
            "itemsCount": _items_count(return_order),
        },
    }


def build_crp_create_payload(return_order, global_reconciliation_ref):
    """Build POST /deliveries body for CRP (type 25)."""
    order = return_order.sale_order_id
    partner = order.partner_shipping_id or order.partner_id
    payload = {
        "type": contract.BOSTA_TYPE_CRP_CODE,
        "deliveryType": contract.BOSTA_TYPE_CRP_CODE,
        "businessReference": global_reconciliation_ref,
        "pickupAddress": bosta_address.build_drop_off_address(partner),
        "receiver": bosta_address.build_receiver(partner),
        "returnSpecs": build_return_specs(return_order),
        "notes": "Shopify refund %s order %s" % (
            return_order.shopify_refund_id or "-",
            order.name,
        ),
    }
    location_id = (
        return_order.env["ir.config_parameter"]
        .sudo()
        .get_param("izone_shipping_workflow.bosta_business_location_id")
        or ""
    ).strip()
    if location_id:
        payload["businessLocationId"] = location_id
    outbound = return_order.env["izone.bosta.outbound.shipment"].search(
        [("sale_order_id", "=", order.id), ("tracking_number", "!=", False)],
        limit=1,
        order="id desc",
    )
    if outbound and outbound.tracking_number:
        payload["notes"] = "%s | outbound %s" % (payload["notes"], outbound.tracking_number)
    refund_token = (return_order.shopify_refund_id or "").strip()
    canonical = return_order.business_reference
    if canonical and refund_token:
        payload["notes"] = "%s | ref %s" % (payload["notes"], canonical)
    return payload