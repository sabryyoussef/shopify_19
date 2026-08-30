def migrate(cr, version):
    # Queue line claim/retry columns
    cr.execute(
        """
        ALTER TABLE shopify_product_queue_line
          ADD COLUMN IF NOT EXISTS store_id integer,
          ADD COLUMN IF NOT EXISTS claimed_at timestamp,
          ADD COLUMN IF NOT EXISTS claimed_by varchar,
          ADD COLUMN IF NOT EXISTS heartbeat_at timestamp,
          ADD COLUMN IF NOT EXISTS retry_count integer DEFAULT 0,
          ADD COLUMN IF NOT EXISTS max_retries integer DEFAULT 5,
          ADD COLUMN IF NOT EXISTS last_error text,
          ADD COLUMN IF NOT EXISTS next_retry_at timestamp
        """
    )
    cr.execute(
        """
        UPDATE shopify_product_queue_line l
        SET store_id = q.store_id
        FROM shopify_product_queue q
        WHERE l.queue_id = q.id AND l.store_id IS NULL
        """
    )
    cr.execute(
        """
        CREATE INDEX IF NOT EXISTS shopify_product_queue_line_store_state_idx
        ON shopify_product_queue_line (store_id, state)
        """
    )
    # One open job per store + shopify product
    cr.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS shopify_product_queue_line_open_uniq
        ON shopify_product_queue_line (store_id, shopify_product_id)
        WHERE state IN ('pending', 'processing')
        """
    )
    # Store incremental cursor + controls
    cr.execute(
        """
        ALTER TABLE shopify_store
          ADD COLUMN IF NOT EXISTS last_product_sync_at timestamp,
          ADD COLUMN IF NOT EXISTS product_sync_overlap_minutes integer DEFAULT 10,
          ADD COLUMN IF NOT EXISTS product_claim_ttl_minutes integer DEFAULT 20,
          ADD COLUMN IF NOT EXISTS product_max_retries integer DEFAULT 5
        """
    )
    # Bootstrap cursor so first incremental cron does not full-scan.
    cr.execute(
        """
        UPDATE shopify_store
        SET last_product_sync_at = (NOW() AT TIME ZONE 'UTC') - INTERVAL '1 minute'
        WHERE active IS TRUE AND last_product_sync_at IS NULL
        """
    )
