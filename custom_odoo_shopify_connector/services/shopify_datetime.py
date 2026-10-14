from datetime import timezone

from dateutil import parser as dtparser


def parse_shopify_datetime(value):
    """Return a Shopify timestamp as an Odoo-compatible naive UTC datetime."""
    if not value:
        return None
    try:
        parsed = dtparser.parse(str(value))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is not None:
        parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def payload_created_at(payload):
    """Return ``payload.created_at`` normalized to naive UTC, or ``None``."""
    return parse_shopify_datetime((payload or {}).get("created_at"))
