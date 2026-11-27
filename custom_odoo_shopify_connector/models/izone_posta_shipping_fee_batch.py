# -*- coding: utf-8 -*-
"""Settlement-level Posta / Bosta fee batches (MOCK ingest contract on TEST)."""
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import izone_finance_core as core
from ..services import posta_shipping_fee_batch_core as batch_core

_logger = logging.getLogger(__name__)


class ShopifyPostaShippingFeeBatch(models.Model):
    _name = "shopify.posta.shipping.fee.batch"
    _description = "Posta Shipping Fee Settlement Batch"
    _order = "id desc"

    name = fields.Char(required=True)
    idempotency_key = fields.Char(
        index=True,
        copy=False,
        readonly=True,
        compute="_compute_idempotency_key",
        store=True,
    )
    settlement_ref = fields.Char(required=True, index=True)
    carrier = fields.Char(default="bosta", index=True)
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True
    )
    currency_id = fields.Many2one(
        "res.currency", default=lambda self: self.env.company.currency_id
    )
    allocation_mode = fields.Selection(
        [
            (batch_core.ALLOC_EXPLICIT, "Explicit per shipment (MOCK)"),
            (batch_core.ALLOC_EQUAL, "Equal split"),
            (batch_core.ALLOC_WEIGHTED, "Weighted by invoice total"),
        ],
        default=batch_core.ALLOC_EXPLICIT,
        required=True,
    )
    total_fees = fields.Monetary(currency_field="currency_id")
    total_cash_collected = fields.Monetary(currency_field="currency_id")
    state = fields.Selection(
        [
            ("draft", "Draft"),
            ("review", "Needs Review"),
            ("processing", "Processing"),
            ("allocated", "Allocated"),
            ("done", "Done"),
            ("error", "Error"),
        ],
        default="draft",
        required=True,
        index=True,
    )
    accounting_state = fields.Selection(
        [
            ("n/a", "N/A"),
            ("pending", "Accounting Pending"),
            ("complete", "Accounting Complete"),
        ],
        compute="_compute_accounting_state",
        store=True,
    )
    message = fields.Text()
    mock_adapter_label = fields.Char(readonly=True)
    settlement_source = fields.Selection(
        [
            ("manual_ui", "Manual (UI)"),
            ("synthetic_mock", "Synthetic mock QA"),
            ("imported_verified", "Imported settlement report"),
            ("live_bosta", "Live Bosta cash cycle"),
        ],
        default="manual_ui",
        required=True,
        index=True,
        readonly=True,
        help="How this settlement was created; controls membership verification rules.",
    )
    membership_verified = fields.Boolean(
        default=False,
        help="True when shipment lines are explicitly tied to this settlement (mock fixture or imported report).",
    )
    provider_total_fees = fields.Monetary(
        string="Provider fees (Bosta)",
        currency_field="currency_id",
        help="Fees reported by the carrier settlement (cash-cycle total).",
    )
    line_ids = fields.One2many(
        "shopify.posta.shipping.fee.batch.line", "batch_id", string="Allocations"
    )
    rounding_delta = fields.Monetary(currency_field="currency_id", readonly=True)

    _batch_idempotency_uniq = models.Constraint(
        "unique(idempotency_key)",
        "This settlement batch was already ingested.",
    )

    @api.depends(
        "line_ids.state",
        "line_ids.allocated_fee",
        "line_ids.shipping_cost_id",
        "line_ids.shipping_cost_id.posta_fee_adjustment_id",
        "line_ids.shipping_cost_id.posta_fee_adjustment_id.move_id",
        "line_ids.shipping_cost_id.posta_fee_adjustment_id.amount",
        "total_fees",
        "membership_verified",
        "settlement_source",
        "state",
    )
    def _compute_accounting_state(self):
        for batch in self:
            if batch.state in ("draft", "error", "processing"):
                batch.accounting_state = "n/a"
            elif batch.state != "done" or batch._allocation_accounting_pending():
                batch.accounting_state = "pending"
            else:
                batch.accounting_state = "complete"

    def _accounting_integrity_messages(self):
        self.ensure_one()
        msgs = []
        if not self.line_ids:
            msgs.append(_("This settlement has no shipment lines."))
        if self.line_ids.filtered(lambda l: l.state == "unmatched"):
            msgs.append(_("One or more shipments could not be matched to a sale order."))
        if self.line_ids.filtered(lambda l: l.state in ("error", "review")):
            msgs.append(_("Shipment lines need review before accounting can complete."))
        if self._is_live_settlement_unverified():
            msgs.append(
                _(
                    "Bosta has not confirmed which shipments belong to this cash cycle. "
                    "Import a verified settlement report or match shipments manually."
                )
            )
        alloc_sum = core.round_money(sum(self.line_ids.mapped("allocated_fee")))
        if self.line_ids and not core.is_zero(alloc_sum - core.round_money(self.total_fees or 0)):
            msgs.append(
                _("Allocated fees (%(alloc)s) do not equal settlement total (%(total)s).")
                % {"alloc": alloc_sum, "total": self.total_fees}
            )
        for line in self.line_ids.filtered(lambda l: l.state == "recorded"):
            cost = line.shipping_cost_id
            if not cost:
                msgs.append(
                    _("Shipment %(ref)s has no shipping cost record.") % {"ref": line.shipment_ref}
                )
                continue
            adj = cost.posta_fee_adjustment_id
            if not adj:
                msgs.append(
                    _("Shipment %(ref)s is missing a fee adjustment.") % {"ref": line.shipment_ref}
                )
                continue
            if adj.state == "skipped":
                continue
            if not adj.move_id:
                msgs.append(
                    _("Shipment %(ref)s has no journal entry yet.") % {"ref": line.shipment_ref}
                )
                continue
            if not core.is_zero(line.allocated_fee - (cost.actual_shipping or 0)):
                msgs.append(
                    _(
                        "Shipment %(ref)s: allocation %(alloc)s does not match recorded fee %(fee)s."
                    )
                    % {
                        "ref": line.shipment_ref,
                        "alloc": line.allocated_fee,
                        "fee": cost.actual_shipping,
                    }
                )
            if not core.is_zero(adj.amount - line.allocated_fee):
                msgs.append(
                    _(
                        "Shipment %(ref)s: adjustment amount %(adj)s does not match allocation %(alloc)s."
                    )
                    % {
                        "ref": line.shipment_ref,
                        "adj": adj.amount,
                        "alloc": line.allocated_fee,
                    }
                )
            move_amt = core.round_money(
                sum(
                    line.debit + line.credit
                    for line in adj.move_id.line_ids
                    if line.display_type not in ("line_section", "line_note")
                )
                / 2.0
            )
            if not core.is_zero(move_amt - line.allocated_fee):
                msgs.append(
                    _(
                        "Shipment %(ref)s: journal entry total %(move)s does not match allocation %(alloc)s."
                    )
                    % {"ref": line.shipment_ref, "move": move_amt, "alloc": line.allocated_fee}
                )
            if not adj.invoice_id:
                msgs.append(
                    _("Shipment %(ref)s: source customer invoice is not set on the adjustment.")
                    % {"ref": line.shipment_ref}
                )
        return msgs

    def _allocation_accounting_pending(self):
        self.ensure_one()
        return bool(self._accounting_integrity_messages())

    def _integrity_requires_review(self, issues):
        markers = (
            "does not match",
            "do not equal",
            "not equal",
            "membership",
            "another settlement",
            "need review",
            "no shipment",
            "could not be matched",
            "finance correction",
        )
        low = " ".join(issues).lower()
        return any(m in low for m in markers)

    def _auto_reconcile_batch_state(self):
        self.ensure_one()
        issues = self._accounting_integrity_messages()
        if not self.line_ids:
            self.write(
                {
                    "state": "review",
                    "message": _("Add shipment lines before processing this settlement."),
                }
            )
            return
        if issues:
            if self._integrity_requires_review(issues) or self.line_ids.filtered(
                lambda l: l.state in ("review", "unmatched", "error")
            ):
                self.write({"state": "review", "message": "; ".join(issues[:3])})
            else:
                self.write({"state": "allocated", "message": "; ".join(issues[:3])})
        elif self._allocation_accounting_pending():
            self.write({"state": "allocated", "message": False})
        else:
            self.write({"state": "done", "message": False})

    def _lifecycle_state_inconsistent(self):
        """True when operational state disagrees with accounting evidence (Repair is for this)."""
        self.ensure_one()
        if self.state in ("draft", "processing", "error"):
            return False
        if not self.line_ids:
            return self.state != "review"
        pending = self._allocation_accounting_pending()
        if self.state == "done":
            return pending
        return not pending and self.state in ("allocated", "review")

    show_repair_lifecycle = fields.Boolean(
        compute="_compute_show_repair_lifecycle",
    )

    @api.depends(
        "state",
        "line_ids.state",
        "line_ids.shipping_cost_id",
        "line_ids.shipping_cost_id.posta_fee_adjustment_id",
        "line_ids.shipping_cost_id.posta_fee_adjustment_id.move_id",
        "line_ids.allocated_fee",
        "total_fees",
        "membership_verified",
    )
    def _compute_show_repair_lifecycle(self):
        for batch in self:
            batch.show_repair_lifecycle = batch._lifecycle_state_inconsistent()

    def try_auto_close_from_accounting(self):
        """Called after posting; does not override conflicted batches."""
        for batch in self:
            if batch.state in ("draft", "processing", "error"):
                continue
            if batch._integrity_requires_review(batch._accounting_integrity_messages()):
                continue
            batch._auto_reconcile_batch_state()

    def _finalize_after_processing(self, errors):
        self.ensure_one()
        if errors:
            self.write({"state": "error", "message": "; ".join(errors[:5])})
            return
        self._auto_reconcile_batch_state()

    @api.depends("settlement_ref", "name")
    def _compute_idempotency_key(self):
        for batch in self:
            ref = (batch.settlement_ref or batch.name or "manual").strip()
            batch.idempotency_key = core.make_idempotency_key("posta", "settlement", ref)

    @staticmethod
    def _settlement_source_from_adapter(adapter_label):
        label = (adapter_label or "").upper()
        if "LIVE" in label:
            return "live_bosta"
        if "MOCK" in label:
            return "synthetic_mock"
        return "manual_ui"

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get("settlement_ref") and vals.get("name"):
                vals["settlement_ref"] = vals["name"]
            vals.setdefault("settlement_source", "manual_ui")
            if vals.get("settlement_source") == "manual_ui" and "membership_verified" not in vals:
                vals["membership_verified"] = True
        return super().create(vals_list)

    def write(self, vals):
        if "settlement_source" in vals:
            for batch in self:
                old = batch.settlement_source
                new = vals["settlement_source"]
                if old and new != old:
                    allowed_import = (
                        self.env.context.get("posta_verified_import")
                        and old == "live_bosta"
                        and new == "imported_verified"
                    )
                    if not allowed_import and old in ("live_bosta", "imported_verified"):
                        raise UserError(
                            _("Settlement source cannot be changed from %(old)s to %(new)s.")
                            % {"old": old, "new": new}
                        )
        if vals.get("membership_verified") and not self.env.context.get(
            "posta_verified_import"
        ):
            for batch in self:
                source = vals.get("settlement_source") or batch.settlement_source
                if source == "live_bosta":
                    raise UserError(
                        _(
                            "Use “Import verified settlement report” to confirm Bosta shipment membership."
                        )
                    )
        return super().write(vals)

    def action_open_import_verified_report(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Import verified settlement report"),
            "res_model": "shopify.posta.settlement.import.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {"default_batch_id": self.id},
        }

    def apply_verified_settlement_report(self, report_payload):
        """Apply authoritative carrier shipment membership (not inferred from COD/dates)."""
        self.ensure_one()
        ref = (report_payload.get("settlement_ref") or "").strip()
        if ref and ref != (self.settlement_ref or "").strip():
            raise UserError(
                _("Report settlement %(report)s does not match batch %(batch)s.")
                % {"report": ref, "batch": self.settlement_ref}
            )
        shipments = report_payload.get("shipments") or []
        if not shipments:
            raise UserError(_("The settlement report must list at least one shipment."))
        ship_refs = [str(row.get("shipment_ref") or "").strip() for row in shipments]
        if any(not ref for ref in ship_refs):
            raise UserError(_("Each shipment row needs a shipment reference."))
        if len(ship_refs) != len(set(ship_refs)):
            raise UserError(_("Duplicate shipment references are not allowed in the report."))
        alloc_sum = core.round_money(
            sum(core.round_money(s.get("allocated_fee") or 0) for s in shipments)
        )
        if not core.is_zero(alloc_sum - core.round_money(self.total_fees or 0)):
            raise UserError(
                _(
                    "Report allocated total (%(report)s) must match settlement total (%(batch)s)."
                )
                % {"report": alloc_sum, "batch": self.total_fees}
            )
        BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
        self.line_ids.unlink()
        for row in shipments:
            ship_ref = str(row.get("shipment_ref") or "").strip()
            BatchLine.create(
                {
                    "batch_id": self.id,
                    "shipment_ref": ship_ref,
                    "order_ref": row.get("order_ref"),
                    "allocated_fee": core.round_money(row.get("allocated_fee")),
                    "gross_collected": row.get("gross_collected"),
                    "net_collected": row.get("net_collected"),
                    "scenario_hint": row.get("scenario_hint"),
                    "fee_already_settled": bool(row.get("fee_already_settled")),
                    "expense_accrued": bool(row.get("expense_accrued")),
                    "state": "pending",
                }
            )
        self.with_context(posta_verified_import=True).write(
            {
                "membership_verified": True,
                "settlement_source": "imported_verified",
                "message": False,
                "state": "draft",
            }
        )
        return True

    @api.constrains("idempotency_key")
    def _check_idempotency_key(self):
        for batch in self:
            if not (batch.idempotency_key or "").strip():
                raise UserError(_("Idempotency key is required (save after entering settlement reference)."))

    def action_repair_inconsistent_state(self):
        """Recover batches whose lifecycle does not match accounting evidence."""
        for batch in self:
            if not batch._lifecycle_state_inconsistent():
                raise UserError(
                    _(
                        "This settlement already matches its accounting evidence. "
                        "Repair is only for exceptional recovery."
                    )
                )
            batch._auto_reconcile_batch_state()
        return True

    def action_distribute_allocations(self):
        """Recompute per-line fees from ``total_fees`` and ``allocation_mode``."""
        for batch in self:
            if batch.allocation_mode == batch_core.ALLOC_EXPLICIT:
                raise UserError(_("Switch allocation mode to equal split or weighted before distributing."))
            if not batch.line_ids:
                raise UserError(_("Add allocation lines with shipment references first."))
            shipments = []
            for line in batch.line_ids:
                weight = line.gross_collected or (
                    line.order_ref
                    and batch.env["sale.order"]
                    .sudo()
                    .search([("name", "=", line.order_ref)], limit=1)
                    .amount_total
                )
                shipments.append(
                    {
                        "shipment_ref": line.shipment_ref,
                        "order_ref": line.order_ref,
                        "invoice_total": weight,
                        "gross_collected": line.gross_collected,
                        "net_collected": line.net_collected,
                    }
                )
            alloc = batch_core.allocate_settlement_fees(
                total_fees=batch.total_fees,
                shipments=shipments,
                allocation_mode=batch.allocation_mode,
            )
            if alloc["status"] != batch_core.STATUS_OK:
                batch.write({"state": "review", "message": alloc.get("message")})
                return True
            batch.rounding_delta = alloc.get("rounding_delta") or 0.0
            for line, row in zip(batch.line_ids, alloc["rows"]):
                line.write({"allocated_fee": row["allocated_fee"], "state": "pending", "message": False})
            batch.write({"state": "draft", "message": False})
        return True

    @api.model
    def _ingest_settlement_payload(self, payload, *, adapter_label):
        key = core.make_idempotency_key("posta", "settlement", payload["settlement_ref"])
        existing = self.sudo().search([("idempotency_key", "=", key)], limit=1)
        if existing and existing.state == "done" and not existing._allocation_accounting_pending():
            return existing
        if payload.get("membership_verified") is None and "MOCK" in (adapter_label or ""):
            payload = dict(payload, membership_verified=True)
        source = self._settlement_source_from_adapter(adapter_label)
        vals = {
            "name": _("Settlement %s") % (payload.get("name") or payload["settlement_ref"]),
            "settlement_ref": payload["settlement_ref"],
            "carrier": payload.get("carrier", "bosta"),
            "total_fees": core.round_money(payload.get("total_bosta_fees")),
            "total_cash_collected": core.round_money(payload.get("cash_collected")),
            "allocation_mode": payload.get("allocation_mode", batch_core.ALLOC_EXPLICIT),
            "mock_adapter_label": adapter_label,
            "settlement_source": source,
            "provider_total_fees": core.round_money(payload.get("total_bosta_fees")),
            "membership_verified": bool(payload.get("membership_verified")),
            "message": payload.get("disclaimer") or payload.get("message"),
        }
        if existing:
            existing.write(vals)
            existing.line_ids.unlink()
            batch = existing
        else:
            batch = self.sudo().create(vals)
        alloc = batch_core.allocate_settlement_fees(
            total_fees=batch.total_fees,
            shipments=payload.get("shipments") or [],
            allocation_mode=batch.allocation_mode,
        )
        batch.rounding_delta = alloc.get("rounding_delta") or 0.0
        if alloc["status"] != batch_core.STATUS_OK:
            batch.write({"state": "review", "message": alloc.get("message")})
        else:
            batch.write({"state": "draft", "message": False})
            BatchLine = self.env["shopify.posta.shipping.fee.batch.line"]
            for row in alloc["rows"]:
                BatchLine.create(
                    {
                        "batch_id": batch.id,
                        "shipment_ref": row["shipment_ref"],
                        "order_ref": row.get("order_ref"),
                        "allocated_fee": row["allocated_fee"],
                        "gross_collected": row.get("gross_collected"),
                        "net_collected": row.get("net_collected"),
                        "scenario_hint": row.get("accounting_scenario") or row.get("scenario_hint"),
                        "fee_already_settled": row.get("fee_already_settled", False),
                        "expense_accrued": row.get("expense_accrued", False),
                        "state": "pending",
                    }
                )
        return batch

    @api.model
    def ingest_mock_batch(self, settlement_key):
        from ..services.posta_shipping_fee_mock_adapter import get_settlement_batch, MOCK_ADAPTER_LABEL

        payload = get_settlement_batch(settlement_key)
        return self._ingest_settlement_payload(payload, adapter_label=MOCK_ADAPTER_LABEL)

    @api.model
    def ingest_live_cash_cycle(
        self,
        cycle_label,
        *,
        deliveries=None,
        dry_run=False,
        max_delivery_pages=3,
    ):
        """Import a Bosta cash-cycle as a settlement batch (read-only API; Odoo-side only)."""
        from ..services.bosta_live_client import BostaLiveClient
        from ..services.posta_shipping_fee_bosta_live_adapter import (
            LIVE_ADAPTER_LABEL,
            build_settlement_batch_payload,
            list_cash_cycles,
            normalize_cash_cycle_row,
        )

        client = BostaLiveClient.from_odoo_env(self.env)
        cycles = list_cash_cycles(client, "2020-01-01", "2099-12-31")
        match = next((c for c in cycles if (c.get("label") or "").strip() == (cycle_label or "").strip()), None)
        if not match and cycles:
            match = cycles[-1]
        if not match:
            raise UserError(_("No Bosta cash cycles returned for the requested window."))
        payload = build_settlement_batch_payload(match, deliveries or [], membership_verified=False)
        if dry_run:
            preview = normalize_cash_cycle_row(match)
            preview["shipment_count"] = len(deliveries or [])
            preview["membership_verified"] = bool(deliveries)
            preview["dry_run"] = True
            return preview
        if (
            self.env["ir.config_parameter"]
            .sudo()
            .get_param("izone.posta_shipping_fee.use_mock_adapter", "True")
            .lower()
            in ("1", "true", "yes")
        ):
            raise UserError(
                _(
                    "Live Bosta settlement import is disabled while the QA mock adapter is active. "
                    "Ask an administrator to enable live settlement reads for this environment."
                )
            )
        payload["shipments"] = []
        payload["membership_verified"] = False
        payload["message"] = _(
            "Cash cycle totals imported from Bosta. Shipment membership is not verified by the API; "
            "add lines manually or import a verified settlement report before processing."
        )
        return self._ingest_settlement_payload(payload, adapter_label=LIVE_ADAPTER_LABEL)

    @api.model
    def bosta_verify_readonly_auth(self):
        """Return sanitized auth probe for admins (never includes the API key)."""
        from ..services.bosta_live_client import BostaLiveClient

        client = BostaLiveClient.from_odoo_env(self.env)
        auth = client.verify_authentication()
        cycles = client.get_cash_cycles("2020-01-01", "2099-12-31")
        cycle_count = len(((cycles.get("data") or {}).get("cashCycles")) or [])
        search = client.search_deliveries(page=1, limit=1)
        delivery_count = len(((search.get("data") or {}).get("deliveries")) or [])
        return {
            "authentication": auth,
            "cash_cycles_visible": cycle_count,
            "deliveries_sample_count": delivery_count,
            "read_only": True,
        }

    def _is_live_settlement_unverified(self):
        self.ensure_one()
        if self.settlement_source == "live_bosta":
            return not self.membership_verified
        label = (self.mock_adapter_label or "").upper()
        return "LIVE" in label and not self.membership_verified

    def _validate_settlement_before_process(self):
        self.ensure_one()
        if not self.line_ids:
            raise UserError(_("Add shipment lines before processing this settlement."))
        if self._is_live_settlement_unverified():
            raise UserError(
                _(
                    "This Bosta cash cycle has not been membership-verified. "
                    "Import a verified settlement report or match shipments manually before processing."
                )
            )
        ShipCost = self.env["shopify.shipping.cost.line"].sudo()
        refs = self.line_ids.mapped("shipment_ref")
        if len(refs) != len(set(refs)):
            raise UserError(_("Duplicate shipment lines are not allowed in one settlement batch."))
        alloc_sum = core.round_money(sum(self.line_ids.mapped("allocated_fee")))
        if not core.is_zero(alloc_sum - core.round_money(self.total_fees or 0)):
            raise UserError(
                _(
                    "Allocated fees (%(alloc)s) must equal the settlement total (%(total)s) before processing."
                )
                % {"alloc": alloc_sum, "total": self.total_fees}
            )
        for line in self.line_ids:
            existing = ShipCost._posta_fee_line_for_shipment(self.carrier, line.shipment_ref)
            if existing:
                existing._assert_posta_settlement_owner(self.settlement_ref, batch_id=self.id)

    def action_process_allocations(self):
        ShipCost = self.env["shopify.shipping.cost.line"].sudo()
        for batch in self:
            if batch.state not in ("draft", "review", "error"):
                continue
            batch.env.cr.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ["posta-settlement:%s" % batch.settlement_ref],
            )
            errors = []
            try:
                with self.env.cr.savepoint():
                    batch._validate_settlement_before_process()
                    batch.write({"state": "processing", "message": False})
                    for line in batch.line_ids:
                        try:
                            line._process_allocation(ShipCost, batch)
                        except UserError as err:
                            line.write({"state": "error", "message": str(err)})
                            errors.append(str(err))
                        except Exception as err:  # pragma: no cover
                            _logger.exception("Batch line %s failed", line.shipment_ref)
                            line.write({"state": "error", "message": str(err)})
                            errors.append(str(err))
                    if errors:
                        raise UserError("; ".join(errors[:3]))
            except UserError as err:
                batch.write({"state": "review", "message": str(err)})
                continue
            batch._finalize_after_processing(errors)
        return True

    def action_retry_failed_lines(self):
        for batch in self:
            lines = batch.line_ids.filtered(lambda l: l.state in ("error", "pending"))
            if lines:
                lines.write({"state": "pending"})
            batch.action_process_allocations()
        return True


