import logging
import os
import socket
import time
from datetime import timedelta

from odoo import fields

from ..models.license_mixin import license_is_active_strict, trial_batch_limit
from .product_service import ProductService
from .queue_line_guard import is_open_line_conflict
from .review_errors import failure_vals, review_code

try:
    from psycopg2.errors import SerializationFailure
except ImportError:  # pragma: no cover
    SerializationFailure = None

_logger = logging.getLogger(__name__)

_SERIALIZATION_RETRIES = 3
_SERIALIZATION_BACKOFF_SEC = 0.2
_FAILURE_MESSAGE_MAX_LEN = 8192
_CLAIM_BATCH_SIZE = 1  # claim one line at a time for crash-safe recovery


def _is_serialization_failure(exc):
    stack = [exc]
    seen = set()
    while stack:
        cur = stack.pop()
        if cur is None or id(cur) in seen:
            continue
        seen.add(id(cur))
        if SerializationFailure is not None and isinstance(cur, SerializationFailure):
            return True
        if type(cur).__name__ == "SerializationFailure":
            return True
        msg = str(cur)
        if "could not serialize access" in msg:
            return True
        stack.append(getattr(cur, "__cause__", None))
        stack.append(getattr(cur, "__context__", None))
    return False


def _invalidate_env_after_rollback(env):
    inval = getattr(env, "invalidate_all", None)
    if callable(inval):
        inval()
        return
    clear = getattr(env, "clear", None)
    if callable(clear):
        clear()


def _shopify_datetime(dt):
    if not dt:
        return None
    return fields.Datetime.to_string(dt).replace(" ", "T") + "Z"


def _worker_id():
    return "%s:%s" % (socket.gethostname(), os.getpid())



def _maybe_commit(env):
    """Commit outside unit tests (TransactionCase forbids cr.commit)."""
    try:
        from odoo.tools import config
        if config.get("test_enable") or config.get("test_file"):
            return
    except Exception:
        pass
    # Detect Odoo test-mode cursor where commit is replaced by forbidden()
    commit = getattr(env.cr, "commit", None)
    if commit and getattr(commit, "__name__", "") == "forbidden":
        return
    env.cr.commit()


