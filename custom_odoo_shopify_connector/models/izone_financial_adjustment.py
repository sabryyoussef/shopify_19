# -*- coding: utf-8 -*-
"""Traceable, idempotent financial adjustments (credit notes / entries).

Categories:
  A  paymob_discount       campaign credit (Dr campaign / Cr receivable)
  B  paymob_commission     commission expense entry (Dr expense / Cr clearing)
  C  shipping_diff         carrier (Bosta) shipping fee difference entry
  -  undelivered_shipping  invoiced shipping on cancelled / rejected / returned
                           orders (review flag or DRAFT credit note only)

Every record carries a unique ``idempotency_key``; the generated account.move
carries the same key in ``shopify_adjustment_key`` (unique), so reruns never
create a second document.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import izone_finance_core as core
from ..services import payment_account_resolver as pay_resolver

_logger = logging.getLogger(__name__)

CATEGORY_SELECTION = [
    (core.CAT_PAYMOB_DISCOUNT, "A. Paymob campaign discount"),
    (core.CAT_PAYMOB_COMMISSION, "B. Paymob commission"),
    (core.CAT_SHIPPING_DIFF, "C. Carrier (Bosta) shipping fee difference"),
    (core.CAT_POSTA_SHIPPING_FEE, "D. Posta / Bosta actual shipping fee"),
    (core.CAT_UNDELIVERED_SHIPPING, "Undelivered order shipping"),
]

OPEN_STATES = ("draft", "pending_config", "review", "error")


class ShopifyFinancialAdjustment(models.Model):
    _name = "shopify.financial.adjustment"
    _description = "iZone Reconciliation Adjustment"
    _order = "id desc"

    name = fields.Char(required=True, index=True)
    idempotency_key = fields.Char(required=True, index=True, copy=False, readonly=True)
    category = fields.Selection(CATEGORY_SELECTION, required=True, index=True)
    direction = fields.Char(
        help="customer_credit / expense / cost_increase / cost_decrease / review / "
        "skip_already_modeled / draft_credit_note / flag",
    )
    state = fields.Selection(
        [
            ("draft", "To Generate"),
            ("pending_config", "Missing Configuration"),
            ("review", "Needs Review"),
            ("done", "Document Generated"),
            ("skipped", "Skipped"),
            ("superseded", "Superseded"),
            ("error", "Error"),
        ],
        default="draft",
        required=True,
        index=True,
    )
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True
    )
    currency_id = fields.Many2one(
        "res.currency", default=lambda self: self.env.company.currency_id
    )
    sale_order_id = fields.Many2one("sale.order", index=True, ondelete="set null")
    invoice_id = fields.Many2one("account.move", string="Source Invoice", ondelete="set null")
    move_id = fields.Many2one(
        "account.move", string="Generated Document", copy=False, readonly=True, ondelete="set null"
    )
    move_state = fields.Selection(related="move_id.state", string="Document Status")
    external_ref = fields.Char(
        string="External Reference",
        index=True,
        help="Paymob transaction id / carrier tracking number.",
    )
    paymob_reconciliation_id = fields.Many2one(
        "shopify.paymob.reconciliation", index=True, ondelete="set null"
    )
    paymob_gross_payment = fields.Monetary(
        related="paymob_reconciliation_id.gross_amount",
        string="Paymob Gross Payment",
        readonly=True,
        currency_field="currency_id",
    )
    paymob_fee_amount = fields.Monetary(
        related="paymob_reconciliation_id.commission_amount",
        string="Paymob Fee",
        readonly=True,
        currency_field="currency_id",
    )
    paymob_net_settlement = fields.Monetary(
        related="paymob_reconciliation_id.net_settlement_amount",
        string="Paymob Net Settlement",
        readonly=True,
        currency_field="currency_id",
    )
    shipping_cost_id = fields.Many2one(
        "shopify.shipping.cost.line", index=True, ondelete="set null"
    )
    base_amount = fields.Monetary(
        string="Original / Expected", currency_field="currency_id"
    )
    actual_amount = fields.Monetary(
        string="Collected / Actual", currency_field="currency_id"
    )
    amount = fields.Monetary(string="Adjustment Amount", currency_field="currency_id")
    source_date = fields.Date()
    message = fields.Text()
    proposed_debit_account_id = fields.Many2one(
        "account.account",
        string="Debit Account",
        compute="_compute_proposed_entry_accounts",
        help="Account the draft entry will debit. Campaign and commission "
        "entries never use Accounts Receivable.",
    )
    proposed_credit_account_id = fields.Many2one(
        "account.account",
        string="Credit Account",
        compute="_compute_proposed_entry_accounts",
        help="Account the draft entry will credit. Paymob clearing for "
        "campaign and commission drafts.",
    )

    _idempotency_key_uniq = models.Constraint(
        "unique(idempotency_key)",
        "An adjustment with this reconciliation key already exists.",
    )


    # ------------------------------------------------------------------
    # Upsert (idempotent)
    # ------------------------------------------------------------------
    @api.model
    def _upsert(self, vals):
        """Create or refresh one adjustment identified by ``idempotency_key``.

        An adjustment whose document was already generated (state done /
        superseded / skipped with a move) is never modified.
        """
        key = vals.get("idempotency_key")
        if not key:
            raise UserError(_("Adjustment requires an idempotency key."))
        existing = self.sudo().search([("idempotency_key", "=", key)], limit=1)
        if not existing:
            return self.sudo().create(vals)
        if vals.get("invoice_id") and not existing.invoice_id:
            existing.write({"invoice_id": vals["invoice_id"]})
        if existing.move_id or existing.state not in OPEN_STATES:
            if (
                existing.move_id
                and existing.move_id.state == "draft"
                and vals.get("amount") is not None
                and not core.is_zero(vals["amount"] - (existing.amount or 0))
            ):
                existing._sync_draft_entry_amount(vals["amount"])
            return existing
        updatable = {
            k: v
            for k, v in vals.items()
            if k
            in (
                "direction",
                "state",
                "sale_order_id",
                "invoice_id",
                "base_amount",
                "actual_amount",
                "amount",
                "external_ref",
                "source_date",
                "message",
                "currency_id",
            )
        }
        existing.write(updatable)
        return existing

    # ------------------------------------------------------------------
    # Document generation
    # ------------------------------------------------------------------
    def _config(self):
        self.ensure_one()
        return self.env["shopify.finance.config"]._get_for_company(self.company_id)

    @api.depends("category", "direction", "company_id")
    def _compute_proposed_entry_accounts(self):
        for rec in self:
            config = False
            if rec.company_id:
                config = self.env["shopify.finance.config"]._get_for_company(rec.company_id)
            debit = credit = self.env["account.account"]
            if config and rec.category == core.CAT_PAYMOB_DISCOUNT and rec.direction == "clearing":
                debit = config.paymob_discount_account_id
                invoice = rec._posted_customer_invoice()
                credit = invoice.line_ids.filtered(lambda l: l.account_id.account_type == "asset_receivable").account_id[:1]
            elif config and rec.category == core.CAT_PAYMOB_COMMISSION and rec.direction == "expense":
                debit = config.paymob_commission_account_id
                credit = config.paymob_clearing_account_id
            elif config and rec.category == core.CAT_POSTA_SHIPPING_FEE:
                if rec.direction == core.POSTA_DIR_ACCRUAL:
                    debit = config.shipping_payable_account_id
                elif rec.direction == core.POSTA_DIR_EXPENSE:
                    debit = config.shipping_expense_account_id
                if rec.sale_order_id and rec.direction in (
                    core.POSTA_DIR_ACCRUAL,
                    core.POSTA_DIR_EXPENSE,
                ):
                    pay_ctx = rec.env["shopify.shipping.cost.line"]._payment_context_for_order(
                        rec.sale_order_id
                    )
                    account_id = pay_ctx.get("collection_account_id")
                    if account_id:
                        credit = rec.env["account.account"].browse(account_id)
            rec.proposed_debit_account_id = debit
            rec.proposed_credit_account_id = credit

    def _existing_move_for_key(self):
        self.ensure_one()
        return (
            self.env["account.move"]
            .sudo()
            .search([("shopify_adjustment_key", "=", self.idempotency_key)], limit=1)
        )

    def _paymob_autopost_transaction_eligible(self):
        """Whether the linked Paymob reconciliation row allows autopost."""
        self.ensure_one()
        recon = self.paymob_reconciliation_id
        if not recon:
            return False
        minimum = core.parse_minimum_paymob_id(
            self.env["ir.config_parameter"].sudo().get_param(
                "shopify.paymob_recon.min_paymob_id"
            )
        )
        return core.paymob_autopost_transaction_eligible(
            transaction_type=recon.transaction_type,
            success=recon.transaction_success,
            pending=recon.transaction_pending,
            sync_status=recon.sync_status,
            has_sale_order=bool(recon.sale_order_id),
            paymob_transaction_ref=recon.paymob_transaction_ref,
            minimum_paymob_id=minimum,
        )

    def _resolve_autopost(self, config):
        """Post only Paymob commission/campaign docs during live mirror ingest."""
        self.ensure_one()
        if not config or not config.auto_post_adjustments:
            return False
        if not self.env.context.get("izone_paymob_live_ingest"):
            return False
        txn_ok = self._paymob_autopost_transaction_eligible()
        return core.paymob_autopost_adjustment_eligible(
            category=self.category,
            direction=self.direction,
            amount=self.amount,
            transaction_eligible=txn_ok,
        )

    def _posted_customer_invoice(self):
        """Customer invoice to credit. Posted is preferred; a draft is usable.

        The Paymob discount credit itself stays draft unless auto-post is on.
        A draft source invoice is enough to build that draft credit note.
        """
        self.ensure_one()
        if (
            self.invoice_id
            and self.invoice_id.state in ("posted", "draft")
            and self.invoice_id.move_type == "out_invoice"
        ):
            return self.invoice_id
        order = self.sale_order_id
        if not order:
            return self.env["account.move"]
        invoices = order.invoice_ids.filtered(
            lambda m: m.state in ("posted", "draft") and m.move_type == "out_invoice"
        ).sorted("id")
        posted = invoices.filtered(lambda m: m.state == "posted")
        return (posted or invoices)[-1:]

    @api.model
    def find_economic_event_duplicates(self, company_id, shipment_ref, categories=None):
        categories = categories or (core.CAT_POSTA_SHIPPING_FEE, core.CAT_SHIPPING_DIFF)
        if not shipment_ref:
            return self.browse()
        return self.sudo().search(
            [
                ("company_id", "=", company_id),
                ("category", "in", list(categories)),
                ("external_ref", "=", shipment_ref),
            ]
        )

    def _sync_draft_entry_amount(self, amount):
        """Update a draft journal entry to reflect a revised allocation (never touches posted moves)."""
        self.ensure_one()
        amount = core.round_money(abs(amount))
        move = self.move_id
        if move and move.state == "posted":
            raise UserError(_("Posted journal entries cannot be modified by settlement processing."))
        if not move or move.state != "draft":
            raise UserError(_("Only draft journal entries can be updated from allocation changes."))
        self.write({"amount": amount, "actual_amount": amount})
        line_cmds = []
        for line in move.line_ids.filtered(lambda l: l.display_type not in ("line_section", "line_note")):
            if line.debit:
                line_cmds.append((1, line.id, {"debit": amount, "credit": 0.0}))
            elif line.credit:
                line_cmds.append((1, line.id, {"debit": 0.0, "credit": amount}))
        if line_cmds:
            move.with_context(check_move_validity=False).write({"line_ids": line_cmds})
        return True

    @api.model
    def action_backfill_posta_source_invoices(self):
        Ship = self.env["shopify.shipping.cost.line"].sudo()
        updated = 0
        for adj in self.sudo().search(
            [("category", "=", core.CAT_POSTA_SHIPPING_FEE), ("invoice_id", "=", False)]
        ):
            cost = Ship.search([("posta_fee_adjustment_id", "=", adj.id)], limit=1)
            order = adj.sale_order_id or (cost.sale_order_id if cost else False)
            if not order:
                continue
            inv_id = Ship._post_posta_invoice_id(order)
            if inv_id:
                adj.write({"invoice_id": inv_id})
                updated += 1
        return updated

    def _sync_message_with_move(self):
        Ship = self.env["shopify.shipping.cost.line"].sudo()
        Batch = self.env["shopify.posta.shipping.fee.batch"].sudo()
        for adj in self.filtered("move_id"):
            move = adj.move_id
            if move.state == "posted":
                adj.write(
                    {
                        "message": _("Journal entry %(name)s posted.")
                        % {"name": move.display_name},
                    }
                )
            elif move.state == "draft":
                adj.write(
                    {
                        "message": _("Journal entry %(name)s saved as draft.")
                        % {"name": move.display_name},
                    }
                )
            if adj.category == "posta_shipping_fee":
                costs = Ship.search([("posta_fee_adjustment_id", "=", adj.id)])
                costs.write({"message": False})
                if move.state == "posted":
                    costs.write({"state": "adjusted"})
                owners = costs.mapped(lambda c: (c.posta_settlement_owner or c.statement_ref or "").strip())
                for owner in {o for o in owners if o}:
                    batch = Batch.search([("settlement_ref", "=", owner)], limit=1)
                    if batch:
                        batch.try_auto_close_from_accounting()

    def action_repair_done_without_move(self):
        repaired = self.filtered(lambda r: r.state == "done" and not r.move_id)
        repaired.write({"state": "draft", "message": _("Recovered: document was missing.")})
        return True

    def action_generate_document(self):
        """Generate the accounting document for open adjustments (idempotent)."""
        for rec in self:
            if rec.move_id:
                continue
            if rec.state not in ("draft", "pending_config", "error"):
                continue
            rec._check_paymob_document()
            if rec.category == core.CAT_POSTA_SHIPPING_FEE:
                try:
                    rec._check_posta_shipping_fee_document()
                except UserError as err:
                    if rec.state == "review":
                        continue
                    rec.write({"state": "error", "message": str(err)})
                    continue
            existing = rec._existing_move_for_key()
            if existing:
                rec.write(
                    {
                        "move_id": existing.id,
                        "state": "done",
                        "message": _("Existing document %s linked (no duplicate created).")
                        % existing.display_name,
                    }
                )
                continue
            try:
                with self.env.cr.savepoint():
                    rec._generate_document()
            except UserError as err:
                rec.write({"state": "error", "message": str(err)})
            except Exception as err:  # pragma: no cover - defensive
                _logger.exception("iZone adjustment %s failed", rec.idempotency_key)
                rec.write({"state": "error", "message": str(err)})
        return True

    def _check_posta_shipping_fee_document(self):
        self.ensure_one()
        if self.category != core.CAT_POSTA_SHIPPING_FEE:
            return
        if self.direction == "review":
            return
        self.env.cr.execute(
            "SELECT pg_advisory_xact_lock(hashtext(%s))",
            ["posta-fee-adj:%s:%s" % (self.company_id.id, self.external_ref or self.idempotency_key)],
        )
        duplicates = self.search(
            [
                ("company_id", "=", self.company_id.id),
                ("category", "=", core.CAT_POSTA_SHIPPING_FEE),
                ("idempotency_key", "=", self.idempotency_key),
                ("id", "!=", self.id),
                ("move_id.state", "in", ["draft", "posted"]),
            ]
        )
        if duplicates:
            raise UserError(_("Duplicate Posta shipping fee adjustment; review existing entries."))

    def _check_paymob_document(self):
        """One active document per transaction/category, including legacy keys."""
        self.ensure_one()
        recon = self.paymob_reconciliation_id
        if self.category not in (core.CAT_PAYMOB_DISCOUNT, core.CAT_PAYMOB_COMMISSION):
            return
        if not recon:
            raise UserError(_("Paymob reconciliation evidence is required."))
        self.env.cr.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [
            "izone-paymob:%s:%s" % (self.company_id.id, recon.paymob_transaction_ref)
        ])
        others = self.search([
            ("company_id", "=", self.company_id.id),
            ("category", "=", self.category),
            ("external_ref", "=", self.external_ref),
            ("id", "!=", self.id),
            ("move_id.state", "in", ["draft", "posted"]),
        ])
        if others:
            raise UserError(_("Another Paymob document exists for this transaction; review it first."))

    def _missing(self, config, field_names):
        missing = [
            config._fields[name].string for name in field_names if not config or not config[name]
        ]
        if missing:
            self.write(
                {
                    "state": "pending_config",
                    "message": _("Missing iZone finance configuration: %s") % ", ".join(missing),
                }
            )
            return True
        return False

    def _generate_document(self):
        self.ensure_one()
        config = self._config()
        if core.is_zero(self.amount):
            self.write({"state": "skipped", "message": _("Zero amount; nothing to generate.")})
            return
        if self.category == core.CAT_PAYMOB_DISCOUNT:
            if self.direction != "clearing":
                self.write({"state": "review", "message": _("Over-collection: manual review required.")})
                return
            if self._missing(
                config,
                ["adjustment_journal_id", "paymob_discount_account_id", "paymob_clearing_account_id"],
            ):
                return
            invoice = self._posted_customer_invoice()
            if not invoice:
                raise UserError(_("Invoice required before creating the Paymob discount credit."))
            if invoice.currency_id != self.currency_id:
                raise UserError(_("Paymob discount currency differs from invoice currency."))
            recon = self.paymob_reconciliation_id
            if recon and abs(invoice.amount_total - recon._merchant_collected()) <= 0.01:
                self.write({"state": "skipped", "message": _("Discount already included in invoice.")})
                return
            if self.amount > invoice.amount_total:
                raise UserError(_("Paymob discount exceeds invoice total."))
            if recon and recon.paymob_discount_explicit:
                move = self._create_entry(
                    config.adjustment_journal_id,
                    config.paymob_discount_account_id,
                    config.paymob_clearing_account_id,
                    _("Paymob campaign discount (txn %s)") % (self.external_ref or ""),
                )
            else:
                move = self._create_customer_credit_note(invoice, [{
                    "name": _("Paymob campaign discount %s") % self.external_ref,
                    "quantity": 1.0,
                    "price_unit": self.amount,
                    "account_id": config.paymob_discount_account_id.id,
                    # Implicit payment gap: credit note reduces receivable (draft).
                    "tax_ids": [(6, 0, [])],
                }])
            self._finish(move, post=self._resolve_autopost(config))
        elif self.category == core.CAT_PAYMOB_COMMISSION:
            if self.direction != "expense":
                self.write({"state": "skipped", "message": _("Commission already recognized in a posted payout; skipped.")})
                return
            if self._missing(
                config,
                ["adjustment_journal_id", "paymob_commission_account_id", "paymob_clearing_account_id"],
            ):
                return
            if self.paymob_reconciliation_id and self.paymob_reconciliation_id._settled_payout_lines():
                self.write({"state": "skipped", "message": _("Commission already included in posted payout.")})
                return
            move = self._create_entry(
                config.adjustment_journal_id,
                config.paymob_commission_account_id,
                config.paymob_clearing_account_id,
                _("Paymob total fees (txn %s)") % (self.external_ref or ""),
            )
            self._finish(move, post=self._resolve_autopost(config))
        elif self.category == core.CAT_SHIPPING_DIFF:
            if self._missing(
                config,
                ["adjustment_journal_id", "shipping_expense_account_id", "shipping_payable_account_id"],
            ):
                return
            debit, credit = config.shipping_expense_account_id, config.shipping_payable_account_id
            if self.direction == "cost_decrease":
                debit, credit = credit, debit
            move = self._create_entry(
                config.adjustment_journal_id,
                debit,
                credit,
                _("Carrier shipping fee difference (%s)") % (self.external_ref or ""),
            )
            self._finish(move, post=config.auto_post_adjustments)
        elif self.category == core.CAT_POSTA_SHIPPING_FEE:
            if self.direction == core.POSTA_DIR_SETTLED:
                self.write(
                    {
                        "state": "skipped",
                        "message": _("Fee already deducted during settlement; no entry."),
                    }
                )
                return
            if self.direction == "review":
                self.write({"state": "review", "message": self.message or _("Ambiguous payment.")})
                return
            order = self.sale_order_id
            if not order:
                self.write({"state": "error", "message": _("Sale order required for Posta fee.")})
                return
            pay_ctx = self.env["shopify.shipping.cost.line"]._payment_context_for_order(order)
            if pay_ctx["status"] == pay_resolver._RESOLUTION_MISSING:
                missing = pay_ctx.get("collection_reason", "collection account")
                self.write(
                    {
                        "state": "pending_config",
                        "message": _("Missing payment configuration (%s).") % missing,
                    }
                )
                return
            if pay_ctx["status"] == pay_resolver._RESOLUTION_REVIEW:
                self.write(
                    {
                        "state": "review",
                        "message": _("Ambiguous payment method (%s).") % pay_ctx.get("class_reason"),
                    }
                )
                return
            collection = self.env["account.account"].browse(pay_ctx["collection_account_id"])
            if self.direction == core.POSTA_DIR_ACCRUAL:
                if self._missing(
                    config,
                    ["adjustment_journal_id", "shipping_payable_account_id"],
                ):
                    return
                debit = config.shipping_payable_account_id
            elif self.direction == core.POSTA_DIR_EXPENSE:
                if self._missing(
                    config,
                    ["adjustment_journal_id", "shipping_expense_account_id"],
                ):
                    return
                debit = config.shipping_expense_account_id
            else:
                self.write({"state": "review", "message": _("Unknown Posta fee direction.")})
                return
            if not collection:
                self.write({"state": "pending_config", "message": _("Collection account missing.")})
                return
            move = self._create_entry(
                config.adjustment_journal_id,
                debit,
                collection,
                _("Posta/Bosta shipping fee (%s)") % (self.external_ref or ""),
            )
            # Never auto-post Posta fees until finance approves (separate from Paymob autopost).
            self._finish(move, post=bool(config.auto_post_posta_shipping_fees))
        elif self.category == core.CAT_UNDELIVERED_SHIPPING:
            if self.direction != core.POLICY_DRAFT_CREDIT_NOTE:
                self.write({"state": "review", "message": self.message or _("Flagged for review (policy).")})
                return
            invoice = self._posted_customer_invoice()
            if not invoice:
                self.write({"state": "error", "message": _("No posted customer invoice to credit.")})
                return
            lines = self._undelivered_shipping_credit_lines(invoice)
            if not lines:
                self.write({"state": "error", "message": _("No shipping line found on the invoice.")})
                return
            move = self._create_customer_credit_note(invoice, lines)
            # Undelivered shipping credit notes are NEVER posted automatically.
            self._finish(move, post=False)
        else:  # pragma: no cover
            raise UserError(_("Unknown adjustment category %s") % self.category)

    def _undelivered_shipping_credit_lines(self, invoice):
        shipping_lines = invoice.invoice_line_ids.filtered(
            lambda l: l.display_type == "product"
            and any(sl._izone_is_delivery_line() for sl in l.sale_line_ids)
        )
        if not shipping_lines:
            return []
        line = shipping_lines[0]
        return [
            {
                "product_id": line.product_id.id,
                "name": _("Shipping reversal — order not delivered"),
                "quantity": 1.0,
                "price_unit": self.amount,
                "account_id": line.account_id.id,
                # Invoiced shipping amount is tax-included; credit without
                # tax to avoid over-crediting. Finance to confirm VAT handling.
                "tax_ids": [(6, 0, [])],
            }
        ]

    def _create_customer_credit_note(self, invoice, line_vals):
        self.ensure_one()
        order = self.sale_order_id
        return (
            self.env["account.move"]
            .sudo()
            .create(
                {
                    "move_type": "out_refund",
                    "partner_id": invoice.partner_id.id,
                    "journal_id": invoice.journal_id.id,
                    "currency_id": invoice.currency_id.id,
                    "invoice_origin": order.name if order else invoice.invoice_origin,
                    "reversed_entry_id": invoice.id,
                    "ref": "%s [%s]" % (self.name, self.idempotency_key),
                    "shopify_adjustment_key": self.idempotency_key,
                    "shopify_adjustment_id": self.id,
                    "invoice_line_ids": [(0, 0, vals) for vals in line_vals],
                }
            )
        )

    def _create_entry(self, journal, debit_account, credit_account, label):
        self.ensure_one()
        partner = self.sale_order_id.partner_id if self.sale_order_id else False
        amount = core.round_money(abs(self.amount))
        return (
            self.env["account.move"]
            .sudo()
            .create(
                {
                    "move_type": "entry",
                    "journal_id": journal.id,
                    "date": self.source_date or fields.Date.context_today(self),
                    "ref": "%s [%s]" % (label, self.idempotency_key),
                    "shopify_adjustment_key": self.idempotency_key,
                    "shopify_adjustment_id": self.id,
                    "line_ids": [
                        (
                            0,
                            0,
                            {
                                "name": label,
                                "account_id": debit_account.id,
                                "debit": amount,
                                "credit": 0.0,
                                "partner_id": partner.id if partner else False,
                            },
                        ),
                        (
                            0,
                            0,
                            {
                                "name": label,
                                "account_id": credit_account.id,
                                "debit": 0.0,
                                "credit": amount,
                                "partner_id": partner.id if partner else False,
                            },
                        ),
                    ],
                }
            )
        )

    def _finish(self, move, post=False):
        posted = False
        if post:
            try:
                with self.env.cr.savepoint():
                    move.action_post()
                posted = True
            except Exception as err:
                _logger.exception(
                    "iZone adjustment %s auto-post failed", self.idempotency_key
                )
                self.write(
                    {
                        "move_id": move.id,
                        "state": "error",
                        "message": _("Document created but posting failed: %s") % err,
                    }
                )
                return
        self.write({"move_id": move.id, "state": "done"})
        self._sync_message_with_move()
        if self.sale_order_id:
            self.sale_order_id.message_post(
                body=_("iZone reconciliation document %(doc)s generated for %(name)s.")
                % {"doc": move.display_name, "name": self.name}
            )

    def action_skip(self):
        self.filtered(lambda r: not r.move_id).write(
            {"state": "skipped", "message": _("Skipped manually.")}
        )
        return True

    def action_reopen(self):
        self.filtered(lambda r: not r.move_id and r.state in ("skipped", "review", "error")).write(
            {"state": "draft"}
        )
        return True
