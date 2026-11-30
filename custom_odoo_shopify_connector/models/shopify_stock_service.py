import json
import logging

from odoo import api, fields, models, _
from odoo.exceptions import UserError

from ..services.inventory_service import InventoryService
from ..services.retry_policy import classify_exception

_logger = logging.getLogger(__name__)


class ShopifyStockService(models.AbstractModel):
    _name = "shopify.stock.service"
    _description = "Shopify Stock Export Service"

    @api.model
    def _log(self, store, message, product=None, status="success", response=None):
        payload = {}
        if product:
            payload["product_id"] = product.id
        return self.env["shopify.sync.log.mixin"].create_log(
            store=store,
            log_type="inventory",
            message=message,
            payload=json.dumps(payload) if payload else "",
            status=status,
            response=response or "",
        )

    @api.model
    def _get_last_stock_movement_dates(self, products, since_date=None):
        """Return dict {product_id: last_move_write_date} for moves after since_date (if given)."""
        Move = self.env["stock.move"]
        domain = [("product_id", "in", products.ids), ("state", "=", "done")]
        if since_date:
            domain.append(("write_date", ">", since_date))
        data = Move.read_group(
            domain,
            ["product_id", "write_date:max"],
            ["product_id"],
        )
        result = {}
        for row in data:
            pid = row["product_id"][0]
            # Odoo aggregate key varies by version (write_date_max vs write_date).
            val = row.get("write_date_max", row.get("write_date"))
            result[pid] = val
        return result

    @api.model
    def _compute_base_quantity(self, product, store, location=None):
        """Compute base stock quantity according to store configuration.

        If a specific stock.location is provided, the computation is done in the
        context of that location. This allows per-warehouse calculations when
        exporting stock for a given Shopify location.
        """
        stock_type = store.shopify_stock_type or "free_qty"

        if location:
            # Use with_context to limit quantities to the given location.
            product_ctx = product.with_context(location=location.id)
        else:
            product_ctx = product

        qty_available = float(product_ctx.qty_available or 0.0)
        outgoing = float(getattr(product_ctx, "outgoing_qty", 0.0) or 0.0)
        incoming = float(getattr(product_ctx, "incoming_qty", 0.0) or 0.0)

        if stock_type == "forecast_qty":
            return qty_available - outgoing + incoming

        # Prefer Odoo's free_qty (on-hand minus reserved). product.reserved_quantity
        # is not a real field on product.product, so qty_available - reserved was wrong.
        if "free_qty" in product_ctx._fields:
            return max(float(product_ctx.free_qty or 0.0), 0.0)

        reserved = 0.0
        Quant = product.env["stock.quant"].sudo()
        domain = [("product_id", "=", product.id)]
        if location:
            domain.append(("location_id", "child_of", location.id))
        else:
            domain.append(("location_id.usage", "=", "internal"))
        for q in Quant.search(domain):
            reserved += float(q.reserved_quantity or 0.0)
        return max(qty_available - reserved, 0.0)

    @api.model
    def _apply_product_stock_rule(self, product, base_qty):
        """Apply per-product fixed / percentage stock rule."""
        rule_type = product.shopify_stock_type
        value = product.shopify_stock_value or 0.0
        if not rule_type:
            return base_qty
        if rule_type == "fixed":
            return max(value, 0.0)
        if rule_type == "percentage":
            return max(base_qty * (value / 100.0), 0.0)
        return base_qty

    @api.model
    def _get_products_for_export(self, export_from, products=None):
        """Return products whose stock move write_date is after export_from.

        If products is provided, restrict the search to those products.
        """
        Move = self.env["stock.move"]
        domain = [("state", "=", "done")]
        if export_from:
            domain.append(("write_date", ">", export_from))
        if products:
            domain.append(("product_id", "in", products.ids))

        data = Move.read_group(
            domain,
            ["product_id"],
            ["product_id"],
        )
        product_ids = [row["product_id"][0] for row in data if row.get("product_id")]
        if not product_ids:
            return self.env["product.product"]
        return self.env["product.product"].browse(product_ids)

    @api.model
    def schedule_stock_export(self, products):
        """Enqueue mapped products for later SET. Does not call Shopify.

        Coalesces repeated quant writes onto one pending live queue line per
        store/product. Queue processing is never started here.
        """
        if self.env.context.get("shopify_skip_stock_export"):
            return self.env["shopify.stock.queue.line"]
        products = products.exists() if products else products
        if not products:
            return self.env["shopify.stock.queue.line"]
        VariantMap = self.env["shopify.variant.map"]
        maps = VariantMap.search([("product_id", "in", products.ids)])
        lines = self.env["shopify.stock.queue.line"]
        now = fields.Datetime.now()
        for store in maps.mapped("store_id"):
            if not store or not store.shopify_location_id:
                continue
            store_products = maps.filtered(lambda m: m.store_id.id == store.id).mapped(
                "product_id"
            )
            lines |= self._enqueue_live_stock_export(store, store_products, now)
        return lines

    @api.model
    def _enqueue_live_stock_export(self, store, products, movement_date=None):
        """Upsert pending live-queue lines for products. No Shopify API."""
        Queue = self.env["shopify.stock.queue"]
        Line = self.env["shopify.stock.queue.line"]
        queue = Queue.search(
            [
                ("store_id", "=", store.id),
                ("operation_type", "=", "live"),
                ("status", "in", ("pending", "processing")),
            ],
            limit=1,
            order="id desc",
        )
        if not queue:
            queue = Queue.create(
                {
                    "store_id": store.id,
                    "operation_type": "live",
                    "status": "pending",
                }
            )
        touched = Line.browse()
        for product in products:
            existing = Line.search(
                [
                    ("queue_id", "=", queue.id),
                    ("product_id", "=", product.id),
                    ("state", "=", "pending"),
                ],
                limit=1,
            )
            if existing:
                existing.last_movement_date = movement_date
                touched |= existing
                continue
            touched |= Line.create(
                {
                    "queue_id": queue.id,
                    "product_id": product.id,
                    "last_movement_date": movement_date,
                    "state": "pending",
                }
            )
        queue.products_to_process = len(queue.line_ids)
        return touched

    @api.model
    def _prepare_stock_queue(self, store, products, export_from, operation_type="manual"):
        Queue = self.env["shopify.stock.queue"]
        queue = Queue.create(
            {
                "store_id": store.id,
                "operation_type": operation_type,
                "status": "pending",
                "export_stock_from": export_from,
            }
        )
        Line = self.env["shopify.stock.queue.line"]
        last_moves = self._get_last_stock_movement_dates(products, export_from)
        for product in products:
            Line.create(
                {
                    "queue_id": queue.id,
                    "product_id": product.id,
                    "last_movement_date": last_moves.get(product.id),
                    "state": "pending",
                }
            )
        queue.products_to_process = len(queue.line_ids)
        return queue

    @api.model
    def _due_pending_lines(self, queue):
        now = fields.Datetime.now()
        return queue.line_ids.filtered(
            lambda line: line.state == "pending"
            and (not line.next_retry_at or line.next_retry_at <= now)
        )

    @api.model
    def _drain_queue(self, queue):
        """Process every due line. A 100-line page must not leave the rest pending."""
        guard = 0
        while guard < 10000:
            guard += 1
            due_before = len(self._due_pending_lines(queue))
            if not due_before:
                break
            queue._process_queue(limit=100)
            due_after = len(self._due_pending_lines(queue))
            if due_after >= due_before:
                _logger.error(
                    "Shopify stock queue %s made no progress (%s due lines left)",
                    queue.id,
                    due_after,
                )
                break
        return queue

    @api.model
    def _drain_open_queues(self, store):
        queues = self.env["shopify.stock.queue"].search(
            [
                ("store_id", "=", store.id),
                ("status", "in", ("pending", "processing")),
            ],
            order="id",
        )
        for queue in queues:
            self._drain_queue(queue)
        return queues

    @api.model
    def stock_export_scope_settled(self, store):
        """True when no line is still waiting. Failed lines do not block the watermark.

        Pending and processing lines are not acknowledged, including lines left
        for a later retry.
        """
        return not self.env["shopify.stock.queue.line"].search_count(
            [
                ("queue_id.store_id", "=", store.id),
                ("state", "in", ("pending", "processing")),
            ]
        )

    @api.model
    def _exclude_already_handled(self, store, export_from, products):
        """Drop products already queued or already exported for this watermark."""
        if not products:
            return products
        Line = self.env["shopify.stock.queue.line"]
        waiting = Line.search(
            [
                ("queue_id.store_id", "=", store.id),
                ("product_id", "in", products.ids),
                ("state", "in", ("pending", "processing")),
            ]
        ).mapped("product_id")
        done_domain = [
            ("queue_id.store_id", "=", store.id),
            ("product_id", "in", products.ids),
            ("state", "=", "done"),
        ]
        if export_from:
            done_domain.append(("queue_id.export_stock_from", "=", export_from))
        else:
            done_domain.append(("queue_id.export_stock_from", "=", False))
        done_lines = Line.search(done_domain)
        latest_moves = self._get_last_stock_movement_dates(products, export_from)
        handled = waiting
        for line in done_lines:
            move_dt = latest_moves.get(line.product_id.id)
            if not move_dt or (
                line.last_movement_date and line.last_movement_date >= move_dt
            ):
                handled |= line.product_id
        return products - handled

    @api.model
    def export_stock(self, store, export_from=None, products=None, operation_type="manual"):
        """High-level entry point to enqueue and process stock export."""
        if not store.shopify_location_id:
            raise ValueError(_("Shopify Location ID is not configured on the store."))
        if not self._configured_export_locations(store):
            self._warn_unconfigured_stock_export(store)
            raise UserError(
                _(
                    "Shopify stock export skipped: no export warehouse is configured. "
                    "No inventory was sent."
                )
            )

        self._drain_open_queues(store)

        if products:
            export_products = products
        else:
            export_products = self._exclude_already_handled(
                store,
                export_from,
                self._get_products_for_export(export_from),
            )

        if not export_products:
            return False

        queue = self._prepare_stock_queue(
            store=store,
            products=export_products,
            export_from=export_from,
            operation_type=operation_type,
        )
        self._drain_queue(queue)
        return queue

    @api.model
    def _configured_export_locations(self, store):
        """Return lot/stock locations for configured export warehouses.

        Empty configuration returns no locations. Company-wide warehouse-view
        stock is never used as a fallback.
        """
        empty = self.env["stock.location"]
        if not store or not store.shopify_location_id:
            return empty
        location_rec = self.env["shopify.location"].search(
            [
                ("shopify_store_id", "=", store.id),
                ("shopify_location_id", "=", store.shopify_location_id),
            ],
            limit=1,
        )
        if not location_rec or not location_rec.export_stock_warehouse_ids:
            return empty
        return location_rec.export_stock_warehouse_ids.mapped("lot_stock_id").exists()

    @api.model
    def _warn_unconfigured_stock_export(self, store):
        _logger.warning(
            "Shopify stock export skipped for store id=%s name=%s: "
            "export_stock_warehouse_ids is empty. Company-wide stock was not "
            "calculated and no inventory SET was sent.",
            store.id if store else False,
            store.name if store else "",
        )

    @api.model
    def _compute_export_quantity(self, store, product):
        """Authoritative integer qty for Shopify SET using configured warehouses.

        Returns None when no export warehouse is configured. That is a skip,
        not a quantity of zero, and it does not read company-wide stock.
        """
        locations = self._configured_export_locations(store)
        if not locations:
            self._warn_unconfigured_stock_export(store)
            return None
        total_qty = 0.0
        for loc in locations:
            total_qty += self._compute_base_quantity(product, store, location=loc)
        final_qty = self._apply_product_stock_rule(product, total_qty)
        return int(round(final_qty))

    @api.model
    def _should_skip_unchanged_map(self, mapping, final_qty_int, last_movement_date):
        """Delegate to production Phase 8D skip (empty last_movement_date still skips)."""
        return self.env["shopify.stock.queue"]._should_skip_unchanged_export(
            mapping, final_qty_int, last_movement_date
        )

    @api.model
    def push_product_stock_to_shopify(self, store, product, last_movement_date=None):
        """SET Odoo export qty on every eligible map. Never looks up SKU.

        One sibling SET failure does not block other eligible maps.
        Quantity uses production _compute_base_quantity (real free_qty).
        """
        VariantMap = self.env["shopify.variant.map"]
        eligible = VariantMap.get_stock_export_maps(store, product)
        result = {
            "quantity": None,
            "eligible": eligible,
            "updated": self.env["shopify.variant.map"],
            "skipped_unchanged": self.env["shopify.variant.map"],
            "errors": [],
            "missing_targets": not bool(eligible),
            "skipped_unconfigured": False,
            "skipped_ineligible": self.env["shopify.variant.map"],
        }
        if not eligible:
            return result
        enabled_maps = VariantMap.search(
            [
                ("store_id", "=", store.id),
                ("product_id", "=", product.id),
                ("stock_sync_enabled", "=", True),
            ]
        )
        result["skipped_ineligible"] = enabled_maps.filtered(
            lambda mapping: not mapping.is_stock_export_eligible()
        )
        quantity = self._compute_export_quantity(store, product)
        result["quantity"] = quantity
        if quantity is None:
            result["skipped_unconfigured"] = True
            return result
        if not store.shopify_location_id:
            result["errors"].append(
                (False, ValueError("Shopify Location ID is not configured."))
            )
            return result

        Inventory = InventoryService(self.env)
        now = fields.Datetime.now()
        for mapping in eligible:
            if self._should_skip_unchanged_map(mapping, quantity, last_movement_date):
                result["skipped_unchanged"] |= mapping
                continue
            try:
                Inventory.update_inventory_to_shopify(
                    store=store,
                    product=product,
                    quantity=quantity,
                    inventory_item_id=mapping.shopify_inventory_item_id,
                    location_id=store.shopify_location_id,
                )
                mapping.last_synced_qty = quantity
                mapping.last_synced_at = now
                result["updated"] |= mapping
            except Exception as exc:  # noqa: BLE001 — per-map isolation
                transient, _, error_message = classify_exception(exc)
                result["errors"].append((mapping, exc, transient, error_message))
                _logger.warning(
                    "Shopify stock SET failed map=%s product=%s: %s",
                    mapping.id,
                    product.id,
                    error_message,
                )
        return result