class ProductQueueService:
    """Shopify -> Odoo product queue (batch queue + crash-safe lines)."""

    def __init__(self, env):
        self.env = env

    def _build_product_params(self, import_based_on, from_date, to_date):
        params = {}
        if import_based_on == "create_date":
            min_key, max_key = "created_at_min", "created_at_max"
        else:
            min_key, max_key = "updated_at_min", "updated_at_max"
        if from_date:
            params[min_key] = _shopify_datetime(from_date)
        if to_date:
            params[max_key] = _shopify_datetime(to_date)
        return params

    def _fetch_products(self, store, import_based_on, from_date, to_date):
        api_client = store._get_api_client()
        params = self._build_product_params(import_based_on, from_date, to_date)
        get_all = getattr(api_client, "get_products_all", None)
        if callable(get_all):
            return get_all(**params)
        return api_client.get_products(**params)

    def _open_product_ids(self, store):
        self.env.cr.execute(
            """
            SELECT DISTINCT shopify_product_id
            FROM shopify_product_queue_line
            WHERE store_id = %s AND state IN ('pending', 'processing')
            """,
            (store.id,),
        )
        return {row[0] for row in self.env.cr.fetchall() if row[0]}

    def _create_queue(self, store, import_based_on, from_date, to_date):
        return self.env["shopify.product.queue"].create(
            {
                "store_id": store.id,
                "import_based_on": import_based_on or "update_date",
                "from_date": from_date,
                "to_date": to_date,
            }
        )

    def _enqueue_products(self, store, products, import_based_on, from_date, to_date):
        """Create a queue and pending lines, skipping products that already have open jobs."""
        Queue = self.env["shopify.product.queue"]
        Line = self.env["shopify.product.queue.line"]
        queue = self._create_queue(store, import_based_on, from_date, to_date)
        open_ids = self._open_product_ids(store)
        default_max = store.product_max_retries or 5
        line_vals = []
        skipped = 0
        for product in products or []:
            vals = self._build_queue_line_vals(queue.id, product, default_max)
            if not vals:
                continue
            pid = vals["shopify_product_id"]
            if pid in open_ids:
                skipped += 1
                continue
            open_ids.add(pid)
            line_vals.append(vals)
        if line_vals:
            # A concurrent enqueue may commit an open line for the same product
            # after _open_product_ids() ran; the unique index rejects it and the
            # guarded create skips just that line (no transaction rollback).
            _created, conflicts = self._create_lines_guarded(line_vals)
            skipped += conflicts
        _logger.info(
            "Product enqueue store=%s products=%s created=%s skipped_open=%s",
            store.id,
            len(products or []),
            len(queue.line_ids),
            skipped,
        )
        return queue

    def enqueue_products_by_date(self, store, import_based_on, from_date, to_date):
        products = self._fetch_products(store, import_based_on, from_date, to_date)
        return self._enqueue_products(store, products, import_based_on, from_date, to_date)

    def enqueue_products_full(self, store):
        """Manual FULL reconciliation: entire catalog."""
        products = self._fetch_products(store, "update_date", False, False)
        return self._enqueue_products(store, products, "update_date", False, False)

    def enqueue_products_incremental(self, store):
        """Incremental sync using updated_at_min + overlap window + cursor.

        Cursor advances to *now* only after the fetch+enqueue succeeds.
        The overlap window prevents timestamp-boundary misses on the next run.
        Restart/retry cannot skip changes: failed enqueue leaves the cursor
        unchanged (caller must not advance on exception).
        """
        overlap = store.product_sync_overlap_minutes or store.poll_overlap_minutes or 10
        now = fields.Datetime.now()
        cursor = store.last_product_sync_at
        if not cursor:
            # Bootstrap: catalog already reconciled in Phase 3 — set cursor, no jobs.
            store.last_product_sync_at = now
            _maybe_commit(self.env)
            _logger.info(
                "Product incremental bootstrap store=%s cursor=%s (no enqueue)",
                store.id,
                now,
            )
            return self._create_queue(store, "update_date", now, now)

        from_date = cursor - timedelta(minutes=overlap)
        products = self._fetch_products(store, "update_date", from_date, False)
        queue = self._enqueue_products(store, products, "update_date", from_date, False)
        # Advance only after successful enqueue. Overlap covers clock skew / boundary.
        store.last_product_sync_at = now
        _maybe_commit(self.env)
        _logger.info(
            "Product incremental store=%s from=%s products=%s jobs=%s cursor=%s",
            store.id,
            from_date,
            len(products or []),
            len(queue.line_ids),
            now,
        )
        return queue

    def fetch_products_into_queue(self, queue, from_date=None, to_date=None):
        queue.ensure_one()
        store = queue.store_id
        import_based_on = queue.import_based_on or "update_date"
        from_date = from_date or queue.from_date
        to_date = to_date or queue.to_date
        products = self._fetch_products(store, import_based_on, from_date, to_date)
        Line = self.env["shopify.product.queue.line"]
        existing_ids = set(queue.line_ids.mapped("shopify_product_id"))
        open_ids = self._open_product_ids(store)
        default_max = store.product_max_retries or 5
        added = 0
        line_vals = []
        for product in products or []:
            vals = self._build_queue_line_vals(queue.id, product, default_max)
            if not vals:
                continue
            pid = vals["shopify_product_id"]
            if pid in existing_ids or pid in open_ids:
                continue
            line_vals.append(vals)
            existing_ids.add(pid)
            open_ids.add(pid)
            added += 1
        if line_vals:
            created, _conflicts = self._create_lines_guarded(line_vals)
            added = len(created)
        return added

    def _create_lines_guarded(self, line_vals):
        """Create product queue lines, skipping open-line index conflicts.

        Under Odoo's REPEATABLE READ snapshot a concurrent transaction can commit
        an open line for the same (store, product) after our pre-check, so the
        pre-check alone cannot prevent duplicates; the partial unique index
        ``shopify_product_queue_line_open_uniq`` is the real guard. The batch is
        inserted in one savepoint; only if the index rejects it are the lines
        retried one by one, each in its own savepoint. Only that index's
        UniqueViolation is treated as "already queued"; every other error is
        re-raised. Returns ``(created_lines, skipped_count)``.
        """
        Line = self.env["shopify.product.queue.line"]
        if not line_vals:
            return Line, 0
        # store_id is a stored related field written at flush time, so the
        # index may only fire when the savepoint flushes on exit: count records
        # only after their savepoint closed successfully.
        try:
            with self.env.cr.savepoint():
                lines = Line.create(line_vals)
            return lines, 0
        except Exception as err:
            if not is_open_line_conflict(err):
                raise
        created = Line
        skipped = 0
        for vals in line_vals:
            try:
                with self.env.cr.savepoint():
                    line = Line.create(vals)
                created |= line
            except Exception as err:
                if not is_open_line_conflict(err):
                    raise
                skipped += 1
                _logger.info(
                    "Skip product %s: an open queue line already exists (concurrent enqueue).",
                    vals.get("shopify_product_id"),
                )
        return created, skipped

    def _build_queue_line_vals(self, queue_id, product, max_retries=5):
        variants = product.get("variants") or []
        variant = variants[0] if variants else {}
        sku = variant.get("sku") or ""
        price = ProductService(self.env)._to_float(variant.get("price"), default=0.0)
        shopify_product_id = str(product.get("id") or "")
        if not shopify_product_id:
            return False
        return {
            "queue_id": queue_id,
            "shopify_product_id": shopify_product_id,
            "shopify_sku": sku,
            "title": product.get("title") or "",
            "price": price,
            "state": "pending",
            "max_retries": max_retries,
            "retry_count": 0,
        }

    def recover_stale_claims(self, store=None):
        """Requeue or fail processing lines whose claim heartbeat exceeded TTL."""
        Line = self.env["shopify.product.queue.line"]
        domain = [("state", "=", "processing")]
        if store:
            domain.append(("store_id", "=", store.id))
        now = fields.Datetime.now()
        recovered = 0
        failed = 0
        for line in Line.search(domain):
            store_rec = line.store_id or (line.queue_id.store_id if line.queue_id else False)
            ttl = (store_rec.product_claim_ttl_minutes if store_rec else 20) or 20
            anchor = line.heartbeat_at or line.claimed_at or line.write_date
            if not anchor:
                continue
            age = now - fields.Datetime.to_datetime(anchor)
            if age < timedelta(minutes=ttl):
                continue
            max_retries = line.max_retries or (store_rec.product_max_retries if store_rec else 5) or 5
            msg = "Stale claim recovered after %s minutes without heartbeat." % ttl
            if (line.retry_count or 0) < max_retries:
                line.write(
                    {
                        "state": "pending",
                        "claimed_at": False,
                        "claimed_by": False,
                        "heartbeat_at": False,
                        "retry_count": (line.retry_count or 0) + 1,
                        "last_error": msg,
                        "message": msg,
                        "next_retry_at": now,
                    }
                )
                recovered += 1
            else:
                line.write(
                    {
                        "state": "failed",
                        "claimed_at": False,
                        "claimed_by": False,
                        "heartbeat_at": False,
                        "last_error": msg,
                        "message": "%s Max retries (%s) exceeded." % (msg, max_retries),
                    }
                )
                failed += 1
        if recovered or failed:
            _maybe_commit(self.env)
            _logger.info(
                "Stale claim recovery recovered=%s failed=%s", recovered, failed
            )
        return recovered, failed

    def process_queue(self, queue):
        """Process pending lines with one-at-a-time crash-safe claims."""
        license_ok = license_is_active_strict(self.env)
        processed = 0
        while True:
            pending_lines = self._claim_pending_lines(queue, limit=_CLAIM_BATCH_SIZE)
            line_ids = list(pending_lines.ids)
            if not line_ids:
                break
            if not license_ok:
                time.sleep(1)
            _maybe_commit(self.env)
            _invalidate_env_after_rollback(self.env)

            Line = self.env["shopify.product.queue.line"]
            for line_id in line_ids:
                line = Line.browse(line_id)
                try:
                    self._heartbeat(line)
                    self._process_line_with_retry(line)
                    _maybe_commit(self.env)
                    _invalidate_env_after_rollback(self.env)
                    processed += 1
                except Exception as err:
                    self._record_line_failure(line_id, err)
                    _maybe_commit(self.env)
                    _invalidate_env_after_rollback(self.env)
        return processed

    def _claim_pending_lines(self, queue, limit=_CLAIM_BATCH_SIZE):
        worker = _worker_id()
        now = fields.Datetime.now()
        # Ensure ORM writes (state transitions) are visible to FOR UPDATE SQL.
        self.env.flush_all()
        self.env.cr.execute(
            """
            WITH picked AS (
                SELECT id
                FROM shopify_product_queue_line
                WHERE queue_id = %s
                  AND state = 'pending'
                  AND (next_retry_at IS NULL OR next_retry_at <= %s)
                ORDER BY id ASC
                FOR UPDATE SKIP LOCKED
                LIMIT %s
            )
            UPDATE shopify_product_queue_line l
            SET state = 'processing',
                claimed_at = %s,
                claimed_by = %s,
                heartbeat_at = %s
            FROM picked
            WHERE l.id = picked.id
            RETURNING l.id
            """,
            (queue.id, now, limit, now, worker, now),
        )
        line_ids = [row[0] for row in self.env.cr.fetchall()]
        lines = self.env["shopify.product.queue.line"].browse(line_ids)
        lines.invalidate_recordset()
        return lines

    def _heartbeat(self, line):
        line.write({"heartbeat_at": fields.Datetime.now()})

    def _record_line_failure(self, line_id, error):
        self.env.cr.rollback()
        _invalidate_env_after_rollback(self.env)
        msg = str(error)
        if len(msg) > _FAILURE_MESSAGE_MAX_LEN:
            msg = msg[: _FAILURE_MESSAGE_MAX_LEN - 3] + "..."
        line = self.env["shopify.product.queue.line"].browse(line_id)
        store = line.store_id
        max_retries = line.max_retries or (store.product_max_retries if store else 5) or 5
        retry_count = (line.retry_count or 0) + 1
        vals = {
            "image_import_state": "failed",
            "last_error": msg,
            "message": msg,
            "claimed_at": False,
            "claimed_by": False,
            "heartbeat_at": False,
            "retry_count": retry_count,
        }
        code = review_code(msg)
        state, needs_review, retry = failure_vals(msg, retry_count, max_retries, code)
        vals["state"] = state
        if "needs_review" in line._fields:
            vals["needs_review"] = needs_review
            vals["review_reason"] = code or False
        if retry:
            # Exponential backoff minutes: 1,2,4...
            backoff = min(60, 2 ** max(retry_count - 1, 0))
            vals["next_retry_at"] = fields.Datetime.now() + timedelta(minutes=backoff)
        line.write(vals)

    def _process_line_with_retry(self, line):
        last_error = None
        for attempt in range(_SERIALIZATION_RETRIES):
            try:
                self._process_line(line)
                return
            except Exception as err:
                last_error = err
                if not _is_serialization_failure(err):
                    raise
                _logger.warning(
                    "Shopify product queue line %s: serialization conflict (attempt %s/%s)",
                    line.id,
                    attempt + 1,
                    _SERIALIZATION_RETRIES,
                )
                self.env.cr.rollback()
                _invalidate_env_after_rollback(self.env)
                line = self.env["shopify.product.queue.line"].browse(line.id)
                time.sleep(_SERIALIZATION_BACKOFF_SEC * (attempt + 1))
        raise last_error

    def _process_line(self, line):
        queue = line.queue_id
        store = queue.store_id
        api_client = store._get_api_client()
        product_response = api_client.get_product_by_id(line.shopify_product_id)
        product_payload = product_response.get("product") or product_response
        product_service = ProductService(self.env)
        import_result = product_service.import_shopify_product(product_payload, store) or {}
        image_state = import_result.get("image_import_state") or "skipped"
        image_message = import_result.get("image_import_message") or ""
        message = "Processed successfully."
        if import_result.get("skipped_non_canonical"):
            message = "Skipped non-canonical mapping."
        if image_message:
            message = "%s Image: %s" % (message, image_message)
        line.write(
            {
                "state": "done",
                "image_import_state": image_state,
                "message": message,
                "claimed_at": False,
                "claimed_by": False,
                "heartbeat_at": False,
                "last_error": False,
                "needs_review": False,
                "review_reason": False,
            }
        )

    def process_draft_queues(self):
        self.recover_stale_claims()
        Queue = self.env["shopify.product.queue"]
        queues_with_pending = Queue.search(
            [("line_ids.state", "=", "pending")], order="create_date asc"
        )
        license_ok = license_is_active_strict(self.env)
        if not license_ok:
            queues_with_pending = queues_with_pending[: trial_batch_limit()]
        for queue in queues_with_pending:
            if not license_ok:
                time.sleep(1)
            self.process_queue(queue)
