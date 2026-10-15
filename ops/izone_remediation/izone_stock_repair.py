# -*- coding: utf-8 -*-
"""IZONE-STOCK-REPAIR v1 — historical delivered-but-not-deducted shipments.

Runs inside ``odoo-bin shell`` (launched by izone_stock_repair.sh). Parameters
come from environment variables set by the launcher:
  REPAIR_DB         expected database name (must equal env.cr.dbname)
  REPAIR_EXECUTE    "1" to write; anything else = dry-run (rolled back)
  REPAIR_APPROVAL   must equal REPAIR_DB to touch a production database
  REPAIR_LEDGER     CSV ledger output path
  REPAIR_ONLY       optional comma list of izone.shipment ids

Scope: izone.shipment with customer_delivered=True. Per shipment it makes the
warehouse deduction happen exactly once, dated now (no backdating), through
Odoo's own reservation + validation (standard AVCO/real-time valuation):
  * duplicate open customer-bound pickings are cancelled (frees the double
    reservation), one "keeper" picking is validated;
  * shipments whose handover (WH→Transit) is already done get their customer
    leg re-sourced from Transit, so Transit→Customer completes the flow;
  * pickings pointing at Transit while the order is delivered are redirected
    to the customer location (single WH→Customer move);
  * partial deliveries validate only the open remainder;
  * returns / unexpected shapes / insufficient stock are FLAGGED, never forced
    (no negative stock).
Idempotent: a chatter marker on the sale order + "no open pickings" check.
"""
import csv
import json
import os

from odoo import fields

TAG = "IZONE-STOCK-REPAIR-v1"
PRODUCTION_DATABASES = {"izone_fresh"}

db = os.environ.get("REPAIR_DB", "")
execute = os.environ.get("REPAIR_EXECUTE") == "1"
simulate = os.environ.get("REPAIR_SIMULATE") == "1"  # run the write path, always roll back
approval = os.environ.get("REPAIR_APPROVAL", "")
ledger_path = os.environ.get("REPAIR_LEDGER") or "/tmp/izone_stock_repair_ledger.csv"
only = [int(x) for x in (os.environ.get("REPAIR_ONLY") or "").split(",") if x.strip()]

if env.cr.dbname != db:
    raise SystemExit("REFUSED: connected db %r != --db %r" % (env.cr.dbname, db))
if env.cr.dbname in PRODUCTION_DATABASES and approval != env.cr.dbname:
    raise SystemExit("REFUSED: %s is production; requires --i-have-owner-approval %s" % (db, db))

env = env(context=dict(env.context, tracking_disable=False, mail_notrack=True, mail_create_nolog=True,
                       mail_notify_force_send=False, skip_sms=True))
Shipment = env["izone.shipment"].sudo()
customer_loc_default = env.ref("stock.stock_location_customers")
DONE = ("done",)
CLOSED = ("done", "cancel")


def is_customer(loc):
    return loc.usage == "customer"


def marker(shipment):
    return "%s:shipment=%s" % (TAG, shipment.id)


def already_marked(order, shipment):
    return bool(env["mail.message"].sudo().search_count([
        ("model", "=", "sale.order"), ("res_id", "=", order.id),
        ("body", "ilike", marker(shipment)),
    ]))


def qty_by_product(moves, field="quantity"):
    out = {}
    for m in moves:
        out[m.product_id.id] = out.get(m.product_id.id, 0.0) + m[field]
    return out


def storable_moves(moves):
    return moves.filtered(lambda m: m.product_id.is_storable)


