from odoo import fields, models


class ShopifyDiscountApplication(models.Model):
    _name = "shopify.discount.application"
    _description = "Shopify Discount Application"
    _order = "order_id, application_index"

    order_id = fields.Many2one(
        "sale.order",
        string="Sale Order",
        required=True,
        ondelete="cascade",
        index=True,
    )
    store_id = fields.Many2one(
        "shopify.store",
        string="Shopify Store",
        related="order_id.shopify_instance_id",
        store=True,
        index=True,
    )
    application_index = fields.Integer(
        string="Application Index",
        required=True,
        index=True,
        help="Index in Shopify order discount_applications array.",
    )
    application_type = fields.Selection(
        [
            ("automatic", "Automatic"),
            ("discount_code", "Discount Code"),
            ("manual", "Manual"),
            ("script", "Script"),
            ("unknown", "Unknown"),
        ],
        string="Application Type",
        required=True,
        default="unknown",
        index=True,
    )
    target_type = fields.Char(string="Target Type")
    target_selection = fields.Char(string="Target Selection")
    allocation_method = fields.Char(string="Allocation Method")
    value_type = fields.Char(string="Value Type")
    value = fields.Float(string="Value")
    code = fields.Char(string="Code", index=True)
    title = fields.Char(string="Title")
    description = fields.Char(string="Description")
    currency_id = fields.Many2one("res.currency", string="Shop Currency")
    presentment_currency_id = fields.Many2one("res.currency", string="Presentment Currency")
    shopify_raw = fields.Json(string="Raw Application")
    allocation_ids = fields.One2many(
        "shopify.discount.allocation",
        "application_id",
        string="Allocations",
    )

    _shopify_discount_app_order_index_uniq = models.Constraint(
        "unique(order_id, application_index)",
        "Shopify discount application index must be unique per order.",
    )
