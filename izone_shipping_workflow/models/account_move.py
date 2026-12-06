# -*- coding: utf-8 -*-
from odoo import fields, models


class AccountMove(models.Model):
    _inherit = "account.move"

    izone_return_order_id = fields.Many2one(
        "izone.return.order",
        string="Post-delivery Return",
        index=True,
        copy=False,
        ondelete="set null",
    )
