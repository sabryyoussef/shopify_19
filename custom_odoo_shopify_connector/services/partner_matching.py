# -*- coding: utf-8 -*-
"""Pure helpers for Shopify customer -> res.partner matching (no Odoo imports)."""


def email_match_value(email):
    """Return an =ilike pattern matching email case-insensitively and literally.

    Escapes LIKE wildcards so "a_b@x" never matches "axb@x". False if blank.
    """
    email = (email or "").strip()
    if not email:
        return False
    return email.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def normalize_eg_phone(value):
    """Canonical Egyptian phone for matching: ``+20`` + national number.

    Accepts +20 / 0020 / 20 / leading-0 forms with spaces, dashes, dots or
    brackets. Other international numbers keep their digits ("+<digits>").
    Returns "" when there are too few digits to be a phone number.
    """
    raw = str(value or "").strip()
    digits = "".join(ch for ch in raw if ch.isdigit())
    if len(digits) < 8:
        return ""
    if digits.startswith("0020"):
        digits = digits[4:]
    elif digits.startswith("20") and len(digits) in (11, 12):
        digits = digits[2:]
    elif digits.startswith("00"):
        return "+" + digits[2:]
    elif raw.startswith("+"):
        return "+" + digits
    if digits.startswith("0"):
        digits = digits[1:]
    if 8 <= len(digits) <= 10:
        return "+20" + digits
    return "+" + digits


def normalize_name(value):
    return " ".join(str(value or "").split()).casefold()


def phone_match_decision(candidates, name):
    """Decide a phone-based partner match. Never merges on phone alone.

    ``candidates``: list of ``(partner_id, partner_name)`` whose phone
    normalizes to the same number. Returns ``(action, partner_id)`` with
    action ``match`` (exactly one candidate with the same name), ``review``
    (several same-name candidates) or ``create`` (no same-name candidate).
    """
    wanted = normalize_name(name)
    same = sorted({pid for pid, pname in candidates or [] if wanted and normalize_name(pname) == wanted})
    if len(same) == 1:
        return "match", same[0]
    if len(same) > 1:
        return "review", None
    return "create", None
