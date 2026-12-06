# -*- coding: utf-8 -*-
from odoo import fields, models


class IzoneReturnLineRemediation(models.Model):
    _inherit = "izone.return.line"

    shopify_refund_line_id = fields.Char(index=True, copy=False)