# -*- coding: utf-8 -*-
from odoo import fields, models


class ResConfigSettings(models.TransientModel):
    _inherit = "res.config.settings"

    izone_shipping_use_transit = fields.Boolean(
        string="Use courier/transit shipping workflow",
        config_parameter="izone_shipping_workflow.use_transit",
    )
    bosta_return_webhook_secret = fields.Char(
        string="Bosta return webhook secret",
        config_parameter="bosta.return_webhook_secret",
        groups="base.group_system",
    )
    bosta_api_key = fields.Char(
        string="Bosta API key",
        config_parameter="izone_shipping_workflow.bosta_api_key",
        groups="base.group_system",
    )
    bosta_api_base = fields.Char(
        string="Bosta API base URL",
        config_parameter="izone_shipping_workflow.bosta_api_base",
    )
    bosta_use_mock_client = fields.Boolean(
        string="Use mock Bosta API client",
        config_parameter="izone_shipping_workflow.bosta_use_mock_client",
    )
    bosta_outbound_create_enabled = fields.Boolean(
        string="Allow direct Bosta shipment creation from Odoo",
        config_parameter="izone_shipping_workflow.bosta_outbound_create_enabled",
        help="Leave disabled. Shopify creates Bosta deliveries; Odoo ingests status only.",
    )
    bosta_outbound_state_code_map = fields.Char(
        string="Bosta outbound state code map (JSON)",
        config_parameter="izone_shipping_workflow.bosta_outbound_state_code_map",
        help="Optional extension map. Verified Send codes from Bosta docs are always applied.",
    )
    bosta_outbound_webhook_secret = fields.Char(
        string="Bosta outbound webhook secret",
        config_parameter="izone_shipping_workflow.bosta_outbound_webhook_secret",
        groups="base.group_system",
    )
