# -*- coding: utf-8 -*-
"""Reusable Shopify Admin write isolation helpers (exact SKU / variant GID allowlists).

PetSpot-specific pricing / frozen-set logic must NOT live here.
"""

from __future__ import annotations

from typing import Iterable, Mapping, Optional, Sequence, Set


class ShopifyWriteAllowlistError(Exception):
    """Raised when an allowlisted Shopify write fails a safety check."""

    def __init__(self, code: str, message: str = ""):
        self.code = code
        super().__init__(f"{code}: {message}" if message else code)


_WILDCARD_CHARS = ("*", "?", "%")


def reject_empty_allowlist(entries: Sequence) -> None:
    if not entries:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            "empty Shopify write allowlist",
        )


def reject_wildcard_value(field_name: str, value: str) -> None:
    val = (value or "").strip()
    if not val:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            f"{field_name} is required",
        )
    if any(ch in val for ch in _WILDCARD_CHARS):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            f"wildcard not allowed in {field_name}: {val}",
        )


def normalize_variant_id(value: str) -> str:
    """Return numeric Shopify variant id; reject missing/invalid GIDs."""
    raw = (value or "").strip()
    reject_wildcard_value("shopify_variant_id", raw)
    digits = raw.replace("gid://shopify/ProductVariant/", "")
    if not digits or not digits.isdigit():
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            f"missing or invalid variant GID/id: {value!r}",
        )
    return digits


def assert_exact_sku_targets(
    approved_skus: Iterable[str],
    resolved_skus: Iterable[str],
) -> None:
    approved = {str(s).strip() for s in approved_skus if str(s).strip()}
    resolved = [str(s).strip() for s in resolved_skus if str(s).strip()]
    reject_empty_allowlist(list(approved))
    if any(any(ch in s for ch in _WILDCARD_CHARS) for s in approved | set(resolved)):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            "wildcard SKU rejected",
        )
    if len(resolved) != len(approved):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            f"resolved target count {len(resolved)} != allowlist count {len(approved)}",
        )
    if len(set(resolved)) != len(resolved):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_DUPLICATE_SKU_MAPPING",
            "duplicate SKU in resolved targets",
        )
    if set(resolved) != approved:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            "resolved SKU set differs from immutable allowlist",
        )


def assert_variant_gid_targets(
    approved_variant_ids: Iterable[str],
    resolved_variant_ids: Iterable[str],
) -> None:
    approved = {normalize_variant_id(v) for v in approved_variant_ids}
    resolved = [normalize_variant_id(v) for v in resolved_variant_ids]
    reject_empty_allowlist(list(approved))
    if len(resolved) != len(approved):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            f"resolved variant count {len(resolved)} != allowlist count {len(approved)}",
        )
    if len(set(resolved)) != len(resolved):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_DUPLICATE_SKU_MAPPING",
            "duplicate variant id in resolved targets",
        )
    if set(resolved) != approved:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            "resolved variant set differs from immutable allowlist",
        )


def assert_max_target_count(resolved_count: int, max_count: int) -> None:
    if resolved_count > max_count:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
            f"target expansion: {resolved_count} > max {max_count}",
        )


def assert_target_allowlisted(
    *,
    sku: Optional[str] = None,
    variant_id: Optional[str] = None,
    approved_skus: Optional[Iterable[str]] = None,
    approved_variant_ids: Optional[Iterable[str]] = None,
) -> None:
    """Reject any product/variant not explicitly present on the allowlist."""
    if sku is not None:
        approved = {str(s).strip() for s in (approved_skus or []) if str(s).strip()}
        reject_empty_allowlist(list(approved))
        reject_wildcard_value("sku", sku)
        if str(sku).strip() not in approved:
            raise ShopifyWriteAllowlistError(
                "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
                f"non-allowlisted SKU rejected: {sku}",
            )
    if variant_id is not None:
        approved_vids = {
            normalize_variant_id(v) for v in (approved_variant_ids or [])
        }
        reject_empty_allowlist(list(approved_vids))
        vid = normalize_variant_id(variant_id)
        if vid not in approved_vids:
            raise ShopifyWriteAllowlistError(
                "BLOCKED_UAT_ALLOWLIST_UNRESOLVED",
                f"non-allowlisted variant rejected: {variant_id}",
            )


def assert_store_identity(expected_shop: str, actual_shop: str) -> None:
    def _norm(v: str) -> str:
        return (
            (v or "")
            .strip()
            .lower()
            .replace("https://", "")
            .replace("http://", "")
            .rstrip("/")
        )

    exp = _norm(expected_shop)
    act = _norm(actual_shop)
    if not exp or not act or exp != act:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_SHOPIFY_STORE_IDENTITY_MISMATCH",
            f"expected={expected_shop!r} actual={actual_shop!r}",
        )


def verify_remote_inventory_state(
    after: dict, expect_policy: str = "deny", expect_qty: int = 0
) -> None:
    policy = (after.get("inventory_policy") or "").lower()
    qty = after.get("inventory_quantity")
    if policy != expect_policy.lower():
        raise ShopifyWriteAllowlistError(
            "BLOCKED_REMOTE_STATE_DRIFT",
            f"inventory_policy expected {expect_policy} got {policy}",
        )
    if int(qty or 0) != int(expect_qty):
        levels = after.get("inventory_levels") or []
        if levels and all(int(l.get("available") or 0) == int(expect_qty) for l in levels):
            return
        raise ShopifyWriteAllowlistError(
            "BLOCKED_REMOTE_STATE_DRIFT",
            f"qty expected {expect_qty} got {qty}",
        )


def require_before_state_for_rollback(before_state: Optional[Mapping]) -> Mapping:
    """Rollback helpers must receive captured before-state evidence."""
    if not before_state:
        raise ShopifyWriteAllowlistError(
            "BLOCKED_CONNECTOR_GUARD_FAILURE",
            "rollback requires captured before-state",
        )
    if not before_state.get("variant_id"):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_CONNECTOR_GUARD_FAILURE",
            "rollback before-state missing variant_id",
        )
    if not before_state.get("inventory_item_id"):
        raise ShopifyWriteAllowlistError(
            "BLOCKED_CONNECTOR_GUARD_FAILURE",
            "rollback before-state missing inventory_item_id",
        )
    return before_state


def dry_run_plan(
    *,
    approved_skus: Iterable[str],
    resolved_skus: Iterable[str],
    approved_variant_ids: Iterable[str],
    resolved_variant_ids: Iterable[str],
    intended_actions: Mapping[str, str],
) -> dict:
    """Validate targets and return a dry-run plan. Performs no remote mutation."""
    approved_sku_list = [str(s).strip() for s in approved_skus if str(s).strip()]
    resolved_sku_list = [str(s).strip() for s in resolved_skus if str(s).strip()]
    approved_vid_list = list(approved_variant_ids)
    resolved_vid_list = list(resolved_variant_ids)
    assert_exact_sku_targets(approved_sku_list, resolved_sku_list)
    assert_variant_gid_targets(approved_vid_list, resolved_vid_list)
    assert_max_target_count(len(resolved_sku_list), len(set(approved_sku_list)))
    return {
        "mode": "dry_run",
        "mutates_remote": False,
        "targets": [
            {
                "sku": sku,
                "variant_id": normalize_variant_id(vid),
                "intended_action": intended_actions.get(str(sku), "noop"),
            }
            for sku, vid in zip(resolved_sku_list, resolved_vid_list)
        ],
    }
