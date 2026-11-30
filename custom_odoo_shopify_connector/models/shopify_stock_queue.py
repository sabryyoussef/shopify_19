from odoo import _, api, fields, models

from ..services.retry_policy import classify_exception, next_retry_at


class ShopifyStockQueue(models.Model):
    _name = "shopify.stock.queue"
    _description = "Shopify Stock Export Queue"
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
            ("manual", "Manual"),
            ("scheduler", "Scheduler"),
            ("live", "Live Quant"),
        ],
        string="Operation Type",
        required=True,
        default="manual",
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
    export_stock_from = fields.Datetime(
        string="Export Stock From",
        help="Only products whose last stock movement write date is after this date are included.",
    )
    line_ids = fields.One2many(
        "shopify.stock.queue.line",
        "queue_id",
        string="Stock Lines",
        copy=False,
    )
    products_to_process = fields.Integer(
        string="Products To Process",
    )
    processed_products = fields.Integer(
        string="Processed Products",
    )
    retry_count = fields.Integer(default=0, index=True)
    next_retry_at = fields.Datetime(index=True)
    last_error = fields.Text(string="Last Error")
    error_message = fields.Text(string="Error Message")

    def _lock_for_processing(self):
        """Lock one queue row so only one worker can process it."""
        self.ensure_one()
        self.env.cr.execute(
            """
            SELECT id, status
            FROM shopify_stock_queue
            WHERE id = %s AND status IN ('pending', 'processing')
            FOR UPDATE SKIP LOCKED
            """,
            (self.id,),
        )
        row = self.env.cr.fetchone()
        if not row:
            return False
        if row[1] == "pending":
            self.env.cr.execute(
                """
                UPDATE shopify_stock_queue
                SET status = 'processing'
                WHERE id = %s
                """,
                (self.id,),
            )
        return True

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get("name", _("New")) == _("New"):
                vals["name"] = self.env["ir.sequence"].next_by_code(
                    "shopify.stock.queue"
                ) or _("New")
        return super().create(vals_list)


    @staticmethod
    def _should_skip_unchanged_export(mapping, final_qty_int, last_movement_date):
        """Skip Shopify write when last synced qty still matches.

        Phase 8D: an empty last_movement_date must NOT force a rewrite when
        mapping.last_synced_qty already equals the proposed quantity.
        """
        if mapping.last_synced_qty is False or mapping.last_synced_qty is None:
            return False
        if int(mapping.last_synced_qty) != int(final_qty_int):
            return False
        if not mapping.last_synced_at:
            return False
        if not last_movement_date:
            return True
        move_dt = fields.Datetime.to_datetime(last_movement_date)
        synced_dt = fields.Datetime.to_datetime(mapping.last_synced_at)
        return move_dt <= synced_dt

    def _process_queue(self, limit=100):
        """Process pending lines in batches."""
        for queue in self:
            if not queue._lock_for_processing():
                continue
            pending_lines = queue.line_ids.filtered(
                lambda l: l.state == "pending"
                and (not l.next_retry_at or l.next_retry_at <= fields.Datetime.now())
            )[:limit]
            for line in pending_lines:
                product = line.product_id
                store = queue.store_id
                try:
                    line.state = "processing"
                    stock_service = self.env["shopify.stock.service"]
                    push = stock_service.push_product_stock_to_shopify(
                        store=store,
                        product=product,
                        last_movement_date=line.last_movement_date,
                    )
                    if push.get("skipped_unconfigured"):
                        line.state = "failed"
                        line.error_message = (
                            "No export warehouse is configured. Inventory was not published to Shopify."
                        )
                        line.last_error = line.error_message
                        line.next_retry_at = False
                        continue
                    final_qty_int = push["quantity"]

                    if push["missing_targets"]:
                        line.state = "failed"
                        line.error_message = _(
                            "Missing Shopify variant mapping or inventory item id."
                        )
                        continue

                    skipped_ineligible = push.get("skipped_ineligible")
                    if push["errors"] or skipped_ineligible:
                        if push["errors"]:
                            first = push["errors"][0]
                            error_message = first[3] if len(first) > 3 else str(first[1])
                            transient = bool(first[2]) if len(first) > 2 else False
                            any_transient = any(
                                (err[2] if len(err) > 2 else False)
                                for err in push["errors"]
                            )
                        else:
                            error_message = (
                                "Enabled Shopify map is not export-eligible. "
                                "The SKU was not marked successful."
                            )
                            transient = False
                            any_transient = False
                        if push.get("updated") or skipped_ineligible:
                            error_message = (
                                "Partial Shopify SET. Updated map ids %s. Ineligible enabled map ids %s. %s"
                                % (
                                    push["updated"].ids,
                                    skipped_ineligible.ids if skipped_ineligible else [],
                                    error_message,
                                )
                            )
                        next_attempt = line.retry_count + 1
                        if (
                            not skipped_ineligible
                            and (transient or any_transient)
                            and line.retry_count < 3
                        ):
                            line.state = "pending"
                            line.retry_count = next_attempt
                            line.next_retry_at = next_retry_at(next_attempt)
                        else:
                            line.state = "failed"
                            line.next_retry_at = False
                        line.error_message = error_message
                        line.last_error = error_message
                        if final_qty_int is not None:
                            line.exported_quantity = final_qty_int
                        continue

                    line.state = "done"
                    line.exported_quantity = final_qty_int
                    line.error_message = False
                    line.last_error = False
                    line.next_retry_at = False
                except Exception as e:
                    transient, _ignored, error_message = classify_exception(e)
                    next_attempt = line.retry_count + 1
                    if transient and line.retry_count < 3:
                        line.state = "pending"
                        line.retry_count = next_attempt
                        line.next_retry_at = next_retry_at(next_attempt)
                    else:
                        line.state = "failed"
                        line.next_retry_at = False
                    line.error_message = error_message
                    line.last_error = error_message

                queue.processed_products = len(
                    queue.line_ids.filtered(lambda l: l.state in ("done", "failed"))
                )

            if all(l.state == "done" for l in queue.line_ids):
                queue.status = "done"
            elif any(l.state == "failed" for l in queue.line_ids) and not any(
                l.state in ("pending", "processing") for l in queue.line_ids
            ):
                queue.status = "failed"
            else:
                queue.status = "processing"


