def migrate(cr, version):
    """Ensure is_canonical column exists. Partial unique index is created after data correction."""
    cr.execute(
        """
        ALTER TABLE shopify_product_map
        ADD COLUMN IF NOT EXISTS is_canonical boolean DEFAULT true
        """
    )
    cr.execute(
        """
        UPDATE shopify_product_map
        SET is_canonical = true
        WHERE is_canonical IS NULL
        """
    )