def classify(shipment):
    order = shipment.sale_order_id
    pickings = (order.picking_ids | shipment.customer_picking_ids | shipment.handover_picking_ids
                | shipment.return_picking_ids)
    live = pickings.filtered(lambda p: p.state != "cancel")
    open_p = live.filtered(lambda p: p.state not in CLOSED)
    done_p = live.filtered(lambda p: p.state == "done")
    transit = shipment.transit_location_id or Shipment._transit_location(shipment.company_id)
    returns = live.filtered(lambda p: p.picking_type_code == "incoming" or p.izone_return_leg
                            or p.izone_return_receipt or p.izone_return_pickup or p.return_id)
    info = {
        "shipment_id": shipment.id, "order": order.name, "so_id": order.id,
        "lifecycle": shipment.lifecycle_state,
        "pickings": ";".join("%s:%s>%s:%s%s" % (p.id, p.location_id.complete_name, p.location_dest_id.complete_name,
                                                 p.state, ":LEG" if p.izone_customer_leg else (":HO" if p.izone_transit_handover else ""))
                             for p in live.sorted("id")),
    }
    done_to_customer = storable_moves(done_p.move_ids).filtered(lambda m: m.state == "done" and is_customer(m.location_dest_id))
    done_to_transit = storable_moves(done_p.move_ids).filtered(
        lambda m: m.state == "done" and m.location_dest_id == transit)
    info["done_to_customer_qty"] = sum(done_to_customer.mapped("quantity"))
    info["done_to_transit_qty"] = sum(done_to_transit.mapped("quantity"))
    if returns:
        return "FLAG_RETURN", info, None, None, None
    if not open_p:
        return "ALREADY_CORRECT" if done_to_customer else "FLAG_NO_PICKING", info, None, None, None
    legs = open_p.filtered(lambda p: p.izone_customer_leg)
    originals = open_p - legs
    if done_to_transit and not done_to_customer:
        # handover done (stock in Transit); finish Transit -> Customer once
        if not legs:
            return "FLAG_UNEXPECTED", info, None, None, None
        keeper = legs.sorted("id")[0]
        return "TRANSIT_TO_CUSTOMER", info, keeper, open_p - keeper, {"src": transit}
    if done_to_transit and done_to_customer:
        return "FLAG_UNEXPECTED", info, None, None, None
    sale_linked = originals.filtered(lambda p: any(m.sale_line_id for m in p.move_ids))
    keeper = (sale_linked or originals or legs).sorted("id")[0]
    action = "PARTIAL_REMAINDER" if done_to_customer else "DIRECT_WH_TO_CUSTOMER"
    return action, info, keeper, open_p - keeper, {}


def customer_location(order):
    partner = order.partner_shipping_id or order.partner_id
    loc = partner.property_stock_customer
    return loc if loc and loc.usage == "customer" else customer_loc_default


def reset_move_lines(picking):
    """Odoo 19 keeps *picked* move lines on unreserve. Historical failed
    validations left picked lines pointing at the wrong locations (e.g.
    Courier/Transit), so drop every non-done line and re-reserve from scratch."""
    moves = picking.move_ids.filtered(lambda m: m.state not in CLOSED)
    moves.write({"picked": False})
    lines = moves.move_line_ids.filtered(lambda l: l.state not in CLOSED)
    if lines:
        lines.unlink()
    picking.do_unreserve()


def relocate(picking, src=None, dest=None):
    reset_move_lines(picking)
    vals = {}
    if src and picking.location_id != src:
        vals["location_id"] = src.id
    if dest and picking.location_dest_id != dest:
        vals["location_dest_id"] = dest.id
    if vals:
        picking.write(vals)
        picking.move_ids.filtered(lambda m: m.state not in CLOSED).write(vals)


