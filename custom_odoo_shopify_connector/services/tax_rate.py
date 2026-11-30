# -*- coding: utf-8 -*-
"""Pure helper: Shopify tax_lines rate fractions -> Odoo percent (no Odoo imports)."""

# account.tax.amount is stored with 4 decimal digits.
TAX_AMOUNT_DIGITS = 4


def shopify_rate_percent(tax_lines):
    """Sum Shopify rate fractions as a percent rounded to account.tax precision.

    0.14 * 100 == 14.000000000000002 in binary floats; without rounding an
    exact amount = search never matches the stored 14.0 tax.
    """
    total = 0.0
    for tax in tax_lines or []:
        try:
            total += float((tax or {}).get("rate") or 0.0) * 100.0
        except (TypeError, ValueError):
            continue
    return round(total, TAX_AMOUNT_DIGITS)
