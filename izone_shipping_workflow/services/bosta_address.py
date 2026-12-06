# -*- coding: utf-8 -*-
"""Bosta dropOffAddress per docs.bosta.co (city name + documented district variants)."""

import re

from .bosta_outbound_contract import (
    BostaPayloadValidationError,
    DROP_OFF_FIRST_LINE_MAX_LEN,
    DROP_OFF_FIRST_LINE_MIN_LEN,
)

_CITY_CODE_PATTERN = re.compile(r"^[A-Z]{2,3}-\d{1,3}$", re.IGNORECASE)


def _city_name(partner):
    if getattr(partner, "bosta_city", None):
        return str(partner.bosta_city).strip()
    return ""


def _city_id(partner):
    if getattr(partner, "bosta_city_id", None):
        return str(partner.bosta_city_id).strip()
    return ""


def _district_id(partner):
    if getattr(partner, "bosta_district_id", None):
        return str(partner.bosta_district_id).strip()
    return ""


def _district_name(partner):
    if getattr(partner, "bosta_district", None):
        return str(partner.bosta_district).strip()
    return ""


def _first_line(partner):
    if partner.street and str(partner.street).strip():
        return str(partner.street).strip()
    return ""


def _reject_city_code(value):
    if value and _CITY_CODE_PATTERN.match(value):
        raise BostaPayloadValidationError(
            "Bosta dropOffAddress.city must be the documented city name, not a city code such as %s."
            % value
        )


def validate_first_line(first_line):
    text = (first_line or "").strip()
    if len(text) <= DROP_OFF_FIRST_LINE_MIN_LEN:
        raise BostaPayloadValidationError(
            "Bosta dropOffAddress.firstLine must be longer than %s characters."
            % DROP_OFF_FIRST_LINE_MIN_LEN
        )
    if len(text) > DROP_OFF_FIRST_LINE_MAX_LEN:
        raise BostaPayloadValidationError(
            "Bosta dropOffAddress.firstLine must be at most %s characters."
            % DROP_OFF_FIRST_LINE_MAX_LEN
        )
    return text


def build_drop_off_address(partner):
    """
    Documented alternatives only:
    - city (name) + districtId + firstLine
    - city (name) + cityId + districtName + firstLine
    """
    missing = []
    city = _city_name(partner)
    city_id = _city_id(partner)
    district_id = _district_id(partner)
    district_name = _district_name(partner)
    try:
        first_line = validate_first_line(_first_line(partner))
    except BostaPayloadValidationError:
        missing.append(
            "firstLine (partner.street, length > %s, max %s)"
            % (DROP_OFF_FIRST_LINE_MIN_LEN, DROP_OFF_FIRST_LINE_MAX_LEN)
        )
        first_line = ""
    if not city:
        missing.append("city (partner.bosta_city — documented city name)")
    else:
        try:
            _reject_city_code(city)
        except BostaPayloadValidationError:
            missing.append("city must be a name, not a Bosta city code")
    mode = None
    if district_id and not city_id and not district_name:
        mode = "city_district_id"
    elif city_id and district_name and not district_id:
        mode = "city_city_id_district_name"
    elif not missing:
        missing.append(
            "either districtId (partner.bosta_district_id) "
            "or cityId+districtName (partner.bosta_city_id + partner.bosta_district)"
        )
    if missing:
        raise BostaPayloadValidationError(
            "Bosta dropOffAddress is incomplete: %s" % ", ".join(missing)
        )
    address = {"city": city, "firstLine": first_line}
    if mode == "city_district_id":
        address["districtId"] = district_id
    else:
        address["cityId"] = city_id
        address["districtName"] = district_name
    return address


def build_receiver(partner):
    name = (partner.name or "").strip()
    if not name:
        raise BostaPayloadValidationError("Bosta receiver name is required.")
    phone = (partner.phone or partner.mobile or "").strip()
    if not phone:
        raise BostaPayloadValidationError("Bosta receiver phone is required.")
    parts = name.split(None, 1)
    return {
        "firstName": parts[0],
        "lastName": parts[1] if len(parts) > 1 else "-",
        "phone": phone,
    }


def build_goods_specs(order_name, item_count):
    if not order_name:
        raise BostaPayloadValidationError("Bosta package description is required.")
    count = int(item_count or 0)
    if count <= 0:
        raise BostaPayloadValidationError("Bosta package itemsCount must be positive.")
    return {
        "packageType": "Small",
        "packageDetails": {
            "description": order_name,
            "itemsCount": count,
        },
    }
