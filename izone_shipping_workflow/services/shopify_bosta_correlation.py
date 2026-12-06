# -*- coding: utf-8 -*-
"""
Company-scoped Shopify ↔ Bosta ↔ Odoo shipment correlation (no stock side effects).

Identifiers (verified against WP1/WP3 integration surfaces):
- Shopify order ID / fulfillment ID (connector + fulfillment hook)
- Bosta tracking number / delivery (shipment) ID (webhook + outbound mapping)
- Odoo sale.order ID (internal)
- Durable global_reconciliation_ref (WP3 outbox / businessReference)
- Business / order reference (client_order_ref, canonical #order# token)
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Iterable, Optional, Set

OUTCOME_MATCHED = "matched"
OUTCOME_NEEDS_REVIEW = "needs_review"

REASON_EXACT_TRACKING = "exact_tracking"
REASON_EXACT_DELIVERY_ID = "exact_delivery_id"
REASON_EXACT_GLOBAL_RECONCILIATION_REF = "exact_global_reconciliation_ref"
REASON_EXACT_BUSINESS_REFERENCE = "exact_business_reference"
REASON_EXACT_SHOPIFY_PAIR = "exact_shopify_order_and_fulfillment"
REASON_EXACT_SHOPIFY_ORDER = "exact_shopify_order"
REASON_EXACT_ODOO_SALE_ORDER = "exact_odoo_sale_order"
REASON_MISSING_IDENTIFIERS = "missing_identifiers"
REASON_CONFLICTING_IDENTIFIERS = "conflicting_identifiers"
REASON_MULTIPLE_CANDIDATES = "multiple_candidates"
REASON_CROSS_COMPANY_COLLISION = "cross_company_collision"
REASON_DUPLICATE_EVENT = "duplicate_event"
REASON_UNMATCHED = "unmatched_event"
REASON_TRACKING_CONFLICT = "tracking_conflict"

_WEAK_MATCH_REASONS = frozenset(
    {
        REASON_EXACT_SHOPIFY_ORDER,
        REASON_EXACT_ODOO_SALE_ORDER,
    }
)

_CANONICAL_REFERENCE = re.compile(r"#[^#\s]+#")


@dataclass(frozen=True)
class CarrierEventIdentity:
    company_id: int
    event_key: Optional[str] = None
    bosta_tracking_number: Optional[str] = None
    bosta_delivery_id: Optional[str] = None
    business_reference: Optional[str] = None
    global_reconciliation_ref: Optional[str] = None
    shopify_order_id: Optional[str] = None
    shopify_fulfillment_id: Optional[str] = None
    odoo_sale_order_id: Optional[int] = None


@dataclass(frozen=True)
class ShipmentCorrelationCandidate:
    company_id: int
    shipment_id: int
    sale_order_id: int
    shopify_order_id: Optional[str] = None
    shopify_fulfillment_id: Optional[str] = None
    global_reconciliation_ref: Optional[str] = None
    bosta_tracking_number: Optional[str] = None
    bosta_delivery_id: Optional[str] = None
    business_reference: Optional[str] = None
    order_name: Optional[str] = None
    client_order_ref: Optional[str] = None


@dataclass
class CorrelationResult:
    outcome: str
    reason: str
    shipment_id: Optional[int] = None
    sale_order_id: Optional[int] = None
    message: str = ""
    candidate_shipment_ids: tuple = field(default_factory=tuple)


def normalize_business_reference(value):
    if value in (None, False):
        return False
    text = str(value).strip()
    if not text:
        return False
    matches = _CANONICAL_REFERENCE.findall(text)
    if len(matches) != 1:
        return False
    return matches[0]


def _text(value):
    return (str(value).strip() if value not in (None, False) else "") or None


def _has_any_identifier(event: CarrierEventIdentity) -> bool:
    return bool(
        _text(event.bosta_tracking_number)
        or _text(event.bosta_delivery_id)
        or _text(event.business_reference)
        or _text(event.global_reconciliation_ref)
        or _text(event.shopify_order_id)
        or _text(event.shopify_fulfillment_id)
        or event.odoo_sale_order_id
    )


def _company_candidates(candidates: Iterable[ShipmentCorrelationCandidate], company_id: int):
    return [c for c in candidates if c.company_id == int(company_id)]


def _other_company_candidates(candidates: Iterable[ShipmentCorrelationCandidate], company_id: int):
    return [c for c in candidates if c.company_id != int(company_id)]


def _candidate_matches_business_reference(candidate: ShipmentCorrelationCandidate, canonical: str) -> bool:
    for value in (
        candidate.business_reference,
        candidate.order_name,
        candidate.client_order_ref,
    ):
        if not value:
            continue
        if str(value).strip() == canonical:
            return True
        if normalize_business_reference(value) == canonical:
            return True
    return False


def _match_tracking(event, pool):
    tracking = _text(event.bosta_tracking_number)
    if not tracking:
        return []
    return [c for c in pool if _text(c.bosta_tracking_number) == tracking]


def _match_delivery_id(event, pool):
    delivery_id = _text(event.bosta_delivery_id)
    if not delivery_id:
        return []
    return [c for c in pool if _text(c.bosta_delivery_id) == delivery_id]


def _match_global_ref(event, pool):
    ref = _text(event.global_reconciliation_ref) or _text(event.business_reference)
    if not ref:
        return []
    return [c for c in pool if _text(c.global_reconciliation_ref) == ref]


def _match_business_reference(event, pool):
    canonical = normalize_business_reference(event.business_reference)
    if not canonical:
        return []
    return [c for c in pool if _candidate_matches_business_reference(c, canonical)]


def _match_shopify_pair(event, pool):
    order_id = _text(event.shopify_order_id)
    fulfillment_id = _text(event.shopify_fulfillment_id)
    if not order_id or not fulfillment_id:
        return []
    return [
        c
        for c in pool
        if _text(c.shopify_order_id) == order_id and _text(c.shopify_fulfillment_id) == fulfillment_id
    ]


def _match_shopify_order(event, pool):
    order_id = _text(event.shopify_order_id)
    if not order_id:
        return []
    return [c for c in pool if _text(c.shopify_order_id) == order_id]


def _match_sale_order(event, pool):
    if not event.odoo_sale_order_id:
        return []
    return [c for c in pool if c.sale_order_id == int(event.odoo_sale_order_id)]


def _detect_cross_company_collision(event, candidates):
    others = _other_company_candidates(candidates, event.company_id)
    tracking = _text(event.bosta_tracking_number)
    delivery_id = _text(event.bosta_delivery_id)
    ref = _text(event.global_reconciliation_ref) or _text(event.business_reference)
    for candidate in others:
        if tracking and _text(candidate.bosta_tracking_number) == tracking:
            return True
        if delivery_id and _text(candidate.bosta_delivery_id) == delivery_id:
            return True
        if ref and _text(candidate.global_reconciliation_ref) == ref:
            return True
    return False


def _singleton_or_none(matches, reason):
    if len(matches) == 1:
        return CorrelationResult(
            outcome=OUTCOME_MATCHED,
            reason=reason,
            shipment_id=matches[0].shipment_id,
            sale_order_id=matches[0].sale_order_id,
            candidate_shipment_ids=(matches[0].shipment_id,),
        )
    if len(matches) > 1:
        ids = tuple(sorted({m.shipment_id for m in matches}))
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_MULTIPLE_CANDIDATES,
            message="Multiple shipment candidates for %s." % reason,
            candidate_shipment_ids=ids,
        )
    return None


def correlate_carrier_event(
    event: CarrierEventIdentity,
    candidates: Iterable[ShipmentCorrelationCandidate],
    processed_event_keys: Optional[Set[str]] = None,
    allow_weak_identifiers: bool = True,
) -> CorrelationResult:
    """
    Resolve a carrier event to at most one izone.shipment candidate.
    Fail closed: ambiguous or weak evidence → needs_review (no stock movement).
    """
    candidates = list(candidates)
    if event.event_key and processed_event_keys is not None and event.event_key in processed_event_keys:
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_DUPLICATE_EVENT,
            message="Duplicate carrier event key %s." % event.event_key,
        )

    if _detect_cross_company_collision(event, candidates):
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_CROSS_COMPANY_COLLISION,
            message="Identifier matches a shipment in another company.",
        )

    if not _has_any_identifier(event):
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_MISSING_IDENTIFIERS,
            message="Carrier event has no correlation identifiers.",
        )

    pool = _company_candidates(candidates, event.company_id)
    if not pool:
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_UNMATCHED,
            message="No shipment candidates in company.",
        )

    strategies = (
        (_match_tracking, REASON_EXACT_TRACKING),
        (_match_delivery_id, REASON_EXACT_DELIVERY_ID),
        (_match_global_ref, REASON_EXACT_GLOBAL_RECONCILIATION_REF),
        (_match_shopify_pair, REASON_EXACT_SHOPIFY_PAIR),
        (_match_business_reference, REASON_EXACT_BUSINESS_REFERENCE),
        (_match_shopify_order, REASON_EXACT_SHOPIFY_ORDER),
        (_match_sale_order, REASON_EXACT_ODOO_SALE_ORDER),
    )
    if not allow_weak_identifiers:
        strategies = tuple(s for s in strategies if s[1] not in _WEAK_MATCH_REASONS)

    positive = []
    for matcher, reason in strategies:
        matches = matcher(event, pool)
        if len(matches) > 1:
            return _singleton_or_none(matches, reason)
        if len(matches) == 1:
            positive.append((reason, matches[0]))

    if not positive:
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_UNMATCHED,
            message="No unique positive evidence for any shipment candidate.",
        )

    shipment_ids = {item[1].shipment_id for item in positive}
    if len(shipment_ids) > 1:
        return CorrelationResult(
            outcome=OUTCOME_NEEDS_REVIEW,
            reason=REASON_CONFLICTING_IDENTIFIERS,
            message="Identifiers point to different shipments.",
            candidate_shipment_ids=tuple(sorted(shipment_ids)),
        )

    reason, winner = positive[0]
    return CorrelationResult(
        outcome=OUTCOME_MATCHED,
        reason=reason,
        shipment_id=winner.shipment_id,
        sale_order_id=winner.sale_order_id,
        candidate_shipment_ids=(winner.shipment_id,),
    )


def carrier_event_from_bosta_payload(company_id, payload, event_key=None):
    """Extract correlation fields from a Bosta Send webhook payload."""
    payload = payload or {}
    tracking = (
        payload.get("trackingNumber")
        or payload.get("tracking_number")
        or (payload.get("trackingNumbers") or [None])[0]
    )
    delivery_id = payload.get("_id") or payload.get("id") or payload.get("deliveryId")
    business_reference = payload.get("businessReference") or payload.get("business_reference")
    return CarrierEventIdentity(
        company_id=int(company_id),
        event_key=event_key,
        bosta_tracking_number=_text(tracking),
        bosta_delivery_id=_text(delivery_id),
        business_reference=_text(business_reference),
        global_reconciliation_ref=_text(business_reference),
    )