class ShopifyPostaShippingFeeBatchLine(models.Model):
    _name = "shopify.posta.shipping.fee.batch.line"
    _description = "Posta Shipping Fee Batch Allocation Line"

    batch_id = fields.Many2one(
        "shopify.posta.shipping.fee.batch", required=True, ondelete="cascade", index=True
    )
    shipment_ref = fields.Char(required=True, index=True)
    order_ref = fields.Char()
    allocated_fee = fields.Monetary(currency_field="currency_id")
    gross_collected = fields.Monetary(currency_field="currency_id")
    net_collected = fields.Monetary(currency_field="currency_id")
    currency_id = fields.Many2one(related="batch_id.currency_id")
    shipping_cost_id = fields.Many2one("shopify.shipping.cost.line", readonly=True)
    scenario_hint = fields.Char()
    fee_already_settled = fields.Boolean()
    expense_accrued = fields.Boolean()
    state = fields.Selection(
        [
            ("pending", "Pending"),
            ("recorded", "Recorded"),
            ("skipped", "Skipped"),
            ("review", "Review"),
            ("unmatched", "Unmatched"),
            ("error", "Error"),
        ],
        default="pending",
        required=True,
        index=True,
    )
    message = fields.Char()

    def _process_allocation(self, ShipCost, batch):
        self.ensure_one()
        cost = ShipCost.record_posta_shipping_fee(
            {
                "shipment_ref": self.shipment_ref,
                "order_ref": self.order_ref,
                "actual_fee": self.allocated_fee,
                "carrier": batch.carrier,
                "statement_ref": batch.settlement_ref,
                "gross_collected": self.gross_collected,
                "scenario_hint": self.scenario_hint,
                "fee_already_settled": self.fee_already_settled,
                "expense_accrued": self.expense_accrued,
                "raw": {
                    "batch_id": batch.id,
                    "mock_adapter": batch.mock_adapter_label,
                },
                "batch_id": batch.id,
            }
        )
        self.shipping_cost_id = cost.id
        sync = cost._align_posta_fee_to_allocation(
            self.allocated_fee,
            settlement_ref=batch.settlement_ref,
            batch_id=batch.id,
        )
        if sync == "ownership_conflict":
            self.write(
                {
                    "state": "review",
                    "message": _(
                        "This shipment belongs to another settlement; processing was rolled back for this line."
                    ),
                }
            )
            raise UserError(
                _("Shipment %s is owned by another settlement.") % self.shipment_ref
            )
        if sync == "posted_mismatch":
            self.write(
                {
                    "state": "review",
                    "message": _(
                        "Allocated amount differs from a posted journal entry; use an approved correction."
                    ),
                }
            )
            return
        adj = cost.posta_fee_adjustment_id
        if cost.state == "unmatched":
            self.state = "unmatched"
        elif adj and adj.state == "review":
            self.state = "review"
        elif adj and adj.state == "skipped":
            self.state = "skipped"
            self.message = False
        else:
            self.state = "recorded"
            self.message = False