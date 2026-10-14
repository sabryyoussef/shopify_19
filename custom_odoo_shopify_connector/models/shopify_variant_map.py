from odoo import api, fields, models


class ShopifyVariantMap(models.Model):
    _name = "shopify.variant.map"
    _description = "Shopify Product Variant Mapping"

    store_id = fields.Many2one("shopify.store", required=True, ondelete="cascade")
    shopify_product_id = fields.Char(required=True, index=True)
    shopify_variant_id = fields.Char(required=True, index=True)
    shopify_inventory_item_id = fields.Char(index=True)

    product_id = fields.Many2one(
        "product.product",
        string="Odoo Variant",
        required=True,
        ondelete="cascade",
    )

    stock_sync_enabled = fields.Boolean(
        string="Shared Stock Sync",
        default=False,
        index=True,
        help=(
            "Technical: explicitly enables this Shopify variant to receive Odoo "
            "free quantity when multiple Shopify variants intentionally share one "
            "Odoo physical stock pool (for example iPhone 17 Pro and iPhone 18 Pro "
            "as the same case). Do not enable from SKU coincidence. Default is off. "
            "When no maps are enabled for a product, stock export keeps legacy "
            "limit=1 behavior."
        ),
    )

    # Stock export tracking (duplicate protection)
    last_synced_qty = fields.Float(
        string="Last Synced Quantity",
        help="Last quantity exported to Shopify for this variant.",
    )
    last_synced_at = fields.Datetime(
        string="Last Synced At",
        help="Last time stock was synced to Shopify for this variant.",
    )

    # Price export tracking (duplicate protection)
    last_synced_price = fields.Float(
        string="Last Synced Price",
        help="Last price exported to Shopify for this variant.",
    )

    _shopify_variant_store_unique = models.Constraint(
        "UNIQUE(store_id, shopify_variant_id)",
        "Each Shopify variant must be mapped only once per store.",
    )

    QUARANTINE_PREFIX = "QUARANTINED:"

    @api.model
    def _is_quarantined_identifier(self, value):
        if value in (False, None, ""):
            return False
        return str(value).strip().upper().startswith(self.QUARANTINE_PREFIX)

    @api.model
    def _is_valid_shopify_numeric_id(self, value):
        if value in (False, None, ""):
            return False
        text = str(value).strip()
        if self._is_quarantined_identifier(text):
            return False
        return text.isdigit()

    def is_stock_export_eligible(self):
        """Return True when this map may receive a Shopify inventory SET.

        Does not call the Shopify Admin API (no GET on the hot path).
        Does not use SKU. Requires a valid numeric inventory item id.
        """
        self.ensure_one()
        product = self.product_id
        if not product or not product.active:
            return False
        if not self._is_valid_shopify_numeric_id(self.shopify_inventory_item_id):
            return False
        if not self._is_valid_shopify_numeric_id(self.shopify_variant_id):
            return False
        if self.shopify_product_id and not self._is_valid_shopify_numeric_id(
            self.shopify_product_id
        ):
            return False
        return True

    @api.model
    def get_stock_export_maps(self, store, product):
        """Maps that stock export should write for this Odoo product.

        If any map has stock_sync_enabled, only eligible enabled maps are
        returned (legacy limit=1 is not added). If none are enabled, fall
        back to search(limit=1) and keep it only when that row is eligible.
        """
        domain = [
            ("store_id", "=", store.id),
            ("product_id", "=", product.id),
        ]
        maps = self.search(domain)
        enabled = maps.filtered(lambda m: m.stock_sync_enabled)
        if enabled:
            return enabled.filtered(lambda m: m.is_stock_export_eligible())
        fallback = self.search(domain, limit=1)
        return fallback.filtered(lambda m: m.is_stock_export_eligible())

