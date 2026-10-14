# -*- coding: utf-8 -*-
"""WP1 pre-migration (never deletes data).

1. Abort if data violates the new per-store uniqueness rules.
2. If the legacy global constraint ``sale_order_shopify_order_unique``
   (UNIQUE(shopify_order_id), from the pre-Odoo-19 ``_sql_constraints``)
   exists, first create the new per-store unique index, verify it is valid
   (pg_index.indisvalid / indisunique), and only then drop the legacy
   constraint. Any failure aborts the upgrade transaction.
All catalog queries are schema-qualified (pg_catalog, current_schema()).
"""
import logging

_logger = logging.getLogger(__name__)

LEGACY_CONSTRAINT = "sale_order_shopify_order_unique"
NEW_INDEX = "sale_order_shopify_order_store_uniq"
NEW_INDEX_SQL = (
    'CREATE UNIQUE INDEX IF NOT EXISTS "%s" ON "sale_order" '
    "(COALESCE(shopify_instance_id, 0), shopify_order_id) "
    "WHERE shopify_order_id IS NOT NULL AND shopify_order_id <> ''" % NEW_INDEX
)

SO_DUPES = """
    SELECT COALESCE(shopify_instance_id, 0), shopify_order_id, count(*), array_agg(id ORDER BY id)
      FROM sale_order
     WHERE shopify_order_id IS NOT NULL AND shopify_order_id <> ''
  GROUP BY 1, 2 HAVING count(*) > 1
"""
MAP_DUPES = """
    SELECT store_id, shopify_order_id, count(*), array_agg(id ORDER BY id)
      FROM shopify_order_map
  GROUP BY 1, 2 HAVING count(*) > 1
"""


class Wp1MigrationAbort(Exception):
    pass


def _table_exists(cr, name):
    cr.execute(
        """SELECT 1 FROM pg_catalog.pg_class c
             JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND c.relname = %s AND c.relkind IN ('r', 'p')""",
        (name,),
    )
    return bool(cr.fetchone())


def _column_exists(cr, table, column):
    cr.execute(
        """SELECT 1 FROM pg_catalog.pg_attribute a
             JOIN pg_catalog.pg_class c ON c.oid = a.attrelid
             JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND c.relname = %s
              AND a.attname = %s AND a.attnum > 0 AND NOT a.attisdropped""",
        (table, column),
    )
    return bool(cr.fetchone())


def legacy_constraint_exists(cr):
    cr.execute(
        """SELECT 1 FROM pg_catalog.pg_constraint k
             JOIN pg_catalog.pg_class c ON c.oid = k.conrelid
             JOIN pg_catalog.pg_namespace n ON n.oid = c.relnamespace
            WHERE n.nspname = current_schema() AND c.relname = 'sale_order'
              AND k.conname = %s""",
        (LEGACY_CONSTRAINT,),
    )
    return bool(cr.fetchone())


EXPECTED_EXPR = "COALESCE(shopify_instance_id, 0)"
# pg_get_expr() output for the partial predicate (varchar/text column variants)
EXPECTED_PREDICATES = {
    "((shopify_order_id IS NOT NULL) AND ((shopify_order_id)::text <> ''::text))",
    "((shopify_order_id IS NOT NULL) AND (shopify_order_id <> ''::text))",
}


