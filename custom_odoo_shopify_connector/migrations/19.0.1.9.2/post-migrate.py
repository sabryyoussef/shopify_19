import logging

_logger = logging.getLogger(__name__)

OPEN_STATES = ("pending", "processing")
SUPERSEDED_NOTE = (
    "Superseded by open line %s: duplicate open job for the same store/product "
    "closed by migration 19.0.1.9.2 (not processed; the surviving line re-imports "
    "the product)."
)


def plan_open_duplicate_resolution(rows):
    """Pure helper: decide which open queue lines to close.

    ``rows``: iterable of (id, store_id, shopify_product_id, state) for OPEN
    lines. Lines with an empty store or product are ignored (the partial
    unique index treats NULLs as distinct, so they never conflict).

    Rule, per (store_id, shopify_product_id) key:
    - survivor = a 'processing' line if any (it may be claimed by a worker),
      otherwise any 'pending' line; ties are broken by the highest id (the
      most recently enqueued job). Line payload fields are informational only:
      processing re-fetches the product from Shopify by shopify_product_id.
    - every other open line of the key is superseded by the survivor.

    Returns a list of (loser_id, survivor_id) sorted by loser_id.
    """
    best = {}
    members = {}
    for line_id, store_id, product_id, state in rows or []:
        if state not in OPEN_STATES or not store_id or not product_id:
            continue
        key = (store_id, product_id)
        rank = (state == "processing", line_id)
        members.setdefault(key, []).append(line_id)
        if key not in best or rank > best[key][0]:
            best[key] = (rank, line_id)
    plan = []
    for key, ids in members.items():
        survivor = best[key][1]
        plan.extend((line_id, survivor) for line_id in ids if line_id != survivor)
    return sorted(plan)


def _open_duplicate_rows(cr):
    cr.execute(
        """
        SELECT l.id, l.store_id, l.shopify_product_id, l.state
        FROM shopify_product_queue_line l
        JOIN (
            SELECT store_id, shopify_product_id
            FROM shopify_product_queue_line
            WHERE state IN %s
              AND store_id IS NOT NULL
              AND shopify_product_id IS NOT NULL
            GROUP BY store_id, shopify_product_id
            HAVING count(*) > 1
        ) d ON d.store_id = l.store_id AND d.shopify_product_id = l.shopify_product_id
        WHERE l.state IN %s
        ORDER BY l.store_id, l.shopify_product_id, l.id
        """,
        (OPEN_STATES, OPEN_STATES),
    )
    return cr.fetchall()


def dedupe_open_queue_lines(cr):
    """Close redundant open duplicate lines (idempotent; never deletes rows).

    Losers get state 'done' (the state the connector itself uses to close
    unprocessed lines, e.g. "Set to completed") plus an audit note prepended
    to ``message``. 'failed' is deliberately not used: "Retry Failed" would
    reopen them and collide with the unique index. Returns the number of
    closed lines.
    """
    plan = plan_open_duplicate_resolution(_open_duplicate_rows(cr))
    if not plan:
        _logger.info("migration 19.0.1.9.2: no duplicate open product queue lines")
        return 0
    by_survivor = {}
    for loser_id, survivor_id in plan:
        by_survivor.setdefault(survivor_id, []).append(loser_id)
    closed = 0
    for survivor_id in sorted(by_survivor):
        cr.execute(
            """
            UPDATE shopify_product_queue_line
            SET state = 'done',
                message = %s || COALESCE(E'\\n' || message, ''),
                claimed_at = NULL,
                claimed_by = NULL,
                heartbeat_at = NULL,
                next_retry_at = NULL
            WHERE id = ANY(%s) AND state IN %s
            """,
            (SUPERSEDED_NOTE % survivor_id, by_survivor[survivor_id], OPEN_STATES),
        )
        closed += cr.rowcount
    _logger.info(
        "migration 19.0.1.9.2: closed %s duplicate open product queue line(s) "
        "across %s store/product key(s); kept one open line per key",
        closed,
        len(by_survivor),
    )
    return closed


def ensure_open_unique_index(cr):
    cr.execute(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS shopify_product_queue_line_open_uniq
        ON shopify_product_queue_line (store_id, shopify_product_id)
        WHERE state IN ('pending', 'processing')
        """
    )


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
    # One open job per store + shopify product. Databases that predate the
    # enqueue-time "skip open product" guard can hold several open lines for
    # the same product; close the redundant ones first (see below), otherwise
    # the unique index cannot be created and the whole upgrade aborts.
    dedupe_open_queue_lines(cr)
    ensure_open_unique_index(cr)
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
