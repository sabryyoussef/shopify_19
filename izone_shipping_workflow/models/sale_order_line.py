# -*- coding: utf-8 -*-
from odoo import models


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    def _prepare_qty_delivered(self):
        """Subtract warehouse-received return quantity only.

        Pickup moves Customers → Return Transit are not linked to the sale line,
        so the customer quant can leave at pickup while qty_delivered stays put.
        The receipt move is internal, so core Odoo would not treat it as a
        customer return. This adjustment counts only done receipt moves flagged
        ``izone_post_delivery_receipt``. It does not write the computed field.
        """
        delivered = super()._prepare_qty_delivered()
        for line in self:
            if line.qty_delivered_method != "stock_move":
                continue
            receipt_moves = line.move_ids.filtered(
                lambda move: move.state == "done" and move.izone_post_delivery_receipt
            )
            if not receipt_moves:
                continue
            delivered[line] = delivered.get(line, 0.0) - sum(receipt_moves.mapped("quantity"))
        return delivered
