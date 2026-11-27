# -*- coding: utf-8 -*-
"""Import authoritative Bosta settlement shipment membership."""
import json

from odoo import _, fields, models
from odoo.exceptions import UserError


class ShopifyPostaSettlementImportWizard(models.TransientModel):
    _name = "shopify.posta.settlement.import.wizard"
    _description = "Import verified Posta / Bosta settlement report"

    batch_id = fields.Many2one(
        "shopify.posta.shipping.fee.batch", required=True, ondelete="cascade"
    )
    report_json = fields.Text(
        required=True,
        help="JSON object with settlement_ref and shipments[] (shipment_ref, allocated_fee, …).",
    )

    def action_apply(self):
        self.ensure_one()
        try:
            payload = json.loads(self.report_json or "{}")
        except json.JSONDecodeError as err:
            raise UserError(_("Invalid JSON: %s") % err) from err
        if not isinstance(payload, dict):
            raise UserError(_("The report must be a JSON object."))
        self.batch_id.apply_verified_settlement_report(payload)
        return {"type": "ir.actions.act_window_close"}