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
    line_ids = fields.One2many(
        "shopify.posta.shipping.fee.batch.line", "batch_id", string="Allocations"
    )
    rounding_delta = fields.Monetary(currency_field="currency_id", readonly=True)

    _batch_idempotency_uniq = models.Constraint(
        "unique(idempotency_key)",
        "This settlement batch was already ingested.",
    )

    @api.depends("line_ids.state", "line_ids.shipping_cost_id", "line_ids.shipping_cost_id.posta_fee_adjustment_id")
    def _compute_accounting_state(self):
        for batch in self:
            if batch.state in ("draft", "error", "processing"):
                batch.accounting_state = "n/a"
                continue
            pending = batch._allocation_accounting_pending()
            batch.accounting_state = "pending" if pending else "complete"

    def _allocation_accounting_pending(self):
        self.ensure_one()
        for line in self.line_ids.filtered(lambda l: l.state == "recorded"):
            cost = line.shipping_cost_id
            adj = cost.posta_fee_adjustment_id if cost else False
            if not adj:
                return True
            if adj.state == "skipped":
                continue
            if not adj.move_id:
                return True
        return False

    def _finalize_after_processing(self, errors):
        self.ensure_one()
        if errors:
            self.write({"state": "error", "message": "; ".join(errors[:5])})
            return
        if self.line_ids.filtered(lambda l: l.state in ("review", "unmatched")):
            self.state = "review"
        elif self._allocation_accounting_pending():
            self.write({"state": "allocated", "message": False})
        else:
            self.write({"state": "done", "message": False})

    @api.depends("settlement_ref", "name")
    def _compute_idempotency_key(self):
        for batch in self:
            ref = (batch.settlement_ref or batch.name or "manual").strip()
            batch.idempotency_key = core.make_idempotency_key("posta", "settlement", ref)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get("settlement_ref") and vals.get("name"):
                vals["settlement_ref"] = vals["name"]
        return super().create(vals_list)

    @api.constrains("idempotency_key")
    def _check_idempotency_key(self):
        for batch in self:
            if not (batch.idempotency_key or "").strip():
                raise UserError(_("Idempotency key is required (save after entering settlement reference)."))

    def action_repair_inconsistent_state(self):
        """Recover batches marked done/allocated without accounting evidence."""
        for batch in self:
            if batch._allocation_accounting_pending():
                batch.write({"state": "allocated", "accounting_state": "pending"})
            elif batch.state == "allocated" and not batch._allocation_accounting_pending():
                batch.write({"state": "done", "accounting_state": "complete"})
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
        if existing and existing.state == "done":
            return existing
        vals = {
            "name": _("Settlement %s") % (payload.get("name") or payload["settlement_ref"]),
            "settlement_ref": payload["settlement_ref"],
            "carrier": payload.get("carrier", "bosta"),
            "total_fees": core.round_money(payload.get("total_bosta_fees")),
            "total_cash_collected": core.round_money(payload.get("cash_collected")),
            "allocation_mode": payload.get("allocation_mode", batch_core.ALLOC_EXPLICIT),
            "mock_adapter_label": adapter_label,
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
        rows = list(deliveries or [])
        if not rows and max_delivery_pages:
            for row in client.paginate_deliveries(limit=20, max_pages=max_delivery_pages):
                rows.append(row)
        payload = build_settlement_batch_payload(match, rows)
        if dry_run:
            preview = normalize_cash_cycle_row(match)
            preview["shipment_count"] = len(payload.get("shipments") or [])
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
                _("Disable mock adapter (izone.posta_shipping_fee.use_mock_adapter) before live ingest.")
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

    def action_process_allocations(self):
        ShipCost = self.env["shopify.shipping.cost.line"].sudo()
        for batch in self:
            if batch.state not in ("draft", "review", "error"):
                continue
            batch.env.cr.execute(
                "SELECT pg_advisory_xact_lock(hashtext(%s))",
                ["posta-settlement:%s" % batch.settlement_ref],
            )
            batch.state = "processing"
            errors = []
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
            }
        )
        self.shipping_cost_id = cost.id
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