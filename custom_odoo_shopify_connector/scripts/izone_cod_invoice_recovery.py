#!/usr/bin/env python3
"""COD invoice recovery on TEST — dry-run by default.

Classifies orders with missing invoices, syncs recorded customer delivery
from stock evidence only, then triggers invoice-on-delivery workflow.
"""
from __future__ import annotations

import argparse
import json
import logging

_logger = logging.getLogger(__name__)


def _eligible_orders(env, limit=None):
    Order = env["sale.order"]
    domain = [
        ("shopify_order_id", "!=", False),
        ("shopify_payment_gateway", "=", "Cash on Delivery (COD)"),
        ("invoice_status", "=", "to invoice"),
        ("state", "in", ("sale", "done")),
    ]
    orders = Order.search(domain, order="id")
    Shipment = env["izone.shipment"]
    out = []
    for order in orders:
        row = {
            "id": order.id,
            "name": order.name,
            "eligible_invoice_recovery": False,
            "reason": "",
            "classification": "unknown",
        }
        if order.invoice_ids.filtered(lambda m: m.move_type == "out_invoice" and m.state != "cancel"):
            row["classification"] = "has_invoice"
            row["reason"] = "already_has_invoice"
            out.append(row)
            continue
        if not Shipment._stock_evidence_direct_customer_delivery(order):
            if order.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing" and p.state == "done"
            ):
                row["classification"] = "dispatched_not_customer_proven"
                row["reason"] = "no_stock_evidence_to_customer"
            else:
                row["classification"] = "not_dispatched"
                row["reason"] = "no_outgoing_done"
            out.append(row)
            continue
        if order.state == "cancel":
            row["classification"] = "cancelled"
            row["reason"] = "order_cancelled"
            out.append(row)
            continue
        row["classification"] = "confirmed_customer_delivery_stock"
        row["eligible_invoice_recovery"] = True
        row["reason"] = "stock_evidence_customer"
        out.append(row)
        if limit and len([r for r in out if r["eligible_invoice_recovery"]]) >= limit:
            break
    return out


def _summarize(rows):
    summary = {"total": len(rows), "by_classification": {}, "eligible_count": 0, "estimated_invoice_total": 0.0}
    Order = None
    for row in rows:
        cls_name = row.get("classification") or "unknown"
        summary["by_classification"][cls_name] = summary["by_classification"].get(cls_name, 0) + 1
        if row.get("eligible_invoice_recovery"):
            summary["eligible_count"] += 1
    return summary


def run(env, dry_run=True, limit=5, order_names=None, full_scan=False):
    from odoo.addons.custom_odoo_shopify_connector.services.order_import_service import (
        OrderImportService,
    )

    if order_names:
        orders = env["sale.order"].search([("name", "in", order_names)])
        rows = []
        Shipment = env["izone.shipment"]
        for order in orders:
            rows.append(
                {
                    "id": order.id,
                    "name": order.name,
                    "eligible_invoice_recovery": Shipment._stock_evidence_direct_customer_delivery(
                        order
                    ),
                    "classification": "manual_selection",
                    "reason": "by_name",
                }
            )
    else:
        scan_limit = None if full_scan or (dry_run and limit is None) else limit
        rows = _eligible_orders(env, limit=scan_limit if not full_scan else None)
        if not dry_run and limit:
            rows = [r for r in rows if r["eligible_invoice_recovery"]][:limit]

    eligible_ids = [r["id"] for r in rows if r.get("eligible_invoice_recovery")]
    estimated_total = 0.0
    if eligible_ids:
        orders = env["sale.order"].browse(eligible_ids)
        for order in orders:
            estimated_total += sum(order.order_line.mapped("price_total"))

    report = {
        "dry_run": dry_run,
        "orders": rows,
        "summary": _summarize(rows),
        "estimated_invoice_total": round(estimated_total, 2),
        "applied": [],
        "skipped": [],
    }
    if dry_run:
        _logger.info("Dry-run complete: %s rows", len(rows))
        return report

    Import = OrderImportService(env)
    Shipment = env["izone.shipment"]
    for row in rows:
        if not row.get("eligible_invoice_recovery"):
            report["skipped"].append(row)
            continue
        order = env["sale.order"].browse(row["id"])
        store = order.shopify_instance_id
        if not store:
            row["reason"] = "no_shopify_store"
            report["skipped"].append(row)
            continue
        Shipment.sync_recorded_customer_delivery_from_stock(order, source="recovery_script")
        fin_status = "paid" if (order.shopify_order_id or "").startswith("paid") else "pending"
        ok = Import.trigger_invoice_on_delivery(
            order, store, financial_status=fin_status
        )
        row["invoiced"] = bool(ok)
        report["applied"].append(row)
    return report


def main():
    parser = argparse.ArgumentParser(description="IZONE COD invoice recovery (TEST)")
    parser.add_argument("--dry-run", action="store_true", default=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--limit", type=int, default=5)
    parser.add_argument("--full-scan", action="store_true", help="Classify all matching COD orders (dry-run).")
    parser.add_argument("--order", action="append", dest="orders")
    parser.add_argument("-c", "--config", default="/etc/odoo-training.conf")
    parser.add_argument("-d", "--database", default="odoo_test")
    args = parser.parse_args()
    dry_run = not args.apply

    import odoo
    from odoo.tools import config

    config.parse_config(["-c", args.config, "-d", args.database])
    odoo.tools.config["db_name"] = args.database
    registry = odoo.registry(args.database)
    with registry.cursor() as cr:
        env = odoo.api.Environment(cr, odoo.SUPERUSER_ID, {})
        eff_limit = None if args.full_scan else args.limit
        report = run(
            env,
            dry_run=dry_run,
            limit=eff_limit,
            order_names=args.orders,
            full_scan=args.full_scan,
        )
        if not dry_run:
            cr.commit()
        print(json.dumps(report, indent=2, default=str))


if __name__ == "__main__":
    main()