import logging

from odoo import api, models

_logger = logging.getLogger(__name__)


class StockQuant(models.Model):
    _inherit = "stock.quant"

    def _shopify_schedule_after_quantity_change(self):
        """Record products for later Shopify export. Never calls the Shopify API.

        Enabling maps or mutating quants must not SET inventory. A worker or an
        explicit ``push_product_stock_to_shopify`` call performs SET later.
        """
        if self.env.context.get("shopify_skip_stock_export"):
            return
        products = self.mapped("product_id")
        if not products:
            return
        freeze = (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("shopify.inventory.freeze", "False")
            .lower()
            in ("1", "true", "yes")
        )
        if freeze:
            return
        try:
            self.env["shopify.stock.service"].schedule_stock_export(products)
        except Exception:
            _logger.exception(
                "Shopify stock-export enqueue failed after quant change products=%s",
                products.ids,
            )

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records.filtered(lambda q: q.quantity)._shopify_schedule_after_quantity_change()
        return records

    def write(self, vals):
        """After on-hand changes, enqueue products for deferred Shopify export.

        Does not call Shopify. Failures enqueue-side are logged and never
        roll back the Odoo quant write.
        """
        if "quantity" not in vals and "inventory_quantity" not in vals:
            return super().write(vals)

        previous_quantities = {quant.id: quant.quantity for quant in self}
        res = super().write(vals)

        changed = self.env["stock.quant"]
        for quant in self:
            if previous_quantities.get(quant.id) != quant.quantity:
                changed |= quant
        changed._shopify_schedule_after_quantity_change()
        return res
