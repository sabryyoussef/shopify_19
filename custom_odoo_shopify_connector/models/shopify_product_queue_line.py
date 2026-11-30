from odoo import api, fields, models


class ShopifyProductQueueLine(models.Model):
    _name = "shopify.product.queue.line"
    _description = "Shopify Product Queue Line"
    _order = "id asc"

    queue_id = fields.Many2one(
        "shopify.product.queue",
        string="Product Queue",
        required=True,
        ondelete="cascade",
        index=True,
    )
    store_id = fields.Many2one(
        related="queue_id.store_id",
        store=True,
        index=True,
        readonly=True,
    )
    shopify_product_id = fields.Char(string="Product Data ID", required=True, index=True)
    shopify_sku = fields.Char(string="Shopify SKU")
    title = fields.Char(string="Product")
    price = fields.Float(string="Price")
    image_import_state = fields.Selection(
        [
            ("pending", "Pending"),
            ("done", "Done"),
            ("failed", "Failed"),
            ("skipped", "Skipped"),
        ],
        string="Image Import State",
        default="pending",
    )
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("processing", "Processing"),
            ("done", "Done"),
            ("failed", "Failed"),
        ],
        string="State",
        default="pending",
        required=True,
        index=True,
    )
    message = fields.Text(string="Message")
    needs_review = fields.Boolean(
        index=True,
        help="Deterministic data problem (e.g. ambiguous SKU). Not retried automatically.",
    )
    review_reason = fields.Char(readonly=True)
    # Phase 4 claim / retry metadata
    claimed_at = fields.Datetime(index=True)
    claimed_by = fields.Char(index=True)
    heartbeat_at = fields.Datetime(index=True)
    retry_count = fields.Integer(default=0)
    max_retries = fields.Integer(default=5)
    last_error = fields.Text()
    next_retry_at = fields.Datetime(index=True)

    @api.model
    def _open_states(self):
        return ("pending", "processing")
