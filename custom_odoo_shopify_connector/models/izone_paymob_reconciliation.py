# -*- coding: utf-8 -*-
"""Paymob <-> Shopify / Odoo order reconciliation (Requirement 1).

Source of Paymob data: the already installed ``petspot_paymob_sync`` mirror
(model ``paymob.sync.transaction``, filled from Paymob's transaction inquiry
API by that module). This connector does NOT depend on that module (soft
integration: used only when the model exists) and does not call Paymob
itself. No Paymob webhook/HMAC contract is implemented here because the
Shopify-side Paymob payment callbacks are not delivered to Odoo; see
docs/izone-finance/README.md for the contract information still required.
"""
import json
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services import izone_finance_core as core

_logger = logging.getLogger(__name__)

LAST_SYNC_PARAM = "shopify.paymob_recon.last_mirror_write_date"
MIN_PAYMOB_ID_PARAM = "shopify.paymob_recon.min_paymob_id"


class ShopifyPaymobReconciliation(models.Model):
    _name = "shopify.paymob.reconciliation"
    _description = "Paymob Order Reconciliation"
    _order = "transaction_date desc, id desc"

    name = fields.Char(required=True, index=True)
    idempotency_key = fields.Char(required=True, index=True, copy=False, readonly=True)
    source = fields.Selection(
        [("paymob_mirror", "Paymob mirror (petspot_paymob_sync)"), ("manual", "Manual / API")],
        default="manual",
        required=True,
    )
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True
    )
    currency_id = fields.Many2one(
        "res.currency", default=lambda self: self.env.company.currency_id
    )
    paymob_transaction_ref = fields.Char(string="Paymob Transaction ID", required=True, index=True)
    paymob_order_ref = fields.Char(string="Paymob Order ID", index=True)
    merchant_order_ref = fields.Char(string="Merchant Order Reference", index=True)
    paymob_mirror_id = fields.Integer(
        string="Mirror Record ID", index=True, help="paymob.sync.transaction id (soft link)."
    )
    transaction_type = fields.Char()
    transaction_success = fields.Boolean()
    transaction_pending = fields.Boolean()
    transaction_date = fields.Datetime(index=True)

    sale_order_id = fields.Many2one("sale.order", index=True, ondelete="set null")
    shopify_order_id = fields.Char(related="sale_order_id.shopify_order_id", store=True, index=True)
    shopify_order_name = fields.Char(related="sale_order_id.name", store=True, string="Order")
    match_reason = fields.Char()

    original_amount = fields.Monetary(
        currency_field="currency_id",
        string="Order Total",
        help="Shopify / Odoo sale order total used as the reconciliation baseline.",
    )
    gross_amount = fields.Monetary(
        currency_field="currency_id",
        string="Gross Customer Payment",
        help="Card amount charged (Paymob amount_cents). Includes instant-refund CAF "
        "when the customer opted in. After the Paymob campaign discount and before "
        "Paymob fees. Not the Shopify order total.",
    )
    collected_amount = fields.Monetary(
        currency_field="currency_id",
        string="Gross Customer Payment (legacy)",
        help="Deprecated alias of Gross Customer Payment. Kept for compatibility; "
        "always equals gross_amount.",
    )
    commission_amount = fields.Monetary(
        currency_field="currency_id",
        string="Paymob Total Fees",
        help="Paymob total fees (fees / accept_fees), including VAT inside that total. "
        "Merchant expense. Never a customer discount and never deducted from a refund.",
    )
    paymob_order_amount = fields.Monetary(
        currency_field="currency_id",
        string="Paymob Order Amount",
        help="Paymob discount_details original_amount_cents, before the Paymob discount.",
    )
    paymob_discount_amount = fields.Monetary(
        currency_field="currency_id",
        string="Paymob Campaign Discount",
        help="Explicit Paymob campaign amount from discount_details "
        "discount_amount_cents. Credits invoice receivables once when the "
        "invoice does not already include the discount. Excludes CAF.",
    )
    paymob_caf_amount = fields.Monetary(
        currency_field="currency_id",
        string="Paymob CAF",
        help="Instant-refund convenience fee paid by the customer and included "
        "in the card charge. Not a campaign discount and not Paymob commission. "
        "Displayed only; it is not posted.",
    )
    paymob_discount_explicit = fields.Boolean(
        string="Explicit Paymob Discount",
        help="True when the stored payload contained discount_details. "
        "An explicit discount replaces the generic order-minus-paid gap.",
    )
    net_settlement_amount = fields.Monetary(
        currency_field="currency_id",
        string="Net Paymob Settlement",
        help="Merchant settlement: card charge − CAF − Paymob fee. "
        "The fee already includes VAT. Independent of the Shopify fee estimate.",
    )
    difference_amount = fields.Monetary(
        currency_field="currency_id",
        string="Payment Difference",
        help="Order Total − Gross Customer Payment. Positive = customer paid less. "
        "Paymob fees are NOT included in this difference.",
    )
    sync_status = fields.Selection(
        [
            ("pending", "Pending"),
            ("unmatched", "Order Not Found"),
            ("ambiguous", "Ambiguous Order"),
            ("matched", "Matched (amounts equal)"),
            ("mismatch", "Amount Difference"),
            ("reconciled", "Reconciled"),
            ("ignored", "Ignored (not a successful sale)"),
            ("error", "Error"),
        ],
        default="pending",
        required=True,
        index=True,
    )
    message = fields.Text()
    raw_payload = fields.Text(string="Raw Payload (audit)")
    adjustment_ids = fields.One2many(
        "shopify.financial.adjustment", "paymob_reconciliation_id", string="Adjustments"
    )

    _idempotency_key_uniq = models.Constraint(
        "unique(idempotency_key)",
        "This Paymob transaction was already recorded.",
    )

    # ------------------------------------------------------------------
    # Ingestion
    # ------------------------------------------------------------------
    @api.model
    def _key_for(self, paymob_transaction_ref):
        return core.make_idempotency_key("paymob", "txn", paymob_transaction_ref)

    @api.model
    def ingest_transaction(self, values, source="manual"):
        """Create or refresh the reconciliation row for one Paymob transaction.

        ``values`` keys (all optional except paymob_id):
        paymob_id, paymob_order_id, merchant_order_id,
        amount (gross by default), fee_amount, net_amount, gross_amount,
        amount_is_net (True when ``amount`` is the net settlement),
        transaction_date, success, pending, transaction_type, raw_json,
        mirror_id, company_id, currency_id.

        Amounts are normalized to Gross / Fee / Net where
        Gross = Net + Fee. Reconciliation compares Gross to the order total.
        The Paymob fee is never treated as a customer short-payment.

        Idempotent: the same transaction always maps to the same record and
        adjustments are keyed per transaction, so repeated events never
        duplicate accounting documents.
        """
        values = values or {}
        paymob_id = values.get("paymob_id")
        if paymob_id in (None, "", False):
            raise UserError(_("Paymob transaction id is required."))
        key = self._key_for(paymob_id)
        raw = values.get("raw_json")
        if isinstance(raw, (dict, list)):
            raw = json.dumps(raw, default=str)
        amounts = core.resolve_paymob_amounts(
            amount=values.get("amount"),
            fee_amount=values.get("fee_amount"),
            net_amount=values.get("net_amount"),
            gross_amount=values.get("gross_amount"),
            amount_is_net=bool(values.get("amount_is_net")),
        )
        discount_info = core.parse_paymob_discount_details(raw)
        caf_amount = core.parse_paymob_caf_amount(raw)
        amounts["net"] = core.paymob_merchant_net(
            amounts["gross"], caf_amount, amounts["fee"]
        )
        if "paymob_discount_amount" in values:
            discount_info = {
                "explicit": True,
                "order_amount": discount_info.get("order_amount"),
                "discount": core.round_money(values.get("paymob_discount_amount") or 0.0),
                "amount_paid": discount_info.get("amount_paid"),
            }
        if values.get("paymob_order_amount") not in (None, False, ""):
            discount_info["order_amount"] = core.round_money(values.get("paymob_order_amount"))
            discount_info["explicit"] = True
        vals = {
            "paymob_transaction_ref": str(paymob_id),
            "paymob_order_ref": str(values.get("paymob_order_id") or "") or False,
            "merchant_order_ref": str(values.get("merchant_order_id") or "") or False,
            "paymob_mirror_id": values.get("mirror_id") or 0,
            "transaction_type": values.get("transaction_type") or "sale",
            "transaction_success": bool(values.get("success")),
            "transaction_pending": bool(values.get("pending")),
            "transaction_date": values.get("transaction_date") or False,
            "gross_amount": amounts["gross"],
            "collected_amount": amounts["gross"],
            "commission_amount": amounts["fee"],
            "net_settlement_amount": amounts["net"],
            "paymob_order_amount": discount_info.get("order_amount") or 0.0,
            "paymob_discount_amount": discount_info.get("discount") or 0.0,
            "paymob_discount_explicit": bool(discount_info.get("explicit")),
            "paymob_caf_amount": caf_amount,
            "raw_payload": (raw or "")[:20000] or False,
        }
        if values.get("company_id"):
            vals["company_id"] = values["company_id"]
        if values.get("currency_id"):
            vals["currency_id"] = values["currency_id"]
        rec = self.sudo().search([("idempotency_key", "=", key)], limit=1)
        live_ingest = source == "paymob_mirror"
        ctx = {"izone_paymob_live_ingest": live_ingest} if live_ingest else {}
        Adjustment = self.env["shopify.financial.adjustment"]
        open_adjustments = Adjustment
        if rec:
            open_adjustments = rec.adjustment_ids.filtered(
                lambda a: a.state in ("draft", "pending_config", "error") and not a.move_id
            )
            if rec.sync_status == "reconciled" and not open_adjustments:
                return rec
            rec.write(vals)
        else:
            vals.update(
                {
                    "name": _("Paymob %s") % paymob_id,
                    "idempotency_key": key,
                    "source": source,
                }
            )
            rec = self.sudo().create(vals)
        rec.with_context(**ctx)._reconcile()
        if open_adjustments and rec.sync_status == "reconciled":
            config = self.env["shopify.finance.config"]._get_for_company(rec.company_id)
            if config and config.auto_generate_adjustments:
                open_adjustments.with_context(**ctx).action_generate_document()
            rec._update_reconciled_status()
        return rec

    # ------------------------------------------------------------------
    # Matching & amounts
    # ------------------------------------------------------------------
    def _candidate_orders(self, ref):
        SaleOrder = self.env["sale.order"].sudo()
        domain = [
            ("company_id", "=", self.company_id.id),
            ("state", "!=", "cancel"),
            "|",
            "|",
            "|",
            ("shopify_order_id", "=", ref),
            ("name", "=", ref),
            ("name", "=", "#" + ref),
            ("client_order_ref", "=", ref),
        ]
        return SaleOrder.search(domain, limit=3)

    def _duplicate_merchant_orders(self):
        """Other successful sales that reuse this merchant order id."""
        self.ensure_one()
        ref = (self.merchant_order_ref or "").strip()
        if not ref:
            return self.browse()
        return self.sudo().search(
            [
                ("id", "!=", self.id),
                ("merchant_order_ref", "=", ref),
                ("transaction_type", "=", "sale"),
                ("transaction_success", "=", True),
                ("transaction_pending", "=", False),
            ]
        )

    def _mirror_transaction(self):
        self.ensure_one()
        if not self._mirror_available():
            return self.env["paymob.sync.transaction"]
        Mirror = self.env["paymob.sync.transaction"].sudo()
        if self.paymob_mirror_id:
            txn = Mirror.browse(self.paymob_mirror_id).exists()
            if txn:
                return txn
        return Mirror.search(
            [("paymob_id", "=", int(self.paymob_transaction_ref))],
            limit=1,
        )

    def _hydrate_merchant_reference(self):
        """Copy verified merchant ids from the mirror payload when the row is empty."""
        self.ensure_one()
        ref = (self.merchant_order_ref or "").strip()
        if ref:
            return ref
        mirror = self._mirror_transaction()
        candidate = (mirror.merchant_order_id or "").strip() if mirror else ""
        if not candidate:
            candidate = core.parse_paymob_merchant_order_id(
                mirror.raw_json if mirror else self.raw_payload
            )
        if candidate:
            self.sudo().write({"merchant_order_ref": candidate})
            return candidate
        return ""

    def _matching_reference_candidates(self):
        """Deterministic merchant refs used for sale-order matching (preserve case)."""
        self.ensure_one()
        merchant = (self.merchant_order_ref or "").strip()
        mirror = self._mirror_transaction()
        payload = mirror.raw_json if mirror else self.raw_payload
        if not merchant:
            merchant = core.parse_paymob_merchant_order_id(payload)
        refs = []
        for raw in (merchant,):
            if not raw:
                continue
            text = str(raw).strip()
            if text and text not in refs:
                refs.append(text)
        return refs

    def _match_by_shopify_payment_id(self, merchant_ref=None):
        """Exact match of Paymob merchant_order_id to Shopify payment_id.

        Zero stored references, or more than one order, does not match.
        Amount and time are not consulted.
        """
        self.ensure_one()
        ref = (merchant_ref or self.merchant_order_ref or "").strip()
        if not ref:
            return self.env["sale.order"], "unmatched"
        duplicates = self._duplicate_merchant_orders()
        if duplicates:
            automatic = duplicates.filtered(
                lambda row: (row.match_reason or "").startswith("matched:shopify_payment_id")
            )
            if automatic:
                automatic.write(
                    {
                        "sale_order_id": False,
                        "match_reason": "ambiguous:duplicate_merchant_order_id",
                        "sync_status": "ambiguous",
                        "message": "More than one Paymob sale uses this merchant order id.",
                    }
                )
            return self.env["sale.order"], "ambiguous:duplicate_merchant_order_id"
        payments = self.env["shopify.external.payment"].sudo().search(
            [
                ("external_payment_id", "=", ref),
                ("kind", "=", "sale"),
                ("status", "=", "success"),
            ]
        )
        orders = payments.sale_order_id.filtered(
            lambda order: order.state != "cancel" and order.company_id == self.company_id
        )
        if len(orders) == 1:
            return orders, "matched:shopify_payment_id"
        if len(orders) > 1:
            return self.env["sale.order"], "ambiguous:shopify_payment_id"
        return self.env["sale.order"], "unmatched"

    def _match_sale_order(self):
        self.ensure_one()
        if self.sale_order_id and not (self.match_reason or "").startswith("matched:shopify_payment_id"):
            return self.sale_order_id, self.match_reason or "linked"
        merchant = self._hydrate_merchant_reference()
        payment_order, payment_reason = self._match_by_shopify_payment_id(merchant_ref=merchant)
        if payment_order or payment_reason.startswith("ambiguous"):
            return payment_order, payment_reason
        if self.sale_order_id:
            return self.sale_order_id, self.match_reason or "linked"
        originals = {}
        for raw in self._matching_reference_candidates():
            norm = core.normalize_order_ref(raw)
            if norm and norm not in originals:
                originals[norm] = str(raw).strip().lstrip("#").strip()
        refs = list(originals)
        index = {}
        for ref in refs:
            orders = self._candidate_orders(ref)
            if originals[ref] != ref:
                orders |= self._candidate_orders(originals[ref])
            index[ref] = orders.ids
        order_id, reason = core.match_order_candidates(refs, index)
        return self.env["sale.order"].browse(order_id) if order_id else self.env["sale.order"], reason

    def _payment_baseline(self, order):
        return core.paymob_payment_baseline(
            order.amount_total,
            order.shopify_order_total,
            self._discount_invoice_total(order),
        )

    def _original_amount(self, order):
        return self._payment_baseline(order)

    def _fee_already_modeled(self, order):
        # Estimates and customer fee lines are not company expense evidence.
        lines = self._settled_payout_lines()
        if lines and (len(lines) != 1 or abs(lines.fee_amount - self.commission_amount) > 0.01):
            raise UserError(_("Posted payout fee differs from reconciliation; manual review required."))
        return bool(lines)

    def _settled_payout_lines(self):
        self.ensure_one()
        return self.env["shopify.paymob.payout.line"].search([
            ("paymob_transaction_id", "=", int(self.paymob_transaction_ref)),
            ("payout_id.account_move_id.state", "=", "posted"),
            ("payout_id.account_move_id.company_id", "=", self.company_id.id),
        ])

    def _merchant_collected(self):
        self.ensure_one()
        return core.round_money(self.gross_amount - self.paymob_caf_amount)

    def _order_payment_residual(self):
        """Unexplained gap at order level (aggregates sibling captures)."""
        self.ensure_one()
        order = self.sale_order_id
        if not order:
            return core.paymob_reconciliation_residual(
                self.original_amount,
                self._merchant_collected(),
                self.paymob_caf_amount,
                self.paymob_discount_amount if self.paymob_discount_explicit else 0.0,
            )
        siblings = self.search(
            [
                ("sale_order_id", "=", order.id),
                ("transaction_success", "=", True),
                ("transaction_pending", "=", False),
                ("transaction_type", "in", ("sale", False, "")),
                ("sync_status", "in", ("matched", "mismatch", "reconciled")),
            ]
        )
        baseline = siblings[:1]._payment_baseline(order)
        gross = core.round_money(sum(siblings.mapped(lambda r: r._merchant_collected())))
        caf = core.round_money(sum(siblings.mapped("paymob_caf_amount")))
        campaign = core.round_money(
            sum(
                s.paymob_discount_amount
                for s in siblings
                if s.paymob_discount_explicit
            )
        )
        return core.paymob_reconciliation_residual(baseline, gross, caf, campaign)

    def _discount_invoice_total(self, order):
        invoices = order.invoice_ids.filtered(
            lambda m: m.move_type == "out_invoice" and m.state != "cancel"
        )
        return core.round_money(sum(invoices.mapped("amount_total"))) if invoices else order.amount_total

    def _reconcile_order_paymob_set(self, order):
        """Apply order-level Paymob aggregation for all captures on ``order``."""
        Recon = self.env["shopify.paymob.reconciliation"]
        recons = Recon.search(
            [
                ("sale_order_id", "=", order.id),
                ("company_id", "=", order.company_id.id),
                ("transaction_success", "=", True),
                ("transaction_pending", "=", False),
                ("transaction_type", "in", ("sale", False, "")),
            ],
            order="transaction_date asc, id asc",
        )
        if not recons:
            return
        baseline = recons[:1]._payment_baseline(order)
        packed = core.reconcile_paymob_order_transactions(
            baseline, recons.mapped(lambda r: r._merchant_collected())
        )
        order_recon = packed["order"]
        status = (
            "matched" if order_recon["status"] == core.RECON_MATCH else "mismatch"
        )
        for rec, txn in zip(recons, packed["transactions"]):
            message = False
            if txn["partial"]:
                message = _(
                    "Partial Paymob capture (%(parts)s). Order obligation %(obl)s, "
                    "total collected %(col)s, residual %(res)s."
                ) % {
                    "parts": len(recons),
                    "obl": baseline,
                    "col": order_recon["collected"],
                    "res": order_recon["difference"],
                }
            rec.write(
                {
                    "original_amount": baseline,
                    "difference_amount": txn["difference"],
                    "sync_status": status,
                    "message": message,
                }
            )
        for rec in recons:
            rec._sync_adjustments(order)
        recons[:1]._sync_amounts_to_sale_order(order)

    def _reconcile(self):
        orders_to_refresh = self.env["sale.order"]
        for rec in self:
            if rec.transaction_type not in ("sale", False, "") or not rec.transaction_success or rec.transaction_pending:
                rec.write(
                    {
                        "sync_status": "ignored",
                        "message": _("Not a completed sale (type=%(t)s success=%(s)s pending=%(p)s); "
                                     "refunds/voids are reconciled through Shopify refunds.")
                        % {"t": rec.transaction_type, "s": rec.transaction_success, "p": rec.transaction_pending},
                    }
                )
                continue
            order, reason = rec._match_sale_order()
            if not order:
                rec.write(
                    {
                        "sync_status": "ambiguous" if reason.startswith("ambiguous") else "unmatched",
                        "match_reason": reason,
                        "message": _("No unique sale order for merchant ref %(m)s / Paymob order %(o)s.")
                        % {"m": rec.merchant_order_ref or "-", "o": rec.paymob_order_ref or "-"},
                    }
                )
                continue
            rec.write({"sale_order_id": order.id, "match_reason": reason})
            orders_to_refresh |= order
        for order in orders_to_refresh:
            self._reconcile_order_paymob_set(order)

    def _sync_adjustments(self, order):
        self.ensure_one()
        Adjustment = self.env["shopify.financial.adjustment"]
        already = core.paymob_discount_already_on_order(
            self._discount_invoice_total(order),
            self._merchant_collected(),
            self.paymob_discount_amount if self.paymob_discount_explicit else 0.0,
        )
        selected = core.select_adjustments(
            original=self.original_amount,
            collected=self._merchant_collected(),
            commission=self.commission_amount,
            fee_already_modeled=self._fee_already_modeled(order),
            paymob_discount=self.paymob_discount_amount if self.paymob_discount_explicit else None,
            discount_already_on_order=already,
        )
        date = fields.Date.to_date(self.transaction_date) if self.transaction_date else False
        for item in selected:
            if item["category"] == core.CAT_PAYMOB_DISCOUNT:
                key = core.make_idempotency_key("paymob", "campaign", self.paymob_transaction_ref)
                state = "draft" if item["direction"] == "clearing" else "review"
                label = _("Paymob campaign %s") % order.name
            else:
                key = core.make_idempotency_key("paymob", "commission", self.paymob_transaction_ref)
                state = "draft" if item["direction"] == "expense" else "skipped"
                label = _("Paymob total fees %s") % order.name
            Adjustment._upsert(
                {
                    "name": label,
                    "idempotency_key": key,
                    "category": item["category"],
                    "direction": item["direction"],
                    "state": state,
                    "company_id": self.company_id.id,
                    "currency_id": self.currency_id.id,
                    "sale_order_id": order.id,
                    "external_ref": self.paymob_transaction_ref,
                    "paymob_reconciliation_id": self.id,
                    "base_amount": item["base"],
                    "actual_amount": item["actual"],
                    "amount": item["amount"],
                    "source_date": date,
                    "message": _("Commission already recognized in a posted payout.")
                    if item["direction"] == "skip_already_modeled"
                    else False,
                }
            )
        self._supersede_customer_credit_campaign(order)
        config = self.env["shopify.finance.config"]._get_for_company(self.company_id)
        if config and config.auto_generate_adjustments:
            ingest_ctx = (
                {"izone_paymob_live_ingest": True}
                if self.env.context.get("izone_paymob_live_ingest")
                else {}
            )
            self.adjustment_ids.filtered(lambda a: a.state == "draft").with_context(
                **ingest_ctx
            ).action_generate_document()
        self._update_reconciled_status()

    def _sync_amounts_to_sale_order(self, order):
        """Publish Gross / Fee / Net totals onto the sale order for display."""
        self.ensure_one()
        if not order:
            return
        recons = self.search(
            [
                ("sale_order_id", "=", order.id),
                ("transaction_success", "=", True),
                ("transaction_pending", "=", False),
                ("transaction_type", "in", ("sale", False, "")),
                ("sync_status", "in", ("matched", "mismatch", "reconciled")),
            ]
        )
        gross = sum(recons.mapped("gross_amount"))
        fee = sum(recons.mapped("commission_amount"))
        net = sum(recons.mapped("net_settlement_amount"))
        order_amount = sum(recons.mapped("paymob_order_amount"))
        discount = sum(recons.mapped("paymob_discount_amount"))
        caf = sum(recons.mapped("paymob_caf_amount"))
        order.sudo().write(
            {
                "paymob_order_amount": core.round_money(order_amount),
                "paymob_discount_amount": core.round_money(discount),
                "paymob_caf_amount": core.round_money(caf),
                "paymob_gross_payment": core.round_money(gross),
                "paymob_fee_amount": core.round_money(fee),
                "paymob_net_settlement": core.round_money(net),
                # Shopify estimate fields stay with the Shopify fee service.
                # Paymob settlement must not overwrite them.
            }
        )

    def _supersede_customer_credit_campaign(self, order):
        """Retire an unposted customer-credit campaign row for this transaction.

        The replacement uses ``paymob:campaign:<id>`` and reduces Paymob
        clearing. A row that already generated a document is left untouched.
        """
        self.ensure_one()
        Adjustment = self.env["shopify.financial.adjustment"]
        legacy_key = core.make_idempotency_key("paymob", "discount", self.paymob_transaction_ref)
        legacy = Adjustment.sudo().search([("idempotency_key", "=", legacy_key)], limit=1)
        if not legacy or legacy.move_id or legacy.state == "superseded":
            return
        replacement_key = core.make_idempotency_key(
            "paymob", "campaign", self.paymob_transaction_ref
        )
        replacement = Adjustment.sudo().search(
            [("idempotency_key", "=", replacement_key)], limit=1
        )
        legacy.write(
            {
                "state": "superseded",
                "message": _(
                    "Superseded by adjustment %s on %s. The replacement campaign "
                    "corrects invoice receivables without a clearing deduction."
                )
                % (replacement.id if replacement else "-", order.name or "-"),
            }
        )

    def _update_reconciled_status(self):
        """Refresh status only, requiring an explained gap and posted documents.

        Never generate documents or change the approved order baseline.
        An unrelated completed adjustment cannot resolve a genuine discrepancy.
        """
        for rec in self:
            if rec.sync_status not in ("matched", "mismatch", "reconciled"):
                continue
            residual = rec._order_payment_residual()
            pending = rec.adjustment_ids.filtered(
                lambda a: a.state in ("draft", "pending_config", "error", "review")
                or (a.state == "done" and (not a.move_id or a.move_id.state != "posted"))
            )
            campaign_due = rec.paymob_discount_explicit and rec.paymob_discount_amount and not core.paymob_discount_already_on_order(
                rec.original_amount, rec.gross_amount - rec.paymob_caf_amount,
                rec.paymob_discount_amount,
            )
            missing_adjustments = campaign_due and not rec.adjustment_ids
            if not core.is_zero(residual) or missing_adjustments:
                status = "mismatch"
            elif pending:
                payment_gap = rec._order_payment_residual()
                status = "matched" if core.is_zero(payment_gap) else "mismatch"
            else:
                status = "reconciled"
            if rec.sync_status != status:
                rec.sync_status = status

    @api.model
    def refresh_reconciliation_statuses(self):
        """Status-only refresh independent of the mirror watermark."""
        records = self.sudo().search([
            ("sync_status", "in", ("matched", "mismatch", "reconciled")),
        ])
        records._update_reconciled_status()
        return len(records)

    # ------------------------------------------------------------------
    # Actions / jobs
    # ------------------------------------------------------------------
    def action_rematch(self):
        for rec in self.filtered(lambda r: r.sync_status != "reconciled"):
            rec._reconcile()
        return True

    @api.model
    def rematch_unmatched(self, limit=0, dry_run=False):
        """Re-run deterministic matching for historical unmatched rows (idempotent)."""
        domain = [("sync_status", "in", ("unmatched", "ambiguous", "pending"))]
        records = self.sudo().search(domain, order="id asc")
        if limit:
            records = records[: int(limit)]
        summary = {"selected": len(records), "matched": 0, "ambiguous": 0, "still_unmatched": 0, "dry_run": dry_run}
        for rec in records:
            before_so = rec.sale_order_id.id
            before_status = rec.sync_status
            if dry_run:
                order, reason = rec._match_sale_order()
                if order:
                    summary["matched"] += 1
                elif reason.startswith("ambiguous"):
                    summary["ambiguous"] += 1
                else:
                    summary["still_unmatched"] += 1
                continue
            rec._reconcile()
            if rec.sale_order_id and not before_so:
                summary["matched"] += 1
            elif rec.sync_status == "ambiguous" and before_status != "ambiguous":
                summary["ambiguous"] += 1
            elif not rec.sale_order_id:
                summary["still_unmatched"] += 1
        return summary

    def action_generate_adjustments(self):
        self.mapped("adjustment_ids").filtered(
            lambda a: a.state in ("draft", "pending_config", "error")
        ).action_generate_document()
        self._update_reconciled_status()
        return True

    @api.model
    def _mirror_available(self):
        return "paymob.sync.transaction" in self.env

    @api.model
    def _values_from_mirror(self, txn):
        """Map ``paymob.sync.transaction`` → ingest values.

        Mirror ``amount`` is Paymob Accept ``amount_cents`` (gross customer
        payment). ``fee_amount`` / ``net_amount`` come from the sync parser.
        Always pass all three so reconciliation never treats net as gross.
        """
        gross = core.round_money(txn.amount)
        fee = core.round_money(abs(core.to_float(txn.fee_amount)))
        net = txn.net_amount
        if net in (None, False):
            net = core.round_money(gross - fee)
        else:
            net = core.round_money(net)
        merchant = (txn.merchant_order_id or "").strip() or core.parse_paymob_merchant_order_id(
            txn.raw_json
        )
        return {
            "paymob_id": txn.paymob_id,
            "paymob_order_id": txn.paymob_order_id or False,
            "merchant_order_id": merchant or False,
            "gross_amount": gross,
            "amount": gross,
            "fee_amount": fee,
            "net_amount": net,
            "amount_is_net": False,
            "transaction_date": txn.transaction_date,
            "success": txn.success,
            "pending": txn.pending,
            "transaction_type": txn.transaction_type or "sale",
            "raw_json": txn.raw_json or "",
            "mirror_id": txn.id,
            "company_id": txn.company_id.id if txn.company_id else False,
            "currency_id": txn.currency_id.id if txn.currency_id else False,
        }

    @api.model
    def _minimum_paymob_id(self):
        """Positive Paymob transaction boundary, or None when unsafe.

        Missing, blank, non-numeric, zero, and negative values all fail closed.
        """
        raw = self.env["ir.config_parameter"].sudo().get_param(MIN_PAYMOB_ID_PARAM)
        if raw in (None, False):
            return None
        text = str(raw).strip()
        if not text or any(char not in "0123456789" for char in text):
            return None
        value = int(text)
        if value <= 0:
            return None
        return value

    @api.model
    def sync_from_paymob_mirror(self, limit=500, since=None):
        """Reconcile Paymob mirror rows changed since the last run (idempotent).

        Returns a summary dict. Safe to rerun: rows are keyed per Paymob
        transaction id.

        ``shopify.paymob_recon.min_paymob_id`` is required. Only mirror rows
        with ``paymob_id`` strictly greater than that value are eligible.
        An invalid boundary processes nothing and does not move the write-date
        cursor, so a later valid boundary can still see those rows.
        """
        summary = {
            "available": self._mirror_available(),
            "processed": 0,
            "errors": 0,
            "blocked": False,
            "eligible": 0,
            "reason": False,
        }
        if not summary["available"]:
            _logger.info("Paymob mirror model paymob.sync.transaction not installed; skipping.")
            return summary
        minimum = self._minimum_paymob_id()
        if not minimum:
            summary["blocked"] = True
            summary["reason"] = "missing_or_invalid_min_paymob_id"
            _logger.warning(
                "Paymob reconciliation blocked: %s is missing or invalid. "
                "Zero transactions processed. The mirror cursor was not advanced.",
                MIN_PAYMOB_ID_PARAM,
            )
            return summary
        ICP = self.env["ir.config_parameter"].sudo()
        since = since or ICP.get_param(LAST_SYNC_PARAM) or False
        Txn = self.env["paymob.sync.transaction"].sudo()
        domain = [("paymob_id", ">", minimum)]
        if since:
            domain.append(("write_date", ">=", since))
        txns = Txn.search(domain, order="write_date asc, id asc", limit=limit)
        summary["eligible"] = len(txns)
        last = since
        for txn in txns:
            try:
                with self.env.cr.savepoint():
                    self.ingest_transaction(self._values_from_mirror(txn), source="paymob_mirror")
                summary["processed"] += 1
            except Exception:
                summary["errors"] += 1
                _logger.exception("Paymob reconciliation failed for mirror row %s", txn.id)
            last = fields.Datetime.to_string(txn.write_date)
        if last and last != since:
            ICP.set_param(LAST_SYNC_PARAM, last)
        return summary

    @api.model
    def cron_sync_from_paymob_mirror(self):
        summary = self.sync_from_paymob_mirror()
        if not summary.get("blocked"):
            summary["status_checked"] = self.refresh_reconciliation_statuses()
        return summary
