# -*- coding: utf-8 -*-
"""Pure helper: Shopify shipping line -> (gross, discount, net). No Odoo imports."""
from decimal import ROUND_HALF_UP, Decimal


def _money(value):
    try:
        if value in (None, "", False):
            return 0.0
        return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))
    except Exception:
        return 0.0


def _alloc_amount(alloc):
    alloc = alloc or {}
    amount_set = alloc.get("amount_set")
    if isinstance(amount_set, dict):
        shop = amount_set.get("shop_money") or {}
        if isinstance(shop, dict) and shop.get("amount") not in (None, ""):
            return _money(shop.get("amount"))
    return _money(alloc.get("amount"))


def shipping_amounts(ship):
    """Return ``(gross, discount, net)`` for one Shopify shipping line.

    gross = original ``price``. The discount is the larger of the summed
    ``discount_allocations`` and ``price - discounted_price``: the two describe
    the same discount, so taking the max never applies it twice. The discount
    never exceeds gross; net = gross - discount.
    """
    ship = ship or {}
    gross = _money(ship.get("price"))
    alloc_total = _money(sum(_alloc_amount(a) for a in (ship.get("discount_allocations") or [])))
    discounted = ship.get("discounted_price")
    by_price = 0.0 if discounted in (None, "") else _money(gross - _money(discounted))
    discount = min(max(alloc_total, by_price, 0.0), max(gross, 0.0))
    discount = _money(discount)
    return gross, discount, _money(gross - discount)
