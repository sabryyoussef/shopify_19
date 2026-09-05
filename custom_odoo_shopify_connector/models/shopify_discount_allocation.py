from odoo import api, fields, models


class ShopifyDiscountAllocation(models.Model):
    _name = "shopify.discount.allocation"
    _description = "Shopify Discount Allocation"
    _order = "order_id, target_kind, shopify_line_item_id, application_index"

    order_id = fields.Many2one(
        "sale.order",
        string="Sale Order",
        required=True,
        ondelete="cascade",
        index=True,
    )
    order_line_id = fields.Many2one(
        "sale.order.line",
        string="Sale Order Line",
        ondelete="cascade",
        index=True,
    )
    application_id = fields.Many2one(
        "shopify.discount.application",
        string="Discount Application",
        ondelete="set null",
        index=True,
    )
    application_index = fields.Integer(string="Application Index", index=True)
    shopify_line_item_id = fields.Char(string="Shopify Line Item ID", index=True)
    shipping_line_key = fields.Char(string="Shipping Line Key", index=True)
    target_kind = fields.Selection(
        [
            ("product_line", "Product Line"),
            ("shipping", "Shipping"),
        ],
        string="Target Kind",
        required=True,
        default="product_line",
        index=True,
    )
    allocation_key = fields.Char(
        string="Allocation Key",
        required=True,
        index=True,
        help="Stable unique key: target_kind|line_or_ship|application_index",
    )
    amount = fields.Float(string="Amount (Shop)")
    amount_presentment = fields.Float(string="Amount (Presentment)")
    currency_id = fields.Many2one("res.currency", string="Shop Currency")
    presentment_currency_id = fields.Many2one("res.currency", string="Presentment Currency")
    shopify_raw = fields.Json(string="Raw Allocation")
    active = fields.Boolean(default=True, index=True)

    _shopify_discount_alloc_key_uniq = models.Constraint(
        "unique(order_id, allocation_key)",
        "Shopify discount allocation key must be unique per order.",
    )

    @api.model
    def build_allocation_key(self, target_kind, shopify_line_item_id, shipping_line_key, application_index):
        if target_kind == "shipping":
            anchor = shipping_line_key or "ship"
        else:
            anchor = shopify_line_item_id or "line"
        return "%s|%s|%s" % (target_kind, anchor, application_index)
