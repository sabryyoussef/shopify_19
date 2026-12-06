# -*- coding: utf-8 -*-
from odoo import fields, models


class ResPartner(models.Model):
    _inherit = "res.partner"

    bosta_city = fields.Char(
        string="Bosta city name",
        help="Documented dropOffAddress.city (human-readable city name from Bosta cities API).",
    )
    bosta_city_id = fields.Char(
        string="Bosta city ID",
        help="dropOffAddress.cityId when using city + cityId + districtName.",
    )
    bosta_district = fields.Char(
        string="Bosta district name",
        help="dropOffAddress.districtName with bosta_city_id.",
    )
    bosta_district_id = fields.Char(
        string="Bosta district ID",
        help="dropOffAddress.districtId with bosta_city (name).",
    )
    bosta_city_code = fields.Char(
        string="Bosta city code (legacy)",
        help="Deprecated — not sent to Bosta; use bosta_city (name) per API contract.",
    )
    bosta_zone = fields.Char(
        string="Bosta zone (legacy)",
        help="Deprecated for outbound create.",
    )