def execute_one(shipment, action, info, keeper, others, extra):
    order = shipment.sale_order_id
    cancelled = others
    for p in others:
        reset_move_lines(p)
    if others:
        others.action_cancel()
    dest = customer_location(order)
    relocate(keeper, src=extra.get("src"), dest=dest if not is_customer(keeper.location_dest_id) else None)
    # order edits left moves with 0 demand but a live reservation: never ship them
    zero = keeper.move_ids.filtered(lambda m: m.state not in CLOSED and m.product_uom_qty <= 0)
    if zero:
        zero._do_unreserve()
        zero._action_cancel()
        info["zero_demand_cancelled"] = len(zero)
    keeper.action_assign()
    moves = keeper.move_ids.filtered(lambda m: m.state not in CLOSED)
    for m in moves:
        if m.quantity > m.product_uom_qty:
            m.quantity = m.product_uom_qty
    short = [m for m in moves if m.product_id.is_storable and m.quantity + 1e-6 < m.product_uom_qty]
    if short:
        info["detail"] = "insufficient at %s: %s" % (keeper.location_id.complete_name, ", ".join(
            "%s need %s reserved %s" % (m.product_id.default_code or m.product_id.id, m.product_uom_qty, m.quantity)
            for m in short))
        return "FLAG_INSUFFICIENT_STOCK"
    for m in moves:
        if not m.product_id.is_storable:
            m.quantity = m.product_uom_qty
        bad = m.move_line_ids.filtered(
            lambda l: not l.location_id._child_of(m.location_id) or not l.location_dest_id._child_of(m.location_dest_id))
        if bad:
            info["detail"] = "move line locations differ from move %s" % m.id
            return "FLAG_LINE_LOCATION"
        m.picked = True
    res = keeper.with_context(skip_backorder=True, picking_ids_not_to_backorder=keeper.ids,
                              skip_immediate=True, skip_sms=True).button_validate()
    if keeper.state != "done":
        info["detail"] = "validate returned %s, state %s" % (type(res).__name__, keeper.state)
        return "FLAG_VALIDATE_FAILED"
    done_lines = keeper.move_ids.move_line_ids.filtered(lambda l: l.state == "done")
    if any(l.location_dest_id.usage != "customer" for l in done_lines):
        info["detail"] = "done move line not to a customer location"
        return "FLAG_LINE_LOCATION"
    over = [l for l in order.order_line if l.product_id.is_storable
            and l.qty_delivered > l.product_uom_qty + 1e-6]
    if over:
        info["detail"] = "over-delivery on lines %s" % [l.id for l in over]
        return "FLAG_OVER_DELIVERY"
    if keeper not in shipment.customer_picking_ids:
        shipment.customer_picking_ids = [(4, keeper.id)]
    vals = {}
    if shipment.lifecycle_state != "delivered_to_customer":
        vals["lifecycle_state"] = "delivered_to_customer"
    if vals:
        shipment.write(vals)
    info["validated_picking"] = keeper.id
    info["cancelled_pickings"] = ",".join(str(i) for i in cancelled.ids)
    info["deducted_qty"] = sum(storable_moves(keeper.move_ids).mapped("quantity"))
    info["source"] = keeper.location_id.complete_name
    info["valuation_value"] = round(sum(keeper.move_ids.mapped("value")), 2) if "value" in keeper.move_ids._fields else ""
    order.message_post(body="%s validated picking %s (%s→%s, qty %s, dated %s); cancelled duplicates %s; "
                            "action %s. No backdating." % (
                                marker(shipment), keeper.name, keeper.location_id.complete_name,
                                keeper.location_dest_id.complete_name, info["deducted_qty"],
                                fields.Datetime.now(), cancelled.mapped("name") or "-", action),
                       message_type="comment", subtype_xmlid="mail.mt_note")
    return "REPAIRED"


def internal_totals():
    """Global on-hand per internal/transit location (safety net)."""
    env.cr.execute("""SELECT q.location_id, COALESCE(SUM(q.quantity), 0) FROM stock_quant q
                      JOIN stock_location l ON l.id = q.location_id
                      WHERE l.usage IN ('internal', 'transit') GROUP BY q.location_id""")
    return dict(env.cr.fetchall())


start_totals = internal_totals()
domain = [("customer_delivered", "=", True)]
if only:
    domain.append(("id", "in", only))
