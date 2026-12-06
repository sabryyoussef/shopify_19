# -*- coding: utf-8 -*-
"""Bosta outbound contract (docs.bosta.co verified markers)."""

BOSTA_API_BASE_DEFAULT = "https://app.bosta.co/api/v2"

ENDPOINT_CREATE_DELIVERY = "/deliveries?apiVersion=1"
ENDPOINT_SEARCH_DELIVERIES = "/deliveries/search"
ENDPOINT_GET_DELIVERY_TRACKING = "/deliveries/{tracking}/tracking"
ENDPOINT_TERMINATE_DELIVERY = "/deliveries/business/{delivery_id}/terminate"

BOSTA_TYPE_SEND_CODE = 10
BOSTA_TYPE_CRP_CODE = 25

# docs.bosta.co create-delivery: firstLine must be meaningful street text.
DROP_OFF_FIRST_LINE_MIN_LEN = 5
DROP_OFF_FIRST_LINE_MAX_LEN = 250

OUTBOUND_SEND_TYPE_LABELS = frozenset(
    {
        "SEND",
        "DELIVERY",
        "FORWARD",
        "FXF_SEND",
    }
)

VERIFIED_SEND_STATE_CODE_MAP = {
    10: "ready_to_ship",
    11: "ready_to_ship",
    20: "ready_to_ship",
    21: "handed_to_courier",
    22: "handed_to_courier",
    24: "in_transit",
    30: "in_transit",
    41: "out_for_delivery",
    45: "delivered",
    47: "delivery_failed",
    48: "cancelled",
    49: "cancelled",
    100: "delivery_failed",
    101: "delivery_failed",
    105: "in_transit",
}

REQUIREMENT_10_STATUS = "UNVERIFIED"


class BostaPayloadValidationError(ValueError):
    """Raised when required commercial or address fields are missing."""


def payload_is_outbound_send(type_code, type_label):
    if type_code == BOSTA_TYPE_SEND_CODE:
        return True
    normalized = (type_label or "").strip().upper().replace(" ", "_").replace("-", "_")
    return normalized in OUTBOUND_SEND_TYPE_LABELS


def merge_status_code_map(config_json_map):
    if not config_json_map or not isinstance(config_json_map, dict):
        return {}
    out = {}
    for key, value in config_json_map.items():
        try:
            code = int(key)
        except (TypeError, ValueError):
            continue
        if value:
            out[code] = str(value).strip()
    return out


def combined_send_state_code_map(admin_map):
    merged = dict(merge_status_code_map(admin_map))
    for code, token in VERIFIED_SEND_STATE_CODE_MAP.items():
        merged[code] = token
    return merged


def parse_api_envelope(body):
    if not isinstance(body, dict):
        return {}
    if body.get("success") is False:
        return {}
    data = body.get("data")
    if isinstance(data, dict):
        return data
    if isinstance(data, list) and data:
        first = data[0]
        return first if isinstance(first, dict) else {}
    return body
