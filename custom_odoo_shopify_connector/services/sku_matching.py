# -*- coding: utf-8 -*-
"""Pure helpers for Shopify SKU matching (no Odoo imports)."""


def normalize_sku(value):
    """Return a stripped SKU string, or False when blank/missing."""
    if value is None or value is False:
        return False
    sku = str(value).strip()
    return sku or False


def unique_template_id(template_ids):
    """Return the single template id shared by all SKU candidates.

    Returns False when there are no candidates or when the SKU is held by
    variants of more than one template (ambiguous: never guess).
    """
    ids = {tid for tid in (template_ids or []) if tid}
    return ids.pop() if len(ids) == 1 else False


def is_ambiguous(template_ids):
    """True when SKU candidates span more than one template (must fail closed)."""
    return len({tid for tid in (template_ids or []) if tid}) > 1


def only_archived(active_flags):
    """True when SKU candidates exist and every one is archived.

    Such a match must not be reactivated nor duplicated by a product import;
    the line goes to review (archived_product_sku).
    """
    flags = list(active_flags or [])
    return bool(flags) and not any(flags)
