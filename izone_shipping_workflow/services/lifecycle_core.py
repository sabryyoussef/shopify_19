# -*- coding: utf-8 -*-
"""Pure lifecycle normalization (no Odoo imports)."""

STATE_DRAFT = "draft"
STATE_READY = "ready_to_ship"
STATE_READY_BOSTA_PICKUP = "ready_for_bosta_pickup"
STATE_HANDED = "handed_to_courier"
STATE_IN_TRANSIT = "in_transit"
STATE_OUT_FOR_DELIVERY = "out_for_delivery"
STATE_DELIVERY_ATTEMPTED = "delivery_attempted"
STATE_DELIVERED = "delivered_to_customer"
STATE_FAILED = "delivery_failed"
STATE_REFUSED = "refused"
STATE_UNREACHABLE = "unreachable"
STATE_RETURNING = "returning"
STATE_RETURNED = "returned_to_stock"
STATE_CANCELLED = "cancelled"

TERMINAL_RETURN = {STATE_RETURNED, STATE_CANCELLED, STATE_REFUSED}
TERMINAL_CUSTOMER = {STATE_DELIVERED}

_STATUS_MAP = {
    "draft": STATE_DRAFT,
    "ready": STATE_READY,
    "ready_to_ship": STATE_READY,
    "ready_for_bosta_pickup": STATE_READY_BOSTA_PICKUP,
    "ready_for_bosta": STATE_READY_BOSTA_PICKUP,
    "handed_to_courier": STATE_HANDED,
    # Carrier/Shopify "picked up" is informational only — not proof of WH handover.
    "picked_up": STATE_IN_TRANSIT,
    "in_transit": STATE_IN_TRANSIT,
    "out_for_delivery": STATE_OUT_FOR_DELIVERY,
    "delivery_attempted": STATE_DELIVERY_ATTEMPTED,
    "delivery_attempt": STATE_DELIVERY_ATTEMPTED,
    "attempted_delivery": STATE_DELIVERY_ATTEMPTED,
    "delivered": STATE_DELIVERED,
    "delivered_to_customer": STATE_DELIVERED,
    "failure": STATE_FAILED,
    "failed": STATE_FAILED,
    "failed_delivery": STATE_FAILED,
    "attempted": STATE_DELIVERY_ATTEMPTED,
    "failed_final": STATE_FAILED,
    "final_failure": STATE_FAILED,
    "refused": STATE_REFUSED,
    "customer_refused": STATE_REFUSED,
    "unreachable": STATE_UNREACHABLE,
    "returning": STATE_RETURNING,
    "returned": STATE_RETURNED,
    "rts": STATE_RETURNED,
    "return_to_shipper": STATE_RETURNED,
    "returned_to_stock": STATE_RETURNED,
    "cancelled": STATE_CANCELLED,
    "canceled": STATE_CANCELLED,
}

_PRIORITY = {
    STATE_RETURNED: 70,
    STATE_CANCELLED: 69,
    STATE_REFUSED: 68,
    STATE_DELIVERED: 60,
    STATE_UNREACHABLE: 55,
    STATE_RETURNING: 50,
    STATE_FAILED: 40,
    STATE_DELIVERY_ATTEMPTED: 35,
    STATE_OUT_FOR_DELIVERY: 30,
    STATE_IN_TRANSIT: 25,
    STATE_HANDED: 20,
    STATE_READY: 10,
    STATE_READY_BOSTA_PICKUP: 10,
    STATE_DRAFT: 0,
}


def normalize_status(raw):
    if raw is None:
        return None
    key = str(raw).strip().lower().replace(" ", "_").replace("-", "_")
    return _STATUS_MAP.get(key)


def pick_strongest(*statuses):
    best = None
    best_p = -1
    for raw in statuses:
        norm = normalize_status(raw) if raw not in _PRIORITY else raw
        if not norm:
            continue
        p = _PRIORITY.get(norm, 0)
        if p > best_p:
            best_p = p
            best = norm
    return best


def should_complete_customer_delivery(state):
    return state == STATE_DELIVERED


def should_return_to_stock(state):
    return state in TERMINAL_RETURN or state == STATE_RETURNING


def is_retryable_failure(state):
    return state == STATE_FAILED


def is_delivery_attempt(state):
    return state == STATE_DELIVERY_ATTEMPTED


def is_final_delivery_failure(state):
    return state == STATE_FAILED


def lifecycle_priority(state):
    state = normalize_status(state) or state
    return _PRIORITY.get(state, -1)


def transition_allowed(current_state, new_state, customer_delivered=False, returned_to_stock=False):
    """Monotonic lifecycle guard — blocks stock-moving regressions and illegal terminals."""
    new_state = normalize_status(new_state) or new_state
    current_state = normalize_status(current_state) or current_state
    if not new_state:
        return False, "unmapped"

    if returned_to_stock:
        if should_complete_customer_delivery(new_state):
            return False, "delivered_after_return_to_stock"
        if should_return_to_stock(new_state):
            return False, "already_returned_to_stock"
        new_p = lifecycle_priority(new_state)
        cur_p = lifecycle_priority(current_state)
        if new_p != cur_p:
            return False, "monotonic_after_return"

    if customer_delivered and should_return_to_stock(new_state):
        return False, "return_after_customer_delivery"

    new_p = lifecycle_priority(new_state)
    cur_p = lifecycle_priority(current_state)
    if new_p < cur_p:
        return False, "monotonic_regress"

    return True, "ok"
