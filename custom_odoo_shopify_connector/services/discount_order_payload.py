"""Select a complete Shopify order payload from order-queue candidates.

Used by Phase A discount metadata backfill. Never invents monetary defaults,
never merges fulfillment/refund payloads into an order payload, and never
hardcodes specific order or queue IDs.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Tuple


# Queue job_type values that identify non-order resources.
NON_ORDER_JOB_TYPES = frozenset(
    {"fulfillment", "payment", "refund", "cancellation"}
)
# Queue job_type values that may carry a full order resource.
ORDER_JOB_TYPES = frozenset({"order", "create", "update"})

PAYLOAD_COMPLETE_ORDER = "complete_order"
PAYLOAD_PARTIAL_ORDER = "partial_order"
PAYLOAD_FULFILLMENT = "fulfillment"
PAYLOAD_REFUND = "refund"
PAYLOAD_TRANSACTION = "transaction_payment"
PAYLOAD_UNKNOWN = "unknown_or_malformed"


def _parse_payload(raw):
    if raw is None:
        return None
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode("utf-8", errors="replace")
    if isinstance(raw, str):
        raw = raw.strip()
        if not raw:
            return None
        try:
            data = json.loads(raw)
        except (TypeError, ValueError, json.JSONDecodeError):
            return None
        return data if isinstance(data, dict) else None
    return None


def _parse_shopify_dt(value):
    """Parse Shopify ISO-8601 timestamps; return naive UTC datetime or None."""
    if not value or not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    # Shopify uses e.g. 2024-01-02T03:04:05-05:00 or ...Z
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is not None:
        # Normalize to UTC naive for comparison
        offset = dt.utcoffset()
        if offset is not None:
            dt = (dt - offset).replace(tzinfo=None)
        else:
            dt = dt.replace(tzinfo=None)
    return dt


def _has_key(payload, key):
    return isinstance(payload, dict) and key in payload


def classify_payload_shape(payload, job_type=None):
    """Classify a payload dict (+ optional queue job_type) into a payload kind.

    Classification is deterministic and fail-closed toward unknown when shape
    is contradictory. job_type from the queue is authoritative when it clearly
    identifies a non-order resource.
    """
    jt = (job_type or "").strip().lower()
    if not isinstance(payload, dict) or not payload:
        return PAYLOAD_UNKNOWN

    if jt in NON_ORDER_JOB_TYPES:
        if jt == "fulfillment":
            return PAYLOAD_FULFILLMENT
        if jt == "refund":
            return PAYLOAD_REFUND
        if jt == "payment":
            return PAYLOAD_TRANSACTION
        # cancellation and other non-order: treat as unknown/non-order for backfill
        return PAYLOAD_UNKNOWN

    # Shape heuristics (also used when job_type is order/create/update/legacy)
    keys = set(payload.keys())

    # Standalone fulfillment resource: has order_id + tracking/status, no order totals
    fulfillment_markers = {
        "tracking_number",
        "tracking_numbers",
        "tracking_url",
        "tracking_urls",
        "shipment_status",
        "fulfillment_status",
    }
    if (
        "order_id" in keys
        and "line_items" in keys
        and "total_discounts" not in keys
        and "financial_status" not in keys
        and "discount_applications" not in keys
        and (fulfillment_markers & keys or payload.get("status") in ("success", "cancelled", "error", "failure"))
    ):
        return PAYLOAD_FULFILLMENT

    # Refund resource
    if "refund_line_items" in keys or (
        "order_id" in keys and "refunds" not in keys and "transactions" in keys and "total_discounts" not in keys
        and payload.get("restock") is not None
    ):
        return PAYLOAD_REFUND
    if jt == "refund" or (
        "order_id" in keys
        and "total_discounts" not in keys
        and ("refund_line_items" in keys or payload.get("kind") in ("refund", "suggested_refund"))
    ):
        return PAYLOAD_REFUND

    # Transaction / payment resource
    if (
        "order_id" in keys
        and "total_discounts" not in keys
        and (
            payload.get("kind") in ("sale", "capture", "authorization", "void", "refund")
            or ("gateway" in keys and "amount" in keys and "line_items" not in keys)
            or ("payment_id" in keys and "line_items" not in keys)
        )
    ):
        return PAYLOAD_TRANSACTION

    # Order-shaped?
    has_line_items = isinstance(payload.get("line_items"), list)
    has_total_discounts = _has_key(payload, "total_discounts")
    has_money_identity = (
        _has_key(payload, "currency")
        or _has_key(payload, "presentment_currency")
        or _has_key(payload, "total_price")
        or _has_key(payload, "current_total_price")
        or _has_key(payload, "subtotal_price")
        or _has_key(payload, "current_subtotal_price")
    )
    has_order_id = _has_key(payload, "id")

    if has_line_items and has_total_discounts and has_money_identity and has_order_id:
        return PAYLOAD_COMPLETE_ORDER
    if has_line_items and has_order_id and (
        has_total_discounts or has_money_identity or _has_key(payload, "discount_applications")
    ):
        return PAYLOAD_PARTIAL_ORDER
    if has_line_items and has_order_id:
        return PAYLOAD_PARTIAL_ORDER

    return PAYLOAD_UNKNOWN


@dataclass
class QueuePayloadCandidate:
    queue_id: int
    shopify_order_id: str
    job_type: str
    payload: Dict[str, Any]
    classification: str
    rejection_reason: Optional[str] = None
    shopify_updated_at: Optional[datetime] = None
    payload_order_id: Optional[str] = None


@dataclass
class PayloadSelectionResult:
    ok: bool
    payload: Optional[Dict[str, Any]] = None
    queue_id: Optional[int] = None
    classification: Optional[str] = None
    reason: str = ""
    candidates: List[QueuePayloadCandidate] = field(default_factory=list)
    selected: Optional[QueuePayloadCandidate] = None


def _expected_order_id(shopify_order_id):
    return str(shopify_order_id or "").strip()


def validate_complete_order_payload(
    payload,
    *,
    expected_shopify_order_id,
    expected_currency=None,
    expected_order_name=None,
    job_type=None,
):
    """Return (ok, reason) for a complete-order candidate."""
    jt = (job_type or "").strip().lower()
    if jt in NON_ORDER_JOB_TYPES:
        return False, "non_order_job_type:%s" % jt

    if not isinstance(payload, dict) or not payload:
        return False, "empty_or_invalid_payload"

    expected = _expected_order_id(expected_shopify_order_id)
    if not expected:
        return False, "missing_expected_shopify_order_id"

    payload_id = payload.get("id")
    if payload_id is None or str(payload_id).strip() == "":
        return False, "missing_payload_order_id"
    if str(payload_id).strip() != expected:
        return False, "order_id_mismatch:payload=%s expected=%s" % (payload_id, expected)

    line_items = payload.get("line_items")
    if "line_items" not in payload:
        return False, "missing_line_items"
    if not isinstance(line_items, list):
        return False, "line_items_not_list"
    if len(line_items) == 0:
        return False, "line_items_empty"

    if not _has_key(payload, "total_discounts"):
        return False, "missing_total_discounts"
    td = payload.get("total_discounts")
    if td is None:
        return False, "total_discounts_null"
    try:
        float(td)
    except (TypeError, ValueError):
        return False, "total_discounts_not_numeric"

    kind = classify_payload_shape(payload, job_type=jt)
    if kind != PAYLOAD_COMPLETE_ORDER:
        return False, "not_complete_order:%s" % kind

    money_ok = any(
        _has_key(payload, k)
        for k in (
            "total_price",
            "current_total_price",
            "subtotal_price",
            "current_subtotal_price",
            "total_price_set",
            "current_total_price_set",
        )
    )
    if not money_ok:
        return False, "missing_order_monetary_totals"

    if not (
        _has_key(payload, "currency")
        or _has_key(payload, "presentment_currency")
        or (isinstance(payload.get("total_price_set"), dict))
    ):
        return False, "missing_currency_identity"

    if expected_currency:
        payload_currency = (
            payload.get("currency")
            or payload.get("presentment_currency")
            or ""
        )
        if payload_currency and str(payload_currency).upper() != str(expected_currency).upper():
            return False, "currency_mismatch:payload=%s expected=%s" % (
                payload_currency,
                expected_currency,
            )

    if expected_order_name:
        pname = payload.get("name")
        if pname and str(pname).strip() and str(pname).strip() != str(expected_order_name).strip():
            a = str(pname).strip().lstrip("#")
            b = str(expected_order_name).strip().rstrip("#").lstrip("#")
            if a != b and not (a in b or b in a):
                return False, "order_name_mismatch:payload=%s expected=%s" % (pname, expected_order_name)

    return True, "ok"


def select_complete_order_payload(
    candidates: Sequence[dict],
    *,
    expected_shopify_order_id,
    expected_currency=None,
    expected_order_name=None,
) -> PayloadSelectionResult:
    """Select the newest valid complete order payload from queue candidate dicts.

    Each candidate dict must include:
      - queue_id (int)
      - job_type (str)
      - payload (dict or JSON str)
    Optional: shopify_order_id

    Fail closed when no valid complete order payload exists.
    """
    expected = _expected_order_id(expected_shopify_order_id)
    evaluated: List[QueuePayloadCandidate] = []
    valid: List[QueuePayloadCandidate] = []

    for raw in candidates or []:
        qid = int(raw.get("queue_id") or 0)
        jt = (raw.get("job_type") or "").strip().lower() or "order"
        payload = _parse_payload(raw.get("payload"))
        if payload is None:
            cand = QueuePayloadCandidate(
                queue_id=qid,
                shopify_order_id=expected,
                job_type=jt,
                payload={},
                classification=PAYLOAD_UNKNOWN,
                rejection_reason="unparseable_payload",
            )
            evaluated.append(cand)
            continue

        classification = classify_payload_shape(payload, job_type=jt)
        ok, reason = validate_complete_order_payload(
            payload,
            expected_shopify_order_id=expected,
            expected_currency=expected_currency,
            expected_order_name=expected_order_name,
            job_type=jt,
        )
        updated_at = _parse_shopify_dt(payload.get("updated_at"))
        cand = QueuePayloadCandidate(
            queue_id=qid,
            shopify_order_id=expected,
            job_type=jt,
            payload=payload,
            classification=classification,
            rejection_reason=None if ok else reason,
            shopify_updated_at=updated_at,
            payload_order_id=str(payload.get("id")) if payload.get("id") is not None else None,
        )
        evaluated.append(cand)
        if ok:
            valid.append(cand)

    if not valid:
        return PayloadSelectionResult(
            ok=False,
            reason="no_complete_order_payload",
            candidates=evaluated,
        )

    # Priority: newest Shopify updated_at, then highest queue_id
    def sort_key(c: QueuePayloadCandidate):
        # None updated_at sorts as oldest
        ts = c.shopify_updated_at or datetime.min
        return (ts, c.queue_id)

    valid_sorted = sorted(valid, key=sort_key, reverse=True)
    chosen = valid_sorted[0]

    # Ambiguity: multiple valids with identical updated_at AND identical queue_id (impossible)
    # or multiple valids with missing updated_at and we rely only on queue id — still deterministic.
    # Fail closed only when two valids share the exact same updated_at and queue_id (can't happen)
    # User asked: ambiguous candidates fail closed — interpret as conflicting complete payloads
    # that disagree on total_discounts / line count for the same updated_at.
    same_ts = [
        c
        for c in valid
        if c.shopify_updated_at == chosen.shopify_updated_at
        and c.queue_id != chosen.queue_id
    ]
    if chosen.shopify_updated_at is not None and same_ts:
        # Same Shopify updated_at from different queue rows: still deterministic via queue_id,
        # but flag content conflict as ambiguity if monetary fields disagree.
        conflicts = []
        for c in same_ts:
            if str(c.payload.get("total_discounts")) != str(chosen.payload.get("total_discounts")):
                conflicts.append(c.queue_id)
            elif len(c.payload.get("line_items") or []) != len(chosen.payload.get("line_items") or []):
                conflicts.append(c.queue_id)
        if conflicts:
            return PayloadSelectionResult(
                ok=False,
                reason="ambiguous_complete_payloads_same_updated_at_conflicting_money:chosen=%s conflicts=%s"
                % (chosen.queue_id, conflicts),
                candidates=evaluated,
            )

    return PayloadSelectionResult(
        ok=True,
        payload=chosen.payload,
        queue_id=chosen.queue_id,
        classification=PAYLOAD_COMPLETE_ORDER,
        reason="selected_complete_order",
        candidates=evaluated,
        selected=chosen,
    )


def load_queue_candidates_for_order(env, shopify_order_id, store_id=None):
    """Fetch all queue rows for a Shopify order id as candidate dicts."""
    Queue = env["shopify.order.queue"].sudo()
    domain = [("shopify_order_id", "=", str(shopify_order_id))]
    if store_id:
        domain.append(("store_id", "=", store_id))
    rows = Queue.search(domain, order="id desc")
    out = []
    for q in rows:
        out.append(
            {
                "queue_id": q.id,
                "job_type": q.job_type or "order",
                "payload": q.payload,
                "shopify_order_id": q.shopify_order_id,
            }
        )
    return out


def select_order_payload_for_sale_order(env, sale_order):
    """High-level helper: select complete order payload for a sale.order record."""
    if not sale_order or not sale_order.shopify_order_id:
        return PayloadSelectionResult(ok=False, reason="sale_order_missing_shopify_order_id")
    currency = None
    if sale_order.currency_id:
        currency = sale_order.currency_id.name
    # Prefer Shopify name if stored; fall back to SO name
    expected_name = getattr(sale_order, "client_order_ref", None) or sale_order.name
    candidates = load_queue_candidates_for_order(
        env,
        sale_order.shopify_order_id,
        store_id=sale_order.shopify_instance_id.id if sale_order.shopify_instance_id else None,
    )
    return select_complete_order_payload(
        candidates,
        expected_shopify_order_id=sale_order.shopify_order_id,
        expected_currency=currency,
        expected_order_name=None,  # name formats differ (#21870 vs 21870#); skip strict name by default
    )