shipments = Shipment.search(domain, order="id")
rows = []
summary = {}
plans = []
for shipment in shipments:
    order = shipment.sale_order_id
    if already_marked(order, shipment):
        info = {"shipment_id": shipment.id, "order": order.name, "so_id": order.id,
                "lifecycle": shipment.lifecycle_state}
        plans.append((shipment, "ALREADY_REPAIRED", info, None, None, None))
        continue
    action, info, keeper, others, extra = classify(shipment)
    if keeper:
        info["planned_keeper"] = keeper.id
        info["planned_cancel"] = ",".join(str(i) for i in others.ids)
        info["planned_qty"] = sum(storable_moves(keeper.move_ids.filtered(
            lambda m: m.state not in CLOSED and m.product_uom_qty > 0)).mapped("product_uom_qty"))
    plans.append((shipment, action, info, keeper, others, extra))

if execute or simulate:
    # pass 1: release stale/duplicate reservations of every planned shipment so
    # that later shipments can reserve stock the earlier ones were holding
    released = 0
    for shipment, action, info, keeper, others, extra in plans:
        if keeper:
            for picking in keeper | others:
                released += len(picking.move_ids.move_line_ids.filtered(lambda l: l.state not in CLOSED))
                reset_move_lines(picking)
    print("PASS1_RELEASED_MOVE_LINES=%s" % released)

for shipment, action, info, keeper, others, extra in plans:
    status = "PLAN" if keeper else "SKIP"
    if keeper and (execute or simulate):
        try:
            with env.cr.savepoint():
                status = execute_one(shipment, action, info, keeper, others, extra)
                if status != "REPAIRED":
                    raise RuntimeError(status)
        except RuntimeError as exc:
            status = str(exc)
        except Exception as exc:  # noqa: BLE001
            status = "FLAG_ERROR"
            info["detail"] = repr(exc)[:300]
    info["action"] = action
    info["status"] = status
    rows.append(info)
    summary.setdefault((action, status), 0)
    summary[(action, status)] += 1

cols = ["shipment_id", "so_id", "order", "lifecycle", "action", "status", "planned_keeper", "planned_cancel",
        "planned_qty", "validated_picking", "cancelled_pickings", "deducted_qty", "source", "valuation_value",
        "zero_demand_cancelled", "done_to_customer_qty", "done_to_transit_qty", "pickings", "detail"]
with open(ledger_path, "w", newline="") as fh:
    w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
    w.writeheader()
    for r in rows:
        w.writerow(r)
mode = "EXECUTE" if execute and not simulate else ("SIMULATE" if simulate else "DRY-RUN")
print("MODE=%s DB=%s SHIPMENTS=%s LEDGER=%s" % (mode, db, len(rows), ledger_path))
print("TOTAL_PLANNED_QTY=%s TOTAL_DEDUCTED_QTY=%s TOTAL_VALUE=%s" % (
    sum(float(r.get("planned_qty") or 0) for r in rows),
    sum(float(r.get("deducted_qty") or 0) for r in rows),
    round(sum(float(r.get("valuation_value") or 0) for r in rows), 2)))
for (a, s), n in sorted(summary.items()):
    print("SUMMARY %s %s %s" % (a, s, n))
env.flush_all()
end_totals = internal_totals()
grown = {loc: (start_totals.get(loc, 0), qty) for loc, qty in end_totals.items()
         if qty > start_totals.get(loc, 0) + 1e-6}
if grown:
    print("SAFETY_ABORT: on-hand grew at internal locations %s — rolling back everything" % grown)
    env.cr.rollback()
    raise SystemExit(4)
print("SAFETY_OK: no internal/transit location gained stock; total internal delta %s" % round(
    sum(end_totals.values()) - sum(start_totals.values()), 4))
if execute and not simulate:
    env.cr.commit()
    print("COMMITTED")
else:
    env.cr.rollback()
    print("ROLLED BACK (%s)" % mode.lower())
