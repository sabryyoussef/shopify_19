# -*- coding: utf-8 -*-
"""Historical sales / expenses import (Requirement 3).

- History = everything dated through 2026-08-31; September = 2026-09-01..30.
  Rows after 2026-09-30 are rejected (out of scope).
- Dry-run by default: a batch first produces a plan + reconciliation summary
  and writes no accounting documents.
- Real runs only create DRAFT customer invoices (sales) / vendor bills
  (expenses); nothing is posted automatically.
- Every created document carries ``shopify_adjustment_key`` =
  ``hist:<kind>:<source_system>:<source_ref>`` (unique), so reruns and
  overlapping files never create duplicates.
- No record is created from anything other than the uploaded source file.
"""
import base64
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import izone_finance_core as core

_logger = logging.getLogger(__name__)

PERIOD_SELECTION = [
    (core.PERIOD_HISTORICAL, "Historical (through 2026-08-31)"),
    (core.PERIOD_SEPTEMBER, "September 2026"),
    (core.PERIOD_OUT_OF_SCOPE, "Out of scope (after 2026-09-30)"),
]


class ShopifyHistoricalImportBatch(models.Model):
    _name = "shopify.historical.import.batch"
    _description = "Historical Sales / Expenses Import Batch"
    _order = "id desc"

    name = fields.Char(required=True, default=lambda self: _("New import"))
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company
    )
    kind = fields.Selection(
        [(core.IMPORT_KIND_SALE, "Sales"), (core.IMPORT_KIND_EXPENSE, "Expenses")],
        required=True,
        default=core.IMPORT_KIND_SALE,
    )
    source_system = fields.Char(
        required=True,
        default="legacy",
        help="Identifier of the source (e.g. 'legacy_excel', 'shopify_export'). Part of the dedupe key.",
    )
    period_filter = fields.Selection(
        [
            ("all", "History + September (separately tracked)"),
            (core.PERIOD_HISTORICAL, "History only (through 2026-08-31)"),
            (core.PERIOD_SEPTEMBER, "September 2026 only"),
        ],
        default="all",
        required=True,
    )
    source_file = fields.Binary(attachment=True)
    source_filename = fields.Char()
    dry_run = fields.Boolean(default=True, help="Dry run: plan and report only, create nothing.")
    state = fields.Selection(
        [("draft", "Draft"), ("planned", "Planned (dry run)"), ("imported", "Imported")],
        default="draft",
        required=True,
    )
    summary_json = fields.Text(readonly=True)
    report = fields.Text(readonly=True)
    line_ids = fields.One2many("shopify.historical.import.line", "batch_id")

    def _decode_file(self):
        self.ensure_one()
        if not self.source_file:
            raise UserError(_("Please upload the source CSV file."))
        raw = base64.b64decode(self.source_file)
        for encoding in ("utf-8-sig", "cp1256", "latin-1"):
            try:
                return raw.decode(encoding)
            except UnicodeDecodeError:
                continue
        raise UserError(_("Unable to decode the file."))  # pragma: no cover

    @api.model
    def _existing_keys(self, keys):
        keys = list(keys)
        if not keys:
            return set()
        found = set(
            self.env["account.move"].sudo().search([("shopify_adjustment_key", "in", keys)]).mapped(
                "shopify_adjustment_key"
            )
        )
        found |= set(
            self.env["shopify.historical.import.line"].sudo().search(
                [("idempotency_key", "in", keys), ("state", "=", "created")]
            ).mapped("idempotency_key")
        )
        return found

    def action_run(self):
        for batch in self:
            batch._run()
        return True

    def _run(self):
        self.ensure_one()
        text = self._decode_file()
        parsed = core.parse_import_csv(text, self.kind, self.source_system.strip())
        if parsed["missing_columns"]:
            raise UserError(
                _("Missing required column(s): %(cols)s. Required: %(req)s")
                % {
                    "cols": ", ".join(parsed["missing_columns"]),
                    "req": ", ".join(core.IMPORT_REQUIRED_COLUMNS[self.kind]),
                }
            )
        period_filter = None if self.period_filter == "all" else self.period_filter
        plan = core.plan_import(
            parsed["rows"], self._existing_keys(r["key"] for r in parsed["rows"]), period_filter
        )
        self.line_ids.filtered(lambda l: l.state != "created").unlink()
        Line = self.env["shopify.historical.import.line"]
        created = 0
        for status, rows in (("planned", plan["create"]), ("duplicate", plan["duplicate"]), ("out_of_period", plan["out_of_period"])):
            for row in rows:
                line = Line.create(
                    {
                        "batch_id": self.id,
                        "line_no": row["line"],
                        "idempotency_key": row["key"],
                        "source_ref": row["source_ref"],
                        "date": row["date"],
                        "period": row["period"],
                        "amount": row["amount"],
                        "raw_json": json.dumps(row["raw"], default=str),
                        "state": status,
                    }
                )
                if status == "planned" and not self.dry_run:
                    if line._create_document():
                        created += 1
        for err in parsed["errors"]:
            Line.create(
                {
                    "batch_id": self.id,
                    "line_no": err.get("line"),
                    "source_ref": err.get("source_ref") or False,
                    "state": "error",
                    "message": err.get("error"),
                }
            )
        summary = core.summarize_import(plan, parsed["errors"])
        summary["created_documents"] = created
        summary["dry_run"] = self.dry_run
        self.write(
            {
                "summary_json": json.dumps(summary, default=str, indent=2),
                "report": self._format_report(summary),
                "state": "planned" if self.dry_run else "imported",
            }
        )

    def _format_report(self, summary):
        lines = [
            _("Mode: %s") % (_("DRY RUN (nothing created)") if summary["dry_run"] else _("IMPORT (draft documents)")),
            _("Rows to create: %s") % summary["to_create"],
            _("Duplicates skipped (already imported): %s") % summary["duplicates"],
            _("Outside selected period / after 2026-09-30: %s") % summary["out_of_period"],
            _("Rows with errors: %s") % summary["errors"],
            _("Documents created: %s") % summary.get("created_documents", 0),
        ]
        for period, data in sorted(summary["by_period"].items()):
            lines.append(_("  %(p)s: %(c)s rows, amount %(a)s") % {"p": period, "c": data["count"], "a": data["amount"]})
        return "\n".join(lines)


