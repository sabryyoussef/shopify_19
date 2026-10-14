# -*- coding: utf-8 -*-
"""Pure helpers guarding ``shopify_product_queue_line_open_uniq``.

The partial unique index (created by migration 19.0.1.9.2) allows at most one
*open* (pending/processing) product queue line per (store_id,
shopify_product_id). These helpers carry no Odoo imports so they can be unit
tested in plain Python.
"""

OPEN_LINE_UNIQUE_INDEX = "shopify_product_queue_line_open_uniq"
OPEN_STATES = ("pending", "processing")


def is_open_line_conflict(error):
    """True only for a unique violation raised by the open-line index.

    Any other database error (other constraints, NOT NULL, FK...) returns
    False so callers re-raise it instead of silently skipping.
    """
    if getattr(error, "pgcode", None) != "23505":  # unique_violation
        return False
    diag = getattr(error, "diag", None)
    return getattr(diag, "constraint_name", None) == OPEN_LINE_UNIQUE_INDEX


def plan_reopen(candidates, outside_open):
    """Decide which lines may be (re)set to pending without breaking the index.

    ``candidates``: iterable of ``(line_id, store_id, shopify_product_id, state)``
    for the lines an action wants to reopen.
    ``outside_open``: ``{(store_id, shopify_product_id): open_line_id}`` for open
    lines that are *not* among the candidates.

    Rule (same as migration 19.0.1.9.2): per key keep exactly one open line.
    An open line outside the batch wins (it is already queued); otherwise a
    candidate that is already open wins (processing over pending), otherwise
    the highest id. Lines without a store or product id are never blocked
    (the index ignores NULL store ids).

    Returns ``(reopen_ids, skipped)`` where ``skipped`` is a sorted list of
    ``(line_id, state, survivor_id)``.
    """
    rank = {"processing": 2, "pending": 1}
    reopen, skipped, groups = [], [], {}
    for line_id, store_id, product_id, state in candidates:
        if not store_id or not product_id:
            reopen.append(line_id)
            continue
        groups.setdefault((store_id, product_id), []).append((line_id, state))
    for key in sorted(groups, key=lambda k: (k[0], str(k[1]))):
        members = groups[key]
        survivor = outside_open.get(key)
        if survivor is None:
            survivor = max(members, key=lambda m: (rank.get(m[1], 0), m[0]))[0]
            reopen.append(survivor)
        for line_id, state in members:
            if line_id != survivor:
                skipped.append((line_id, state, survivor))
    return sorted(reopen), sorted(skipped)
