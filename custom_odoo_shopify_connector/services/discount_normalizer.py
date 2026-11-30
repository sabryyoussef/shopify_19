"""Pure Shopify discount normalization (Phase A).

Produces a DiscountPlan used by create/update paths. Does not write to the DB.
Does not apply Odoo Loyalty rewards (anti double-discount).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

from odoo.tools import float_round


def _f(val, default=0.0):
    try:
        if val in (None, ""):
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def _money_set_amount(amount_set, which="shop_money"):
    if not isinstance(amount_set, dict):
        return None, None
    bucket = amount_set.get(which) or {}
    if not isinstance(bucket, dict):
        return None, None
    return _f(bucket.get("amount"), None), bucket.get("currency_code")


def _sanitize_app_raw(app):
    """Drop obviously sensitive nested keys if present."""
    if not isinstance(app, dict):
        return {}
    skip = {"customer", "email", "phone", "billing_address", "shipping_address"}
    return {k: v for k, v in app.items() if k not in skip}


@dataclass
class DiscountApplicationPlan:
    application_index: int
    application_type: str
    target_type: str = ""
    target_selection: str = ""
    allocation_method: str = ""
    value_type: str = ""
    value: float = 0.0
    code: str = ""
    title: str = ""
    description: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DiscountAllocationPlan:
    application_index: int
    shopify_line_item_id: str = ""
    target_kind: str = "product_line"  # product_line | shipping
    shipping_line_key: str = ""
    amount: float = 0.0
    amount_presentment: Optional[float] = None
    currency_code: str = ""
    presentment_currency_code: str = ""
    raw: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DiscountPlan:
    applications: List[DiscountApplicationPlan] = field(default_factory=list)
    allocations: List[DiscountAllocationPlan] = field(default_factory=list)
    # line_item_id -> absolute discount amount (product lines)
    line_amounts: Dict[str, float] = field(default_factory=dict)
    # mutated shallow copies of line items with _odoo_order_discount_share set when needed
    line_items: List[Dict[str, Any]] = field(default_factory=list)
    codes: List[str] = field(default_factory=list)
    source_tags: List[str] = field(default_factory=list)
    order_total_discounts: float = 0.0
    shipping_discount_amount: float = 0.0
    used_order_level_fallback: bool = False
    unallocated_discount: float = 0.0

    def source_string(self):
        return ",".join(sorted(self.source_tags)) if self.source_tags else False

    def codes_string(self):
        return ", ".join(self.codes) if self.codes else False

    def amount_for_line(self, item):
        """Absolute product discount for a line item dict (after normalize)."""
        if item.get("_odoo_order_discount_share") is not None:
            return max(_f(item.get("_odoo_order_discount_share")), 0.0)
        lid = str(item.get("id") or "")
        if lid and lid in self.line_amounts:
            return max(self.line_amounts[lid], 0.0)
        # fallback compute from item
        return _line_raw_amount(item)

    def discount_pct_for_line(self, item):
        qty = _f(item.get("quantity"))
        price = _f(item.get("price"))
        amount = self.amount_for_line(item)
        if not qty or not price or not amount:
            return 0.0
        line_total = qty * price
        if not line_total:
            return 0.0
        pct = (amount / line_total) * 100.0
        return 100.0 if pct > 100.0 else pct


def _line_raw_amount(item):
    allocs = item.get("discount_allocations") or []
    if allocs:
        total = 0.0
        for alloc in allocs:
            total += _f(alloc.get("amount"))
        return max(total, 0.0)
    return max(_f(item.get("total_discount")), 0.0)


def _classify_application_type(app):
    app_type = (app.get("type") or "").strip().lower()
    code = (app.get("code") or "").strip()
    if app_type == "discount_code" or code:
        return "discount_code"
    if app_type in ("automatic", "manual", "script"):
        return app_type
    if app_type:
        return app_type
    return "unknown"


def _source_tag_for_type(application_type, code=""):
    if application_type == "discount_code" or code:
        return "coupon"
    if application_type == "automatic":
        return "automatic"
    if application_type == "manual":
        return "manual"
    if application_type == "script":
        return "script"
    return "unknown"


class DiscountNormalizer:
    """Build a DiscountPlan from a Shopify order payload."""

    def normalize(self, payload):
        payload = payload or {}
        plan = DiscountPlan()
        plan.order_total_discounts = _f(payload.get("total_discounts"))

        apps = payload.get("discount_applications") or []
        for idx, app in enumerate(apps):
            app = app or {}
            atype = _classify_application_type(app)
            code = (app.get("code") or "").strip()
            title = (app.get("title") or "").strip()
            plan.applications.append(
                DiscountApplicationPlan(
                    application_index=idx,
                    application_type=atype,
                    target_type=(app.get("target_type") or "").strip(),
                    target_selection=(app.get("target_selection") or "").strip(),
                    allocation_method=(app.get("allocation_method") or "").strip(),
                    value_type=(app.get("value_type") or "").strip(),
                    value=_f(app.get("value")),
                    code=code,
                    title=title,
                    description=(app.get("description") or "").strip(),
                    raw=_sanitize_app_raw(app),
                )
            )
            tag = _source_tag_for_type(atype, code)
            if tag:
                plan.source_tags.append(tag)
            if code and code not in plan.codes:
                plan.codes.append(code)

        for dc in payload.get("discount_codes") or []:
            if isinstance(dc, dict):
                code = (dc.get("code") or "").strip()
            else:
                code = str(dc or "").strip()
            if code and code not in plan.codes:
                plan.codes.append(code)
            if code and "coupon" not in plan.source_tags:
                plan.source_tags.append("coupon")

        # Deduplicate source tags while preserving meaning
        plan.source_tags = sorted(set(plan.source_tags))

        taxes_included = bool(payload.get("taxes_included"))
        items = [dict(item or {}) for item in (payload.get("line_items") or [])]
        for item in items:
            item["_shopify_taxes_included"] = taxes_included

        any_line_discount = any(
            (item.get("discount_allocations") or [])
            or _f(item.get("total_discount")) > 0.0
            for item in items
        )

        # Shipping discounts first (never folded into product line amounts)
        ship_total = 0.0
        for s_idx, ship in enumerate(payload.get("shipping_lines") or []):
            ship = ship or {}
            price = _f(ship.get("price"))
            discounted = ship.get("discounted_price")
            if discounted in (None, ""):
                discounted_f = price
            else:
                discounted_f = _f(discounted)
            line_ship_disc = max(price - discounted_f, 0.0)
            allocs = ship.get("discount_allocations") or []
            key = str(ship.get("id") or "ship-%s" % s_idx)
            if allocs:
                for alloc in allocs:
                    alloc = alloc or {}
                    shop_amt, shop_cur = _money_set_amount(alloc.get("amount_set"), "shop_money")
                    pres_amt, pres_cur = _money_set_amount(alloc.get("amount_set"), "presentment_money")
                    amount_val = shop_amt if shop_amt is not None else _f(alloc.get("amount"))
                    try:
                        app_index = int(alloc.get("discount_application_index"))
                    except (TypeError, ValueError):
                        app_index = 0
                    plan.allocations.append(
                        DiscountAllocationPlan(
                            application_index=app_index,
                            target_kind="shipping",
                            shipping_line_key=key,
                            amount=max(amount_val or 0.0, 0.0),
                            amount_presentment=pres_amt,
                            currency_code=shop_cur or "",
                            presentment_currency_code=pres_cur or "",
                            raw={
                                k: alloc.get(k)
                                for k in ("amount", "amount_set", "discount_application_index")
                                if k in alloc
                            },
                        )
                    )
                    ship_total += max(amount_val or 0.0, 0.0)
            elif line_ship_disc > 0.0:
                ship_total += line_ship_disc
                plan.allocations.append(
                    DiscountAllocationPlan(
                        application_index=-1,
                        target_kind="shipping",
                        shipping_line_key=key,
                        amount=line_ship_disc,
                        raw={"derived_from_discounted_price": True},
                    )
                )
        plan.shipping_discount_amount = float_round(ship_total, 2)

        product_alloc_sum = 0.0
        if any_line_discount:
            for item in items:
                lid = str(item.get("id") or "")
                amount = _line_raw_amount(item)
                if lid:
                    plan.line_amounts[lid] = amount
                product_alloc_sum += amount
                for alloc in item.get("discount_allocations") or []:
                    alloc = alloc or {}
                    shop_amt, shop_cur = _money_set_amount(alloc.get("amount_set"), "shop_money")
                    pres_amt, pres_cur = _money_set_amount(alloc.get("amount_set"), "presentment_money")
                    amount_val = shop_amt if shop_amt is not None else _f(alloc.get("amount"))
                    try:
                        app_index = int(alloc.get("discount_application_index"))
                    except (TypeError, ValueError):
                        app_index = 0
                    plan.allocations.append(
                        DiscountAllocationPlan(
                            application_index=app_index,
                            shopify_line_item_id=lid,
                            target_kind="product_line",
                            amount=max(amount_val or 0.0, 0.0),
                            amount_presentment=pres_amt,
                            currency_code=shop_cur or "",
                            presentment_currency_code=pres_cur or "",
                            raw={
                                k: alloc.get(k)
                                for k in (
                                    "amount",
                                    "amount_set",
                                    "discount_application_index",
                                )
                                if k in alloc
                            },
                        )
                    )
        else:
            # Order-level product fallback only for the portion NOT explained by shipping.
            remaining = float_round(
                max(plan.order_total_discounts - plan.shipping_discount_amount, 0.0), 2
            )
            if remaining > 0.0 and items:
                plan.used_order_level_fallback = True
                line_totals = []
                for item in items:
                    qty = _f(item.get("quantity"))
                    price = _f(item.get("price"))
                    line_totals.append(max(qty * price, 0.0))
                base = sum(line_totals)
                if base:
                    allocated = 0.0
                    # Remainder to the last valued line, never a zero-priced gift line.
                    last_idx = max(i for i, total in enumerate(line_totals) if total > 0)
                    for idx, item in enumerate(items):
                        if not line_totals[idx]:
                            share = 0.0
                        elif idx == last_idx:
                            share = float_round(remaining - allocated, 2)
                        else:
                            share = float_round(remaining * (line_totals[idx] / base), 2)
                            allocated += share
                        share = max(share, 0.0)
                        item["_odoo_order_discount_share"] = share
                        lid = str(item.get("id") or "")
                        if lid:
                            plan.line_amounts[lid] = share
                        plan.allocations.append(
                            DiscountAllocationPlan(
                                application_index=0 if plan.applications else -1,
                                shopify_line_item_id=lid,
                                target_kind="product_line",
                                amount=share,
                                raw={"synthetic_order_level_share": True},
                            )
                        )
                    product_alloc_sum = remaining

        # Diagnostic: header total vs product+shipping
        if plan.order_total_discounts > 0.0:
            explained = float_round(product_alloc_sum + plan.shipping_discount_amount, 2)
            rem = float_round(plan.order_total_discounts - explained, 2)
            if rem > 0.01:
                plan.unallocated_discount = rem

        # Fallback source tags when discounts exist but applications missing
        if not plan.source_tags:
            if product_alloc_sum > 0.0 or plan.order_total_discounts > 0.0 or plan.shipping_discount_amount > 0.0:
                plan.source_tags = ["unknown"]

        plan.line_items = items
        return plan