class ShopifyStockQueueLine(models.Model):
    _name = "shopify.stock.queue.line"
    _description = "Shopify Stock Export Queue Line"

    queue_id = fields.Many2one(
        "shopify.stock.queue",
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
    last_movement_date = fields.Datetime(
        string="Last Stock Movement",
    )
    exported_quantity = fields.Float(
        string="Exported Quantity",
    )
    state = fields.Selection(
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
    retry_count = fields.Integer(default=0, index=True)
    next_retry_at = fields.Datetime(index=True)
    last_error = fields.Text(string="Last Error")
    error_message = fields.Text(string="Error Message")


class ShopifyStockQueueLineEligibility(models.Model):
    _inherit = "shopify.stock.queue.line"

    export_eligibility = fields.Char(
        string="Export Eligibility",
        compute="_compute_export_eligibility",
        help="Display-only (WP5 UAT): whether a valid Shopify inventory mapping exists. "
        "Uses local mapping data only; never calls Shopify.",
    )

    def _compute_export_eligibility(self):
        VariantMap = self.env["shopify.variant.map"].sudo()
        for line in self:
            store = line.queue_id.store_id
            product = line.product_id
            if not store or not product:
                line.export_eligibility = "Blocked: missing store/product"
                continue
            maps = VariantMap.search(
                [("store_id", "=", store.id), ("product_id", "=", product.id)]
            )
            if not maps:
                line.export_eligibility = "Blocked: no Shopify variant mapping"
            elif VariantMap.get_stock_export_maps(store, product):
                line.export_eligibility = "Eligible"
            elif not product.active:
                line.export_eligibility = "Blocked: product archived"
            else:
                line.export_eligibility = "Blocked: invalid/missing Shopify inventory item id"

