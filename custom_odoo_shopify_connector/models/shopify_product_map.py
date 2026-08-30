from odoo import api, fields, models


class ShopifyProductMap(models.Model):
    _name = "shopify.product.map"
    _description = "Shopify Product Template Mapping"

    store_id = fields.Many2one("shopify.store", required=True, ondelete="cascade")
    shopify_product_id = fields.Char(required=True, index=True)
    product_tmpl_id = fields.Many2one(
        "product.template",
        string="Odoo Product Template",
        required=True,
        ondelete="cascade",
    )
    checksum = fields.Char(index=True)
    last_sync_at = fields.Datetime()
    idempotency_key = fields.Char(index=True)
    # Phase 3: only the canonical map for a template may write template/variant state.
    # Historical draft/twin maps are retained for audit but are non-writable.
    is_canonical = fields.Boolean(
        string="Canonical",
        default=True,
        index=True,
        help="When False, product sync must not overwrite this template from this Shopify product.",
    )

    _sql_constraints = [
        (
            "uniq_shopify_product",
            "unique(store_id, shopify_product_id)",
            "Shopify product already mapped!",
        ),
        (
            "uniq_export_idempotency_key",
            "unique(store_id, idempotency_key)",
            "Duplicate product export idempotency key detected!",
        ),
    ]

    @api.model
    def get_canonical_for_template(self, store, product_tmpl):
        """Return the single canonical map for a template in a store, if any."""
        if not store or not product_tmpl:
            return self.browse()
        return self.search(
            [
                ("store_id", "=", store.id),
                ("product_tmpl_id", "=", product_tmpl.id),
                ("is_canonical", "=", True),
            ],
            limit=1,
        )

    def action_make_canonical(self):
        """Mark this map canonical and demote siblings on the same template/store."""
        for rec in self:
            siblings = self.search(
                [
                    ("store_id", "=", rec.store_id.id),
                    ("product_tmpl_id", "=", rec.product_tmpl_id.id),
                    ("id", "!=", rec.id),
                    ("is_canonical", "=", True),
                ]
            )
            if siblings:
                siblings.write({"is_canonical": False})
            if not rec.is_canonical:
                rec.is_canonical = True
        return True
