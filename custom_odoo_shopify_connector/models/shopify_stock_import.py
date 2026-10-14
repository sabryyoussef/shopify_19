from odoo import _, api, fields, models


class ShopifyStockImportQueue(models.Model):
    _name = "shopify.stock.import.queue"
    _description = "Shopify Stock Import Queue"
    _order = "create_date desc"

    name = fields.Char(
        string="Queue Reference",
        required=True,
        copy=False,
        readonly=True,
        default=lambda self: _("New"),
    )
    store_id = fields.Many2one(
        "shopify.store",
        string="Store",
        required=True,
        ondelete="cascade",
    )
    operation_type = fields.Selection(
        [
            ("import_stock", "Import Stock"),
        ],
        string="Operation Type",
        default="import_stock",
        required=True,
    )
    status = fields.Selection(
        [
            ("pending", "Pending"),
            ("processing", "Processing"),
            ("done", "Done"),
            ("failed", "Failed"),
        ],
        string="Status",
        default="pending",
        required=True,
    )
    records_to_process = fields.Integer(string="Records To Process")
    processed_records = fields.Integer(string="Processed Records")
    error_message = fields.Text(string="Error Message")
    retry_count = fields.Integer(string="Retry Count", default=0, index=True)
    next_retry_at = fields.Datetime(string="Next Retry At", index=True)
    last_error = fields.Text(string="Last Error")

    line_ids = fields.One2many(
        "shopify.stock.import.queue.line",
        "queue_id",
        string="Stock Import Lines",
    )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("name", _("New")) == _("New"):
                vals["name"] = self.env["ir.sequence"].next_by_code(
                    "shopify.stock.import.queue"
                ) or _("New")
        return super().create(vals_list)

    def _process_queue(self, auto_apply_inventory_adjustment=True, batch_size=100):
        """Process inventory import lines in batches until drained."""
        for queue in self:
            queue.status = "processing"
            while True:
                pending_lines = queue.line_ids.filtered(
                    lambda l: l.state in ("pending", "retry")
                )[:batch_size]
                if not pending_lines:
                    break
                for line in pending_lines:
                    line._process_line(
                        auto_apply_inventory_adjustment=auto_apply_inventory_adjustment
                    )
                queue.processed_records = len(
                    queue.line_ids.filtered(lambda l: l.state in ("done", "skipped"))
                )

            if all(l.state in ("done", "skipped") for l in queue.line_ids):
                queue.status = "done"
            elif any(l.state == "failed" for l in queue.line_ids):
                # Still mark done-with-failures if no pending remain.
                queue.status = "failed" if queue.line_ids.filtered(lambda l: l.state == "pending") else "done"
            else:
                queue.status = "processing"