def index_definition_problems(cr):
    """Return a list of mismatches between the existing NEW_INDEX and the
    exact expected definition (empty list == index matches and is usable)."""
    cr.execute(
        """SELECT x.indisunique, x.indisvalid, x.indisready, x.indnatts, x.indnkeyatts,
                  x.indkey::text, am.amname,
                  pg_catalog.pg_get_expr(x.indexprs, x.indrelid),
                  pg_catalog.pg_get_expr(x.indpred, x.indrelid),
                  pg_catalog.pg_get_indexdef(x.indexrelid),
                  (SELECT a.attnum FROM pg_catalog.pg_attribute a
                    WHERE a.attrelid = x.indrelid AND a.attname = 'shopify_order_id'
                      AND NOT a.attisdropped)
             FROM pg_catalog.pg_index x
             JOIN pg_catalog.pg_class i ON i.oid = x.indexrelid
             JOIN pg_catalog.pg_class t ON t.oid = x.indrelid
             JOIN pg_catalog.pg_namespace n ON n.oid = i.relnamespace
             JOIN pg_catalog.pg_namespace tn ON tn.oid = t.relnamespace
             JOIN pg_catalog.pg_am am ON am.oid = i.relam
            WHERE n.nspname = current_schema() AND tn.nspname = current_schema()
              AND t.relname = 'sale_order' AND i.relname = %s""",
        (NEW_INDEX,),
    )
    row = cr.fetchone()
    if not row:
        return ["index %s missing on %s.sale_order" % (NEW_INDEX, "current_schema()")]
    (uniq, valid, ready, natts, nkeyatts, indkey, amname, exprs, pred, indexdef, so_attnum) = row
    problems = []
    if not uniq:
        problems.append("not UNIQUE")
    if not valid:
        problems.append("indisvalid=false")
    if not ready:
        problems.append("indisready=false")
    if amname != "btree":
        problems.append("access method %s != btree" % amname)
    if natts != 2 or nkeyatts != 2:
        problems.append("expected 2 key columns, got natts=%s nkeyatts=%s" % (natts, nkeyatts))
    keys = (indkey or "").split()
    if keys != ["0", str(so_attnum)]:
        problems.append("key columns %s != [expression, shopify_order_id(attnum %s)]" % (keys, so_attnum))
    if exprs != EXPECTED_EXPR:
        problems.append("key expression %r != %r" % (exprs, EXPECTED_EXPR))
    if pred not in EXPECTED_PREDICATES:
        problems.append("partial predicate %r not in expected %s" % (pred, sorted(EXPECTED_PREDICATES)))
    if problems:
        problems.append("indexdef: %s" % indexdef)
    return problems


def new_index_is_valid(cr):
    return not index_definition_problems(cr)


def _abort(msg):
    msg = "WP1 uniqueness migration aborted (nothing was deleted): " + msg
    _logger.error(msg)
    raise Wp1MigrationAbort(msg)


def check_duplicates(cr):
    problems = []
    if _table_exists(cr, "sale_order") and _column_exists(cr, "sale_order", "shopify_order_id"):
        cr.execute(SO_DUPES)
        rows = cr.fetchall()
        if rows:
            problems.append("sale_order: %d duplicate (store, shopify_order_id) groups, e.g. ids %s" % (len(rows), rows[0][3]))
    if _table_exists(cr, "shopify_order_map"):
        cr.execute(MAP_DUPES)
        rows = cr.fetchall()
        if rows:
            problems.append("shopify_order_map: %d duplicate (store, shopify_order_id) groups, e.g. ids %s" % (len(rows), rows[0][3]))
    if problems:
        _abort("resolve duplicates first (see DEPLOY.md): " + "; ".join(problems))


def replace_legacy_constraint(cr):
    """Create + validate the per-store index, then drop the legacy global one."""
    if not (_table_exists(cr, "sale_order") and legacy_constraint_exists(cr)):
        _logger.info("WP1 pre-migrate: legacy constraint %s absent; nothing to replace", LEGACY_CONSTRAINT)
        return False
    if not _column_exists(cr, "sale_order", "shopify_instance_id"):
        _abort("sale_order.shopify_instance_id missing; cannot build %s" % NEW_INDEX)
    cr.execute(NEW_INDEX_SQL)
    problems = index_definition_problems(cr)
    if problems or not new_index_is_valid(cr):
        _abort("index %s is not valid or does not match the expected definition; legacy constraint %s kept: %s"
               % (NEW_INDEX, LEGACY_CONSTRAINT, "; ".join(problems) or "validation failed"))
    cr.execute('ALTER TABLE "sale_order" DROP CONSTRAINT "%s"' % LEGACY_CONSTRAINT)
    _logger.info("WP1 pre-migrate: %s validated, legacy constraint %s dropped", NEW_INDEX, LEGACY_CONSTRAINT)
    return True


def migrate(cr, version):
    check_duplicates(cr)
    replace_legacy_constraint(cr)
    _logger.info("WP1 pre-migrate: no duplicate Shopify orders/mappings found")
