from odoo import fields, models


class SaleReport(models.Model):
    """Sales Analysis dimensions for Shopify variant identity (not stock identity)."""

    _inherit = "sale.report"

    shopify_variant_id = fields.Char(
        string="Shopify Variant ID",
        readonly=True,
    )
    shopify_variant_title = fields.Char(
        string="Shopify Variant",
        readonly=True,
    )
    product_default_code = fields.Char(
        string="SKU",
        readonly=True,
    )

    def _select_additional_fields(self):
        res = super()._select_additional_fields()
        res["shopify_variant_id"] = "l.shopify_variant_id"
        res["shopify_variant_title"] = "l.shopify_variant_title"
        res["product_default_code"] = "p.default_code"
        return res

    def _group_by_sale(self):
        res = super()._group_by_sale()
        res += """,
            l.shopify_variant_id,
            l.shopify_variant_title,
            p.default_code"""
        return res
