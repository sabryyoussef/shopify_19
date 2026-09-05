#!/usr/bin/env python3
"""Phase A discount backfill dry-run (read-only by default).

Run via odoo-bin shell so the registry bootstrap matches the server:

  sudo -u odoo /opt/odoo/venv/bin/python3 /opt/odoo/odoo/odoo-bin shell \\
    -c /etc/odoo.conf -d odoo_test --no-http < this_file

Or:

  sudo -u odoo ODOO_DISCOUNT_BACKFILL=1 /opt/odoo/venv/bin/python3 \\
    /opt/odoo/odoo/odoo-bin shell -c /etc/odoo.conf -d odoo_test --no-http \\
    < /opt/odoo/custom-addons/shopify_19/custom_odoo_shopify_connector/scripts/discount_backfill_dry_run.py
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path

APPLY = os.environ.get("ODOO_DISCOUNT_BACKFILL_APPLY", "").lower() in ("1", "true", "yes")
LIMIT = int(os.environ.get("ODOO_DISCOUNT_BACKFILL_LIMIT", "0") or 0)
OUT = Path(
    os.environ.get(
        "ODOO_DISCOUNT_BACKFILL_OUT",
        "/root/plans/_discount_evidence/backfill_dry_run_report.json",
    )
)

report = {
    "ts_utc": datetime.now(timezone.utc).isoformat(),
    "db": env.cr.dbname,
    "mode": "APPLY" if APPLY else "DRY_RUN",
    "flags": {},
    "counts": {},
    "samples": [],
    "mismatches": [],
    "missing_payload": [],
    "writes": 0,
}

from odoo.addons.custom_odoo_shopify_connector.services.discount_flags import (
    FLAG_BACKFILL,
    FLAG_METADATA,
    FLAG_PHASE_A,
    FLAG_UPDATE_NORMALIZER,
    backfill_enabled,
    metadata_enabled,
    phase_a_enabled,
)
from odoo.addons.custom_odoo_shopify_connector.services.discount_normalizer import (
    DiscountNormalizer,
)
from odoo.addons.custom_odoo_shopify_connector.services.discount_metadata_service import (
    DiscountMetadataService,
)
from odoo.addons.custom_odoo_shopify_connector.services.discount_order_payload import (
    select_order_payload_for_sale_order,
)

ICP = env["ir.config_parameter"].sudo()
for key in (FLAG_PHASE_A, FLAG_METADATA, FLAG_UPDATE_NORMALIZER, FLAG_BACKFILL):
    report["flags"][key] = ICP.get_param(key)

env.cr.execute(
    """
    SELECT DISTINCT so.id
    FROM sale_order so
    JOIN sale_order_line sol ON sol.order_id = so.id
    WHERE so.shopify_order_id IS NOT NULL
      AND sol.discount > 0
    ORDER BY so.id
    """
)
order_ids = [r[0] for r in env.cr.fetchall()]
if LIMIT:
    order_ids = order_ids[:LIMIT]
report["counts"]["discounted_orders"] = len(order_ids)

normalizer = DiscountNormalizer()
meta = DiscountMetadataService(env)
SaleOrder = env["sale.order"].sudo()
report["selection_failures"] = []

payload_found = 0
for oid in order_ids:
    order = SaleOrder.browse(oid)
    selection = select_order_payload_for_sale_order(env, order)
    if not selection.ok:
        report["missing_payload"].append(
            {
                "so_id": order.id,
                "name": order.name,
                "shopify_order_id": order.shopify_order_id,
                "reason": selection.reason,
            }
        )
        report["selection_failures"].append(
            {
                "so_id": order.id,
                "reason": selection.reason,
                "candidates": [
                    {
                        "queue_id": c.queue_id,
                        "job_type": c.job_type,
                        "classification": c.classification,
                        "rejection_reason": c.rejection_reason,
                    }
                    for c in selection.candidates
                ],
            }
        )
        continue
    payload = selection.payload
    payload_found += 1
    plan = normalizer.normalize(payload)

    line_by_sid = {
        str(l.shopify_line_item_id): l
        for l in order.order_line
        if l.shopify_line_item_id and not l.display_type
    }
    for sid, amount in plan.line_amounts.items():
        line = line_by_sid.get(str(sid))
        if not line:
            continue
        stored = line.shopify_line_discount_amount or 0.0
        derived = (line.price_unit or 0.0) * (line.product_uom_qty or 0.0) * (
            (line.discount or 0.0) / 100.0
        )
        if abs(stored - amount) > 0.05 and abs(derived - amount) > 0.05:
            report["mismatches"].append(
                {
                    "so_id": order.id,
                    "name": order.name,
                    "line_id": line.id,
                    "shopify_line_item_id": sid,
                    "stored_amount": stored,
                    "stored_discount_pct": line.discount,
                    "plan_amount": amount,
                }
            )

    if len(report["samples"]) < 25:
        report["samples"].append(
            {
                "so_id": order.id,
                "name": order.name,
                "shopify_order_id": order.shopify_order_id,
                "selected_queue_id": selection.queue_id,
                "apps": len(plan.applications),
                "allocs": len(plan.allocations),
                "codes": plan.codes,
                "sources": plan.source_tags,
                "shipping_discount": plan.shipping_discount_amount,
                "fallback": plan.used_order_level_fallback,
                "existing_apps": len(order.shopify_discount_application_ids),
                "total_discounts": plan.order_total_discounts,
            }
        )

    if APPLY:
        if not (phase_a_enabled(env) and metadata_enabled(env) and backfill_enabled(env)):
            report["apply_blocked"] = (
                "Refusing APPLY: require phase_a + metadata + backfill flags True"
            )
            break
        meta.upsert_from_plan(order, plan, money_fields=True)
        report["writes"] += 1

report["counts"]["payload_found"] = payload_found
report["counts"]["missing_payload"] = len(report["missing_payload"])
report["counts"]["mismatches"] = len(report["mismatches"])
report["counts"]["selection_failures"] = len(report["selection_failures"])

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(json.dumps(report, indent=2, default=str))
print(json.dumps({k: report[k] for k in ("mode", "flags", "counts", "writes")}, indent=2))
print("Wrote", str(OUT))

if not APPLY:
    env.cr.rollback()
else:
    env.cr.commit()
