# -*- coding: utf-8 -*-
from odoo import fields, models


class StockPicking(models.Model):
    _inherit = "stock.picking"

    izone_transit_handover = fields.Boolean(
        string="iZone transit handover leg",
        help="Outgoing picking validated to Courier/Transit instead of customer.",
    )
    izone_customer_leg = fields.Boolean(string="iZone customer delivery leg")
    izone_return_leg = fields.Boolean(string="iZone return from transit leg")
    izone_return_pickup = fields.Boolean(
        string="Post-delivery return pickup",
        help="Customers to Return Transit. Not an outbound Courier/Transit move.",
    )
    izone_return_receipt = fields.Boolean(
        string="Post-delivery warehouse receipt",
        help="Return Transit to WH/Stock or WH/Returns/Damaged for the confirmed quantity.",
    )
    izone_return_damaged = fields.Boolean(
        string="Post-delivery damaged receipt",
        help="Return Transit to WH/Returns/Damaged. Not available stock.",
    )


class StockMove(models.Model):
    _inherit = "stock.move"

    izone_post_delivery_receipt = fields.Boolean(
        string="Post-delivery receipt",
        copy=False,
        help=(
            "Done warehouse-receipt quantity. Sale delivered quantity subtracts "
            "these moves only, not the earlier customer pickup."
        ),
    )
    izone_return_damaged = fields.Boolean(
        string="Damaged return receipt",
        copy=False,
        help="This receipt entered WH/Returns/Damaged, not sellable stock.",
    )
