# -*- coding: utf-8 -*-
"""Bosta delivery search parsing — preserve full result lists."""


def parse_search_deliveries_list(body):
    """Return every delivery dict from a search response (never truncate to first)."""
    if not isinstance(body, dict):
        return []
    if body.get("success") is False:
        return []
    data = body.get("data")
    if isinstance(data, list):
        return [item for item in data if isinstance(item, dict)]
    if isinstance(data, dict):
        nested = data.get("deliveries")
        if isinstance(nested, list):
            return [item for item in nested if isinstance(item, dict)]
        return [data]
    return []


def filter_by_business_reference(deliveries, business_reference):
    reference = (business_reference or "").strip()
    if not reference:
        return list(deliveries)
    matched = []
    for item in deliveries:
        ref = (item.get("businessReference") or item.get("business_reference") or "").strip()
        if ref == reference:
            matched.append(item)
    return matched