class ShopifyStockImportQueueLine(models.Model):
    _name = "shopify.stock.import.queue.line"
    _description = "Shopify Stock Import Queue Line"

    queue_id = fields.Many2one(
        "shopify.stock.import.queue",
        string="Queue",
        required=True,
        ondelete="cascade",
    )
    product_id = fields.Many2one(
        "product.product",
        string="Product",
        required=True,
        ondelete="cascade",
    )
    inventory_item_id = fields.Char(
        string="Shopify Inventory Item ID",
    )
    shopify_location_id = fields.Char(
        string="Shopify Location ID",
    )
    shopify_available_qty = fields.Float(
        string="Shopify Available Quantity",
    )
    odoo_qty = fields.Float(
        string="Odoo Quantity",
    )
    difference_qty = fields.Float(
        string="Difference",
        help="Shopify quantity minus Odoo quantity.",
    )
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("retry", "Retry"),
            ("done", "Done"),
            ("skipped", "Skipped"),
            ("failed", "Failed"),
        ],
        string="Status",
        default="pending",
        required=True,
    )
    message = fields.Text(string="Message")

    def _process_line(self, auto_apply_inventory_adjustment=True):
        """Apply inventory adjustment for this line if needed."""
        self.ensure_one()
        product = self.product_id
        store = self.queue_id.store_id

        if self.inventory_item_id:
            shared_map = self.env["shopify.variant.map"].search(
                [
                    ("store_id", "=", store.id),
                    ("shopify_inventory_item_id", "=", str(self.inventory_item_id)),
                    ("stock_sync_enabled", "=", True),
                ],
                limit=1,
            )
            if shared_map:
                self.state = "skipped"
                self.message = _(
                    "Skipped product %s because Shopify stock import is disabled "
                    "for shared-stock mappings (Odoo is source of truth)."
                ) % product.display_name
                return

        # Services never get stock quants.
        if product.type == "service":
            self.state = "skipped"
            self.message = _(
                "Skipped product %s because it is a service."
            ) % product.display_name
            return

        # Odoo 19: ecommerce goods may be type=consu with is_storable=False.
        # Shopify inventory import requires storable tracking — enable it when
        # we are intentionally initializing stock from Shopify.
        if "is_storable" in product._fields and not product.is_storable:
            product.sudo().write({"is_storable": True})

        # Lot/serial tracking: skip
        if product.tracking and product.tracking != "none":
            self.state = "skipped"
            self.message = _(
                "Skipped product %s because tracking is '%s' (lot/serial not supported for stock import)."
            ) % (product.display_name, product.tracking)
            self.env["shopify.sync.log.mixin"].create_log(
                store=store,
                log_type="inventory",
                message=self.message,
                payload="",
                status="success",
            )
            return

        # Only adjust if Shopify != Odoo
        if self.difference_qty == 0:
            self.state = "skipped"
            self.message = _(
                "Skipped product %s because Shopify stock equals Odoo stock."
            ) % product.display_name
            return

        if not auto_apply_inventory_adjustment:
            self.state = "pending"
            self.message = _(
                "Inventory adjustment not applied (auto apply disabled). Difference: %s"
            ) % self.difference_qty
            return

        try:
            Quant = self.env["stock.quant"].sudo().with_context(
                shopify_skip_stock_export=True
            )
            # Prefer location mapped for this Shopify location / store warehouse.
            location = store.default_unshipped_order_warehouse_id.lot_stock_id or self.env.ref(
                "stock.stock_location_stock"
            )
            shopify_loc = self.env["shopify.location"].search(
                [
                    ("shopify_store_id", "=", store.id),
                    ("shopify_location_id", "=", str(self.shopify_location_id or store.shopify_location_id or "")),
                ],
                limit=1,
            )
            if shopify_loc and shopify_loc.import_stock_warehouse_id:
                location = shopify_loc.import_stock_warehouse_id.lot_stock_id
            elif shopify_loc and shopify_loc.warehouse_id:
                location = shopify_loc.warehouse_id.lot_stock_id

            company = store.company_id
            shopify_available = float(self.shopify_available_qty or 0.0)

            quants = Quant.search(
                [
                    ("product_id", "=", product.id),
                    ("location_id", "=", location.id),
                    ("company_id", "=", company.id),
                ]
            )
            # Target on-hand so Odoo free qty ~= Shopify available:
            # free ≈ onhand - reserved => onhand = available + reserved
            reserved = sum(float(q.reserved_quantity or 0.0) for q in quants)
            current = sum(float(q.quantity or 0.0) for q in quants)
            target_qty = shopify_available + reserved
            delta = target_qty - current
            # Prefer atomic quantity update to avoid duplicate quants at same location.
            if abs(delta) > 1e-6:
                Quant._update_available_quantity(product, location, delta)

            self.state = "done"
            self.message = _(
                "Inventory set to %(shopify)s via inventory adjustment "
                "(was Odoo %(odoo)s, diff %(diff)s)."
            ) % {
                "diff": self.difference_qty,
                "shopify": self.shopify_available_qty,
                "odoo": self.odoo_qty,
            }

            self.env["shopify.sync.log.mixin"].create_log(
                store=store,
                log_type="inventory",
                message=self.message,
                payload="",
                status="success",
            )
        except Exception as e:
            self.state = "failed"
            self.message = str(e)
            self.env["shopify.sync.log.mixin"].create_log(
                store=store,
                log_type="inventory",
                message="Inventory adjustment failed for %s: %s"
                % (product.display_name, str(e)),
                payload="",
                status="failed",
            )


class ShopifyImportStockWizard(models.TransientModel):
    _name = "shopify.import.stock.wizard"
    _description = "Shopify Import Stock Wizard"

    store_id = fields.Many2one(
        "shopify.store",
        string="Store",
        required=True,
    )
    auto_apply_inventory_adjustment = fields.Boolean(
        string="Auto Apply Inventory Adjustment",
        default=True,
        help="If enabled, inventory differences will be applied automatically in Odoo.",
    )

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        ctx = self.env.context or {}
        if ctx.get("default_store_id") and "store_id" in fields_list:
            res["store_id"] = ctx["default_store_id"]
        return res

    def action_import_stock(self):
        self.ensure_one()
        service = self.env["shopify.service"]
        queue = service.enqueue_stock_import(self.store_id)
        service.import_stock_from_queue(
            queue,
            auto_apply_inventory_adjustment=self.auto_apply_inventory_adjustment,
        )
        return {
            "type": "ir.actions.client",
            "tag": "display_notification",
            "params": {
                "title": _("Import Stock"),
                "message": _(
                    "Stock import queue %(queue)s processed. Records: %(records)s."
                )
                % {
                    "queue": queue.name,
                    "records": queue.records_to_process,
                },
                "type": "success",
                "sticky": False,
            },
        }