class ShopifyHistoricalImportLine(models.Model):
    _name = "shopify.historical.import.line"
    _description = "Historical Import Line"
    _order = "batch_id, line_no"

    batch_id = fields.Many2one("shopify.historical.import.batch", required=True, ondelete="cascade", index=True)
    line_no = fields.Integer()
    idempotency_key = fields.Char(index=True)
    source_ref = fields.Char(index=True)
    date = fields.Date()
    period = fields.Selection(PERIOD_SELECTION, index=True)
    amount = fields.Float()
    raw_json = fields.Text()
    state = fields.Selection(
        [
            ("planned", "Planned"),
            ("created", "Draft Document Created"),
            ("duplicate", "Duplicate (skipped)"),
            ("out_of_period", "Out of Period"),
            ("error", "Error"),
        ],
        required=True,
        index=True,
    )
    move_id = fields.Many2one("account.move", readonly=True, ondelete="set null")
    message = fields.Char()

    def _config(self):
        return self.env["shopify.finance.config"]._get_for_company(self.batch_id.company_id)

    def _create_document(self):
        """Create one DRAFT invoice/bill for this line. Returns True on success."""
        self.ensure_one()
        batch = self.batch_id
        if self.env["account.move"].sudo().search_count([("shopify_adjustment_key", "=", self.idempotency_key)]):
            self.write({"state": "duplicate", "message": _("Already imported.")})
            return False
        config = self._config()
        raw = json.loads(self.raw_json or "{}")
        period_tag = "[HIST<=2026-08]" if self.period == core.PERIOD_HISTORICAL else "[SEP-2026]"
        label = raw.get("description") or raw.get("order_name") or self.source_ref
        try:
            with self.env.cr.savepoint():
                if batch.kind == core.IMPORT_KIND_SALE:
                    if not (config and config.historical_sales_journal_id and config.historical_sales_account_id
                            and config.historical_default_customer_id):
                        raise UserError(_("Configure historical sales journal, account and default customer."))
                    partner = config.historical_default_customer_id
                    move_type, journal, account = (
                        "out_invoice",
                        config.historical_sales_journal_id,
                        config.historical_sales_account_id,
                    )
                else:
                    if not (config and config.historical_purchase_journal_id and config.historical_default_vendor_id):
                        raise UserError(_("Configure historical purchase journal and default vendor."))
                    code = raw.get("expense_account_code")
                    account = self.env["account.account"].sudo().search(
                        [("code", "=", code), ("company_ids", "in", batch.company_id.id)], limit=1
                    )
                    if not account:
                        raise UserError(_("Expense account code %s not found.") % code)
                    partner = config.historical_default_vendor_id
                    move_type, journal = "in_invoice", config.historical_purchase_journal_id
                move = self.env["account.move"].sudo().create(
                    {
                        "move_type": move_type,
                        "partner_id": partner.id,
                        "journal_id": journal.id,
                        "invoice_date": self.date,
                        "date": self.date,
                        "ref": "%s %s:%s" % (period_tag, batch.source_system, self.source_ref),
                        "narration": _("Imported from %(f)s line %(l)s (%(k)s)")
                        % {"f": batch.source_filename or "-", "l": self.line_no, "k": self.idempotency_key},
                        "shopify_adjustment_key": self.idempotency_key,
                        "invoice_line_ids": [
                            (
                                0,
                                0,
                                {
                                    "name": "%s %s" % (period_tag, label),
                                    "quantity": 1.0,
                                    "price_unit": self.amount,
                                    "account_id": account.id,
                                    "tax_ids": [(6, 0, [])],
                                },
                            )
                        ],
                    }
                )
        except UserError as err:
            self.write({"state": "error", "message": str(err)})
            return False
        self.write({"state": "created", "move_id": move.id, "message": False})
        return True
