def migrate(cr, version):
    # Terminal edit / refund columns on sale_order (ORM also adds them on upgrade).
    cr.execute(
        """
        ALTER TABLE sale_order
          ADD COLUMN IF NOT EXISTS shopify_edit_terminal_key varchar,
          ADD COLUMN IF NOT EXISTS shopify_edit_terminal_strategy varchar,
          ADD COLUMN IF NOT EXISTS shopify_edit_terminal_reason text,
          ADD COLUMN IF NOT EXISTS shopify_edit_terminal_at timestamp,
          ADD COLUMN IF NOT EXISTS shopify_refund_terminal_ids text
        """
    )
