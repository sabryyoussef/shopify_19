import logging

from odoo import _, api, models

from ..services.queue_service import ProductQueueService
from .license_mixin import license_is_active_strict
from .sync_log import ShopifySyncLogMixin

_logger = logging.getLogger(__name__)


class ShopifyProductSync(ShopifySyncLogMixin):
    _name = "shopify.product.sync"
    _description = "Shopify Product Synchronization"

    def _product_sync_frozen(self):
        return (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("shopify.product.sync.freeze", "False")
            .lower()
            in ("1", "true", "yes")
        )

    @api.model
    def sync_products(self, store, mode="incremental"):
        """Sync products for one store.

        mode:
          - incremental (default): only products updated since last successful cursor
          - full: enqueue the entire catalog (manual reconciliation)
        """
        if self._product_sync_frozen():
            _logger.warning(
                "Product sync frozen (shopify.product.sync.freeze) - skipped store=%s mode=%s",
                store.id,
                mode,
            )
            return False
        service = ProductQueueService(self.env)
        try:
            # Recover stale claims before creating new work.
            service.recover_stale_claims(store=store)
            if mode == "full":
                queue = service.enqueue_products_full(store)
            else:
                queue = service.enqueue_products_incremental(store)
            if queue and queue.line_ids:
                service.process_queue(queue)
            elif queue:
                # Empty incremental batch: still a successful checkpoint advance happens inside enqueue.
                pass
        except Exception as e:
            self.env["shopify.sync.log.mixin"].create_log(
                store=store,
                log_type="product",
                message=str(e),
                payload=False,
                status="failed",
            )
            return False

        self.env["shopify.sync.log.mixin"].create_log(
            store=store,
            log_type="product",
            message=_(
                "Products synchronized from Shopify via product queue (%s)."
            )
            % mode,
            payload=False,
            status="success",
        )
        return True

    @api.model
    def sync_products_full(self, store):
        return self.sync_products(store, mode="full")

    @api.model
    def cron_sync_products(self):
        """Normal cron: INCREMENTAL only + stale claim recovery."""
        if self._product_sync_frozen():
            _logger.warning("Product sync frozen - cron skipped")
            return
        if not license_is_active_strict(self.env):
            _logger.warning("License inactive - cron skipped (product sync)")
            return
        service = ProductQueueService(self.env)
        service.recover_stale_claims()
        stores = self.env["shopify.store"].search([("active", "=", True)])
        for store in stores:
            self.sync_products(store, mode="incremental")
