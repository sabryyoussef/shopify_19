from odoo import fields, models


class SaleOrderLine(models.Model):
    _inherit = "sale.order.line"

    shopify_line_item_id = fields.Char(
        string="Shopify Line Item ID",
        index=True,
        help="Shopify line_item id used for refund and exchange mapping.",
    )
    shopify_variant_id = fields.Char(
        string="Shopify Variant ID",
        index=True,
        copy=False,
        help="Shopify variant id of the variant actually sold. Sales attribution "
        "only; not used for stock, procurement, valuation, or inventory export.",
    )
    shopify_variant_title = fields.Char(
        string="Shopify Variant",
        copy=False,
        help="Shopify variant_title of the variant actually sold (for example "
        "iPhone 18 Pro Max). Not derived from the Odoo product or current map.",
    )
    shopify_original_price = fields.Float(
        string="Shopify Original Price",
        help="Unit price from Shopify before discounts.",
    )
    shopify_line_discount_amount = fields.Float(
        string="Shopify Line Discount",
        help="Total discount amount allocated to this line from Shopify.",
    )
    shopify_discount_allocation_ids = fields.One2many(
        "shopify.discount.allocation",
        "order_line_id",
        string="Shopify Discount Allocations",
        copy=False,
    )
    shopify_refunded_qty = fields.Float(
        string="Shopify Refunded Qty",
        default=0.0,
        help="Cumulative quantity refunded in Shopify for this line.",
    )
