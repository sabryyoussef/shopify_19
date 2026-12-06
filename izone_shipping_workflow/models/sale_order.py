# -*- coding: utf-8 -*-
from odoo import api, fields, models


class SaleOrder(models.Model):
    _inherit = "sale.order"

    izone_shipment_id = fields.Many2one("izone.shipment", compute="_compute_izone_shipment_id", string="Shipment")
    izone_return_ids = fields.One2many("izone.return.order", "sale_order_id", string="Post-delivery Returns")
    izone_return_count = fields.Integer(compute="_compute_izone_return_count")

    def _compute_izone_shipment_id(self):
        Shipment = self.env["izone.shipment"]
        by_order = {s.sale_order_id.id: s for s in Shipment.search([("sale_order_id", "in", self.ids)])}
        for order in self:
            order.izone_shipment_id = by_order.get(order.id)

    @api.depends("izone_return_ids")
    def _compute_izone_return_count(self):
        for order in self:
            order.izone_return_count = len(order.izone_return_ids)

    def action_view_izone_returns(self):
        self.ensure_one()
        action = self.env["ir.actions.act_window"]._for_xml_id(
            "izone_shipping_workflow.action_izone_return_order"
        )
        action["domain"] = [("sale_order_id", "=", self.id)]
        action["context"] = {"default_sale_order_id": self.id}
        if self.izone_return_count == 1:
            action["view_mode"] = "form"
            action["res_id"] = self.izone_return_ids.id
        return action

    def izone_customer_delivery_completed(self):
        self.ensure_one()
        Shipment = self.env["izone.shipment"]
        if not Shipment._use_transit_flow(order=self):
            pickings = self.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")
            return bool(pickings) and all(p.state == "done" for p in pickings)
        shipment = Shipment.search([("sale_order_id", "=", self.id)], limit=1)
        return bool(shipment and shipment.customer_delivered)
