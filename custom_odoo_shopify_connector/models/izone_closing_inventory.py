# -*- coding: utf-8 -*-
"""October closing inventory preparation (Requirement 5).

Dry-run only by design: a batch compares a counted report (CSV: sku, qty)
with Odoo on-hand quantity at one internal location, detects duplicate and
unknown SKUs and computes adjustment quantities. Applying is blocked unless
``shopify.closing_inventory.allow_apply`` = 1 is set by an administrator
after review; nothing is posted by default.
"""
import base64
import json

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import izone_finance_core as core

ALLOW_APPLY_PARAM = "shopify.closing_inventory.allow_apply"

STATUS_SELECTION = [
    ("adjust", "Adjustment Needed"),
    ("no_change", "No Change"),
    ("unknown_sku", "Unknown SKU"),
    ("duplicate_in_report", "Duplicate SKU in Report"),
    ("duplicate_in_odoo", "Duplicate SKU in Odoo"),
    ("invalid", "Invalid Row"),
    ("applied", "Applied"),
]


class ShopifyClosingInventoryBatch(models.Model):
    _name = "shopify.closing.inventory.batch"
    _description = "Closing Inventory Reconciliation"
    _order = "id desc"

    name = fields.Char(required=True, default=lambda self: _("October 2026 closing inventory"))
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    location_id = fields.Many2one(
        "stock.location",
        required=True,
        domain="[('usage', '=', 'internal'), ('company_id', 'in', (company_id, False))]",
    )
    count_date = fields.Date(required=True)
    source_file = fields.Binary(attachment=True)
    source_filename = fields.Char()
    state = fields.Selection(
        [("draft", "Draft"), ("planned", "Dry Run Ready"), ("applied", "Applied")],
        default="draft",
        required=True,
    )
    summary_json = fields.Text(readonly=True)
    report = fields.Text(readonly=True)
    line_ids = fields.One2many("shopify.closing.inventory.line", "batch_id")

    def _decode(self):
        self.ensure_one()
        if not self.source_file:
            raise UserError(_("Please upload the counted inventory CSV (columns: sku, qty)."))
        raw = base64.b64decode(self.source_file)
        for encoding in ("utf-8-sig", "cp1256", "latin-1"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise UserError(_("Unable to decode the file."))  # pragma: no cover

    def _product_sku_pairs(self):
        products = self.env["product.product"].sudo().with_context(active_test=True).search(
            [("default_code", "!=", False), ("company_id", "in", (self.company_id.id, False))]
        )
        return products, [(p.id, p.default_code) for p in products]

    def action_dry_run(self):
        for batch in self:
            batch._dry_run()
        return True

    def _dry_run(self):
        self.ensure_one()
        if self.state == "applied":
            raise UserError(_("This batch was already applied."))
        parsed = core.parse_inventory_csv(self._decode())
        if parsed["missing_columns"]:
            raise UserError(_("Missing column(s): %s") % ", ".join(parsed["missing_columns"]))
        products, pairs = self._product_sku_pairs()
        index, odoo_dups = core.build_sku_index(pairs)
        matched_ids = set(index.values())
        odoo_qty = {
            p.id: p.qty_available
            for p in products.filtered(lambda p: p.id in matched_ids).with_context(location=self.location_id.id)
        }
        plan = core.plan_inventory_adjustments(parsed["rows"], index, odoo_qty, odoo_dups)
        self.line_ids.unlink()
        Line = self.env["shopify.closing.inventory.line"]
        for status, entries in plan.items():
            for entry in entries:
                Line.create(
                    {
                        "batch_id": self.id,
                        "line_no": entry.get("line"),
                        "sku": entry.get("sku"),
                        "product_id": entry.get("product_id") or False,
                        "counted_qty": entry.get("counted_qty") or 0.0,
                        "odoo_qty": entry.get("odoo_qty") or 0.0,
                        "adjustment_qty": entry.get("adjustment_qty") or 0.0,
                        "status": status,
                        "message": entry.get("error") or False,
                    }
                )
        summary = {k: len(v) for k, v in plan.items()}
        summary["total_adjustment_qty"] = sum(e["adjustment_qty"] for e in plan["adjust"])
        summary["odoo_duplicate_skus"] = odoo_dups
        self.write(
            {
                "state": "planned",
                "summary_json": json.dumps(summary, indent=2, default=str),
                "report": "\n".join("%s: %s" % (k, v) for k, v in summary.items()),
            }
        )

    def action_apply(self):
        """Apply reviewed adjustments via standard inventory mode (guarded)."""
        if self.env["ir.config_parameter"].sudo().get_param(ALLOW_APPLY_PARAM) != "1":
            raise UserError(
                _("Applying closing inventory is disabled. Review the dry run, then an "
                  "administrator must set system parameter %s = 1.") % ALLOW_APPLY_PARAM
            )
        Quant = self.env["stock.quant"].sudo()
        for batch in self:
            if batch.state != "planned":
                raise UserError(_("Run the dry run first."))
            for line in batch.line_ids.filtered(lambda l: l.status == "adjust"):
                quant = Quant.with_context(inventory_mode=True).search(
                    [("product_id", "=", line.product_id.id), ("location_id", "=", batch.location_id.id)],
                    limit=1,
                )
                if not quant:
                    quant = Quant.with_context(inventory_mode=True).create(
                        {"product_id": line.product_id.id, "location_id": batch.location_id.id}
                    )
                vals = {"inventory_quantity": line.counted_qty}
                if "accounting_date" in Quant._fields:
                    # stock_account: value the adjustment at the count date.
                    vals["accounting_date"] = batch.count_date
                quant.with_context(inventory_mode=True).write(vals)
                quant.with_context(inventory_name=batch.name).action_apply_inventory()
                line.status = "applied"
            batch.state = "applied"
        return True


class ShopifyClosingInventoryLine(models.Model):
    _name = "shopify.closing.inventory.line"
    _description = "Closing Inventory Line"
    _order = "batch_id, status, line_no"

    batch_id = fields.Many2one("shopify.closing.inventory.batch", required=True, ondelete="cascade", index=True)
    line_no = fields.Integer()
    sku = fields.Char(index=True)
    product_id = fields.Many2one("product.product")
    counted_qty = fields.Float(digits="Product Unit")
    odoo_qty = fields.Float(digits="Product Unit")
    adjustment_qty = fields.Float(digits="Product Unit")
    status = fields.Selection(STATUS_SELECTION, required=True, index=True)
    message = fields.Char()
