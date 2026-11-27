# -*- coding: utf-8 -*-
"""Paymob daily payout batches.

Bank cash is recorded once per Paymob payout, not once per Shopify order.
Pending and denied payouts are stored and are not treated as a bank deposit.
"""
import json
import logging
from datetime import datetime

import requests

from odoo import _, api, fields, models
from odoo.exceptions import UserError

from ..services.paymob_outbound_guard import assert_paymob_outbound_allowed
from ..services.paymob_payout_membership import (
    calculated_payout_net,
    classify_member,
    is_proven_in_store_card_sale,
    posting_block_reason,
)

_logger = logging.getLogger(__name__)

SUCCESS_STATUSES = {"successful", "success"}
DENIED_STATUSES = {"denied by bank", "denied", "rejected", "failed"}


def _money(value):
    if value in (None, "", False):
        return 0.0
    try:
        return round(float(value), 2)
    except (TypeError, ValueError):
        return 0.0


def _parse_dt(value):
    if not value:
        return False
    text = str(value).strip().replace("Z", "")
    if "+" in text[10:]:
        text = text.split("+", 1)[0]
    text = text.split(".")[0].replace("T", " ")
    try:
        return datetime.strptime(text, "%Y-%m-%d %H:%M:%S")
    except ValueError:
        return False


def _redact_bank(bank):
    if not isinstance(bank, dict):
        return {}
    return {
        "id": bank.get("id"),
        "merchant_id": bank.get("merchant_id"),
        "currency": bank.get("currency"),
        "status": bank.get("status"),
        "is_default": bank.get("is_default"),
        "bank_name": bank.get("bank_name"),
        "masked_account_number": bank.get("masked_account_number"),
        "saved_for_settlement": bank.get("saved_for_settlement"),
        "is_deleted": bank.get("is_deleted"),
    }


class ShopifyPaymobPayout(models.Model):
    _name = "shopify.paymob.payout"
    _description = "Paymob Daily Payout"
    _order = "cutoff_at desc, paymob_transfer_id desc"

    paymob_transfer_id = fields.Integer(required=True, index=True)
    cutoff_at = fields.Datetime(string="Cutoff", index=True)
    paymob_created_at = fields.Datetime(string="Paymob Created At")
    status = fields.Char(index=True)
    bank_account_paymob_id = fields.Integer(string="Paymob Bank Account ID")
    bank_name = fields.Char()
    masked_account = fields.Char(string="Masked Account")
    amount_gross = fields.Monetary(currency_field="currency_id", string="Settlement Base")
    amount_fees = fields.Monetary(currency_field="currency_id", string="Transaction Fees")
    amount_refund = fields.Monetary(currency_field="currency_id", string="Refunds")
    amount_chargeback = fields.Monetary(currency_field="currency_id", string="Chargebacks")
    transfer_fee = fields.Monetary(currency_field="currency_id", string="Transfer Fee")
    amount_subscription = fields.Monetary(currency_field="currency_id", string="Subscription")
    amount_vat = fields.Monetary(currency_field="currency_id", string="VAT Reported Separately")
    amount_deposit = fields.Monetary(
        currency_field="currency_id",
        help="Paymob amount_deposit_pound. It is stored for audit and is not part of amount_net.",
    )
    amount_balance_transfer = fields.Monetary(currency_field="currency_id")
    amount_delivery_fee = fields.Monetary(currency_field="currency_id")
    amount_net = fields.Monetary(currency_field="currency_id", string="Net Payout")
    calculated_net = fields.Monetary(
        currency_field="currency_id",
        compute="_compute_calculated_net",
        store=True,
    )
    unexplained_difference = fields.Monetary(
        currency_field="currency_id",
        compute="_compute_calculated_net",
        store=True,
        help="Paymob net minus the sum of the named components. Not forced to zero.",
    )
    transaction_count = fields.Integer()
    raw_redacted = fields.Text(string="Redacted Payload")
    synced_at = fields.Datetime()
    company_id = fields.Many2one(
        "res.company", required=True, default=lambda self: self.env.company, index=True
    )
    currency_id = fields.Many2one(
        "res.currency", default=lambda self: self.env.company.currency_id
    )
    line_ids = fields.One2many("shopify.paymob.payout.line", "payout_id", string="Transactions")
    account_move_id = fields.Many2one("account.move", string="Settlement Move", copy=False, readonly=True)
    needs_review = fields.Boolean(copy=False)
    review_reason = fields.Char()

    _paymob_transfer_uniq = models.Constraint(
        "unique(paymob_transfer_id)",
        "Paymob payout id must be unique.",
    )

    @api.depends(
        "amount_gross",
        "amount_fees",
        "amount_refund",
        "amount_chargeback",
        "transfer_fee",
        "amount_subscription",
        "amount_vat",
        "amount_deposit",
        "amount_balance_transfer",
        "amount_delivery_fee",
        "amount_net",
    )
    def _compute_calculated_net(self):
        for rec in self:
            expected = calculated_payout_net({
                "gross": rec.amount_gross,
                "fees": rec.amount_fees,
                "refunds": rec.amount_refund,
                "chargebacks": rec.amount_chargeback,
                "transfer_fee": rec.transfer_fee,
                "subscription": rec.amount_subscription,
                "delivery_fee": rec.amount_delivery_fee,
                "vat": rec.amount_vat,
                "deposit": rec.amount_deposit,
                "balance_transfer": rec.amount_balance_transfer,
            })
            rec.calculated_net = expected
            rec.unexplained_difference = round(_money(rec.amount_net) - expected, 2)

    def _finance(self):
        config = self.env["shopify.finance.config"]._get_for_company()
        if not config:
            raise UserError(_("Paymob finance configuration is missing. Nothing was posted."))
        return config

    def _require_posting_setup(self, requirements):
        missing = [label for label, value in requirements if not value]
        if missing:
            raise UserError(
                _("Paymob posting is not configured (%s). Nothing was posted.")
                % ", ".join(missing)
            )

    @api.model
    def ensure_batch_accounts(self):
        """Do not create chart accounts. Posting uses the finance configuration."""
        raise UserError(_("Paymob batch accounts must be configured before posting. None were created."))

    @api.model
    def sync_transfers_from_paymob(self, api_key=None):
        """Read-only fetch of GET /api/acceptance/transfer. Does not post.

        ``api_key`` may be passed in memory. It is not stored on the payout record.
        """
        # Training fail-closed: no Paymob HTTP unless production-enabled DB.
        assert_paymob_outbound_allowed(self.env, operation="payout_transfer_sync")
        if not api_key:
            if "paymob.sync.account" not in self.env:
                raise UserError(_("Paymob mirror account is not installed."))
            mirror = self.env["paymob.sync.account"].sudo().search([], limit=1)
            if mirror.use_mock_api:
                raise UserError(_("Mock Paymob data is not a payout source."))
            api_key = (mirror.paymob_api_key or "").strip()
        api_key = (api_key or "").strip()
        if not api_key:
            raise UserError(_("A live Paymob API key is required."))
        auth = requests.post(
            "https://accept.paymob.com/api/auth/tokens",
            json={"api_key": api_key},
            timeout=40,
        )
        if auth.status_code >= 400:
            raise UserError(_("Paymob authentication failed (%s).") % auth.status_code)
        token = (auth.json() or {}).get("token")
        if not token:
            raise UserError(_("Paymob authentication did not return a token."))

        rows = []
        page = 1
        total = None
        while page <= 80:
            response = requests.get(
                "https://accept.paymob.com/api/acceptance/transfer",
                params={"page": page, "token": token},
                timeout=40,
            )
            if response.status_code >= 400:
                raise UserError(_("Paymob transfer list failed on page %s (%s).") % (page, response.status_code))
            payload = response.json() or {}
            batch = payload.get("results") or []
            if total is None:
                total = payload.get("count") or 0
            if not batch:
                break
            rows.extend(batch)
            if total and len(rows) >= total:
                break
            page += 1

        created = updated = 0
        memberships = 0
        now = fields.Datetime.now()
        for row in rows:
            transfer_id = row.get("id")
            if not transfer_id:
                continue
            rec, was_created, line_count = self._upsert_transfer_row(row, now)
            memberships += line_count
            if was_created:
                created += 1
            else:
                updated += 1
        _logger.info(
            "Paymob payout sync stored %s records (%s new, %s updated).",
            len(rows), created, updated,
        )
        return {
            "fetched": len(rows),
            "created": created,
            "updated": updated,
            "memberships": memberships,
        }

    def _upsert_transfer_row(self, row, synced_at):
        bank = _redact_bank(row.get("bank_account"))
        trx_ids = list(dict.fromkeys(
            int(x) for x in (row.get("trx_ids") or []) if isinstance(x, int) or str(x).isdigit()
        ))
        vals = {
            "cutoff_at": _parse_dt(row.get("to_datetime")),
            "paymob_created_at": _parse_dt(row.get("created_at")),
            "status": row.get("status") or "",
            "bank_account_paymob_id": bank.get("id") or 0,
            "bank_name": bank.get("bank_name") or "",
            "masked_account": bank.get("masked_account_number") or "",
            "amount_gross": _money(row.get("amount_gross_pound")),
            "amount_fees": _money(row.get("amount_fees_pound")),
            "amount_refund": _money(row.get("amount_refund_pound")),
            "amount_chargeback": _money(row.get("amount_chargeback_pound")),
            "transfer_fee": _money(row.get("transfer_fee_pound")),
            "amount_subscription": _money(row.get("amount_subscription_pound")),
            "amount_vat": _money(row.get("amount_vat_pound")),
            "amount_deposit": _money(row.get("amount_deposit_pound")),
            "amount_balance_transfer": _money(row.get("amount_balance_transfer_pound")),
            "amount_delivery_fee": _money(row.get("amount_delivery_fee_pound")),
            "amount_net": _money(row.get("amount_net_pound")),
            "transaction_count": len(trx_ids),
            "raw_redacted": json.dumps(
                {
                    "id": row.get("id"),
                    "status": row.get("status"),
                    "to_datetime": row.get("to_datetime"),
                    "created_at": row.get("created_at"),
                    "from_datetime": row.get("from_datetime"),
                    "is_instant_settlement": row.get("is_instant_settlement"),
                    "bank_account": bank,
                    "trx_ids": trx_ids,
                    "integration_count": len(row.get("integration_ids") or []),
                    "amounts": {
                        "gross": row.get("amount_gross_pound"),
                        "fees": row.get("amount_fees_pound"),
                        "refunds": row.get("amount_refund_pound"),
                        "chargeback": row.get("amount_chargeback_pound"),
                        "transfer_fee": row.get("transfer_fee_pound"),
                        "subscription": row.get("amount_subscription_pound"),
                        "vat": row.get("amount_vat_pound"),
                        "deposit": row.get("amount_deposit_pound"),
                        "balance_transfer": row.get("amount_balance_transfer_pound"),
                        "delivery_fee": row.get("amount_delivery_fee_pound"),
                        "net": row.get("amount_net_pound"),
                    },
                },
                default=str,
            ),
            "synced_at": synced_at,
        }
        rec = self.search([("paymob_transfer_id", "=", int(row["id"]))], limit=1)
        was_created = not rec
        if was_created:
            vals["paymob_transfer_id"] = int(row["id"])
            rec = self.create(vals)
        else:
            if rec.account_move_id:
                old_ids = set(rec.line_ids.mapped("paymob_transaction_id"))
                amount_changed = any(
                    abs(_money(getattr(rec, key)) - _money(vals[key])) > 0.001
                    for key in (
                        "amount_gross", "amount_fees", "amount_refund", "amount_chargeback",
                        "transfer_fee", "amount_subscription", "amount_net",
                    )
                )
                if old_ids != set(trx_ids) or amount_changed or (rec.status or "") != vals["status"]:
                    rec.write({
                        "needs_review": True,
                        "review_reason": "Paymob payout changed after the settlement move was created",
                        "status": vals["status"],
                        "synced_at": synced_at,
                    })
                    return rec, False, len(rec.line_ids)
            rec.write(vals)
        if not rec.account_move_id:
            current_ids = set(rec.line_ids.mapped("paymob_transaction_id"))
            if current_ids != set(trx_ids):
                rec._replace_membership(trx_ids)
        rec._link_known_orders()
        return rec, was_created, len(rec.line_ids)

    def _replace_membership(self, trx_ids):
        self.ensure_one()
        self.line_ids.unlink()
        Line = self.env["shopify.paymob.payout.line"]
        for trx_id in trx_ids:
            Line.create({
                "payout_id": self.id,
                "paymob_transaction_id": trx_id,
            })

    def _link_known_orders(self):
        """Link a payout transaction only through an exact stored identifier."""
        Recon = self.env["shopify.paymob.reconciliation"]
        Payment = self.env["shopify.external.payment"]
        try:
            Mirror = self.env["paymob.sync.transaction"].sudo()
        except KeyError:
            Mirror = None
        for line in self.line_ids:
            if line.sale_order_id:
                continue
            recon = Recon.search(
                [("paymob_transaction_ref", "=", str(line.paymob_transaction_id))],
                limit=1,
            )
            if recon and recon.sale_order_id:
                line.sale_order_id = recon.sale_order_id.id
                continue
            if Mirror is None:
                continue
            mirror = Mirror.search([("paymob_id", "=", line.paymob_transaction_id)], limit=1)
            ref = (mirror.merchant_order_id or "").strip() if mirror else ""
            if not ref:
                continue
            payments = Payment.search([
                ("external_payment_id", "=", ref),
                ("kind", "=", "sale"),
                ("status", "=", "success"),
            ])
            orders = payments.sale_order_id.filtered(lambda order: order.state != "cancel")
            if len(set(orders.ids)) == 1:
                line.sale_order_id = orders.ids[0]
        self._store_in_store_card_classification()

    def _store_in_store_card_classification(self):
        """Store an in-store card sale when the Paymob payload proves one.

        MPOS / in_store is gateway metadata. This does not create an Odoo POS
        order, a Shopify link, or a non-order adjustment.
        """
        for line in self.line_ids:
            proven = is_proven_in_store_card_sale(line._paymob_payload())
            if proven and line.accounting_classification != "in_store_card_sale":
                line.accounting_classification = "in_store_card_sale"
            elif not proven and line.accounting_classification == "in_store_card_sale":
                line.accounting_classification = False

    def _recognized_card_sale_fee_total(self):
        """Fees already credited to clearing by a posted card-sale move."""
        self.ensure_one()
        total = 0.0
        Move = self.env["account.move"]
        for line in self.line_ids:
            if line.accounting_classification != "in_store_card_sale":
                continue
            move = line._active_card_sale_move()
            if move:
                total += _money(line.fee_amount)
        return round(total, 2)

    def _recognized_order_fee_total(self):
        self.ensure_one()
        total = 0.0
        Adjustment = self.env["shopify.financial.adjustment"]
        for line in self.line_ids:
            if line._membership_classification() != "matched_sale":
                continue
            adjustments = Adjustment.search([
                ("company_id", "=", self.env.company.id),
                ("external_ref", "=", str(line.paymob_transaction_id)),
                ("category", "=", "paymob_commission"),
                ("move_id.state", "in", ["draft", "posted"]),
            ])
            if any(a.move_id.state == "draft" for a in adjustments):
                raise UserError(_("Review/post the existing draft commission before settling this payout."))
            if len(adjustments) > 1:
                raise UserError(_("Duplicate commission documents require review before settlement."))
            if adjustments:
                config = self._finance()
                move = adjustments.move_id
                debit = sum(move.line_ids.filtered(
                    lambda l: l.account_id == config.paymob_commission_account_id
                ).mapped("balance"))
                clearing = -sum(move.line_ids.filtered(
                    lambda l: l.account_id == config.paymob_clearing_account_id
                ).mapped("balance"))
                if abs(debit - line.fee_amount) > 0.01 or abs(clearing - debit) > 0.01:
                    raise UserError(_("Posted commission does not match payout membership fee/accounts."))
                total += debit
        return round(total, 2)

    def _configured_sales_vat_tax(self):
        """The sales tax selected for Paymob card sales, or the only output VAT tax.

        The rate is whatever that tax record stores. It is not hard-coded.
        """
        config = self.env["shopify.finance.config"]._get_for_company()
        if config and config.paymob_sales_tax_id:
            return config.paymob_sales_tax_id
        candidates = self.env["account.tax"].search([
            ("type_tax_use", "=", "sale"),
            ("active", "=", True),
            ("amount_type", "=", "percent"),
            ("amount", ">", 0),
        ])
        usable = candidates.filtered(
            lambda tax: tax.invoice_repartition_line_ids.filtered(
                lambda line: line.repartition_type == "tax" and line.account_id
            )
        )
        if len(usable) != 1:
            names = ", ".join(usable.mapped("name")) or "none"
            raise UserError(
                _("Training must have one sales VAT tax with an output account. Found: %s.")
                % names
            )
        return usable

    def _inclusive_sale_split(self, gross):
        """Split a VAT-inclusive gross amount with Odoo's tax engine.

        The company price setting is tax excluded. These Paymob amounts are the
        customer total, so the engine is called in total_included mode.
        """
        tax = self._configured_sales_vat_tax()
        rounding = self.env.company.currency_id.rounding or 0.01
        details = tax._get_tax_details(
            gross,
            1.0,
            precision_rounding=rounding,
            special_mode="total_included",
        )
        data = details["taxes_data"]
        row = data[0] if isinstance(data, list) else list(data.values())[0]
        net = _money(details["total_excluded"])
        vat = _money(row["tax_amount"])
        if abs(_money(net + vat) - _money(gross)) > 0.001:
            raise UserError(
                _("The configured sales tax did not split %s into net revenue plus VAT.")
                % gross
            )
        repartition = tax.invoice_repartition_line_ids.filtered(
            lambda line: line.repartition_type == "tax" and line.account_id
        )[:1]
        return tax, repartition, net, vat

    @api.model
    def action_post_batch_settlement(self, uat_opening=False):
        """Post one settlement move for a Successful payout. Never posts Pending or Denied."""
        posted = self.env["shopify.paymob.payout"]
        for rec in self:
            # Serialize replay and the adjustment/payout posting paths.
            self.env.cr.execute("SELECT id FROM shopify_paymob_payout WHERE id=%s FOR UPDATE", [rec.id])
            rec.invalidate_recordset(["account_move_id"])
            for txn_id in sorted(rec.line_ids.mapped("paymob_transaction_id")):
                self.env.cr.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", [
                    "izone-paymob:%s:%s" % (self.env.company.id, txn_id)
                ])
            duplicates = self.env["shopify.paymob.payout.line"].search([
                ("paymob_transaction_id", "in", rec.line_ids.mapped("paymob_transaction_id")),
                ("payout_id", "!=", rec.id),
                ("payout_id.account_move_id.state", "=", "posted"),
            ])
            if duplicates:
                raise UserError(_("A transaction has already been settled in another payout."))
            status = (rec.status or "").strip().lower()
            if rec.account_move_id:
                if rec.account_move_id.state != "posted":
                    raise UserError(_("Existing payout document requires review."))
                posted |= rec
                continue
            block = posting_block_reason(
                [line._member_payload() for line in rec.line_ids],
                rec.transaction_count,
            )
            if block:
                raise UserError(
                    _("Payout %s is not accounting-ready. %s. No settlement was posted.")
                    % (rec.paymob_transfer_id, block)
                )
            if status in DENIED_STATUSES or "denied" in status:
                raise UserError(_("Payout %s was denied by the bank and is not a deposit.") % rec.paymob_transfer_id)
            if status not in SUCCESS_STATUSES:
                raise UserError(
                    _("Payout %s status %s is not Successful. No bank settlement was posted.")
                    % (rec.paymob_transfer_id, rec.status)
                )
            if abs(_money(rec.unexplained_difference)) > 0.02:
                raise UserError(
                    _("Payout %s has an unexplained difference of %s. It was not forced to zero.")
                    % (rec.paymob_transfer_id, rec.unexplained_difference)
                )
            move = rec._create_settlement_move()
            rec.account_move_id = move.id
            if uat_opening:
                raise UserError(_("Opening entries are not part of payout posting."))
            posted |= rec
        return posted

    def _create_settlement_move(self):
        self.ensure_one()
        config = self._finance()
        if any(abs(v) > 0.005 for v in (self.amount_vat, self.amount_delivery_fee, self.amount_balance_transfer)):
            raise UserError(_("Separate VAT/delivery/balance-transfer components require review before posting."))
        self._require_posting_setup([
            ("bank journal", config.paymob_bank_journal_id),
            ("bank account", config.paymob_bank_account_id),
            ("clearing account", config.paymob_clearing_account_id),
            ("commission account", config.paymob_commission_account_id),
            ("transfer fee account", config.paymob_transfer_fee_account_id),
            ("subscription account", config.paymob_subscription_account_id),
            ("refund account", config.paymob_refund_account_id),
        ])
        journal = config.paymob_bank_journal_id
        clearing = config.paymob_clearing_account_id
        bank = config.paymob_bank_account_id
        if bank == clearing or journal.default_account_id != bank or journal.company_id != self.env.company:
            raise UserError(_("Settlement journal must use the configured receiving bank account, separate from clearing."))
        commission = config.paymob_commission_account_id
        transfer_fee_account = config.paymob_transfer_fee_account_id
        subscription_account = config.paymob_subscription_account_id
        refund_account = config.paymob_refund_account_id
        label = "Paymob payout %s settlement" % self.paymob_transfer_id
        lines = []

        def add(account, debit, credit, name):
            if abs(debit) < 0.005 and abs(credit) < 0.005:
                return
            lines.append((0, 0, {
                "account_id": account.id,
                "name": name,
                "debit": round(debit, 2),
                "credit": round(credit, 2),
            }))

        recognized_pos_fees = self._recognized_card_sale_fee_total() + self._recognized_order_fee_total()
        fee_to_book = round(_money(self.amount_fees) - recognized_pos_fees, 2)
        if fee_to_book < -0.001:
            raise UserError(
                _("Payout %s card-sale fees already recognized exceed the payout fee total.")
                % self.paymob_transfer_id
            )
        add(bank, self.amount_net, 0.0, label)
        add(commission, fee_to_book, 0.0, "Paymob payout %s transaction fees" % self.paymob_transfer_id)
        add(refund_account, self.amount_refund, 0.0, "Paymob payout %s refunds netted by Paymob" % self.paymob_transfer_id)
        add(refund_account, self.amount_chargeback, 0.0, "Paymob payout %s chargebacks" % self.paymob_transfer_id)
        add(transfer_fee_account, self.transfer_fee, 0.0, "Paymob payout %s transfer fee" % self.paymob_transfer_id)
        add(subscription_account, self.amount_subscription, 0.0, "Paymob payout %s subscription" % self.paymob_transfer_id)
        credit_clearing = round(
            _money(self.amount_net)
            + fee_to_book
            + _money(self.amount_refund)
            + _money(self.amount_chargeback)
            + _money(self.transfer_fee)
            + _money(self.amount_subscription),
            2,
        )
        add(clearing, 0.0, credit_clearing, label)
        move = self.env["account.move"].create({
            "journal_id": journal.id,
            "ref": "PAYOUT-%s" % self.paymob_transfer_id,
            "move_type": "entry",
            "line_ids": lines,
        })
        move.action_post()
        return move

    def _create_uat_opening_and_reconcile(self):
        raise UserError(_("Opening entries are not part of payout posting."))


class ShopifyPaymobPayoutLine(models.Model):
    _name = "shopify.paymob.payout.line"
    _description = "Paymob Payout Transaction"
    _order = "paymob_transaction_id"

    payout_id = fields.Many2one("shopify.paymob.payout", required=True, ondelete="cascade", index=True)
    paymob_transaction_id = fields.Integer(required=True, index=True)
    sale_order_id = fields.Many2one("sale.order", index=True)
    shopify_order_id = fields.Char(related="sale_order_id.shopify_order_id", store=True)
    shopify_order_name = fields.Char(related="sale_order_id.name", store=True)
    settlement_base = fields.Monetary(currency_field="currency_id")
    discount_amount = fields.Monetary(currency_field="currency_id")
    fee_amount = fields.Monetary(currency_field="currency_id")
    is_refund = fields.Boolean()
    is_chargeback = fields.Boolean()
    resolution = fields.Selection(
        [
            ("excluded", "Intentionally excluded"),
            ("non_order_adjustment", "Non-order adjustment"),
        ],
        string="Membership Resolution",
    )
    resolution_reason = fields.Char(
        help="Required when a member is excluded or is a non-order adjustment.",
    )
    accounting_classification = fields.Selection(
        [("in_store_card_sale", "Paymob in-store card sale")],
        string="Accounting Classification",
        copy=False,
    )
    membership_class = fields.Char(compute="_compute_membership_class")
    currency_id = fields.Many2one(related="payout_id.currency_id")

    _payout_txn_uniq = models.Constraint(
        "unique(payout_id, paymob_transaction_id)",
        "A Paymob transaction can belong to a payout only once.",
    )

    def _compute_membership_class(self):
        for line in self:
            line.membership_class = line._membership_classification()

    def _paymob_payload(self):
        self.ensure_one()
        try:
            mirror = self.env["paymob.sync.transaction"].sudo()
        except KeyError:
            return {}
        row = mirror.search([("paymob_id", "=", self.paymob_transaction_id)], limit=1)
        if not row or not row.raw_json:
            return {}
        try:
            raw = json.loads(row.raw_json)
        except (TypeError, ValueError):
            return {}
        return raw if isinstance(raw, dict) else {}

    def _card_sale_recognition_ref(self):
        self.ensure_one()
        return "INSTORE-CARD-%s" % self.paymob_transaction_id

    def _active_card_sale_move(self):
        """Posted recognition that has not been reversed."""
        self.ensure_one()
        refs = [
            self._card_sale_recognition_ref(),
            "UAT-INSTORE-CARD-%s" % self.paymob_transaction_id,
        ]
        moves = self.env["account.move"].search([
            ("ref", "in", refs),
            ("state", "=", "posted"),
        ])
        active = moves.filtered(
            lambda move: not self.env["account.move"].search_count([("reversed_entry_id", "=", move.id)])
        )
        return active[:1]

    def _member_payload(self):
        """Values used to classify this member. Does not write the line."""
        self.ensure_one()
        raw = self._paymob_payload()
        is_refund = bool(self.is_refund) or bool(raw.get("is_refund"))
        is_chargeback = bool(self.is_chargeback) or bool(raw.get("is_chargeback"))
        return {
            "paymob_transaction_id": self.paymob_transaction_id,
            "sale_order_id": self.sale_order_id.id,
            "is_refund": is_refund,
            "is_chargeback": is_chargeback,
            "resolution": self.resolution or "",
            "resolution_reason": self.resolution_reason or "",
            "in_store_card_sale": is_proven_in_store_card_sale(raw),
            "settlement_base": self.settlement_base,
            "fee_amount": self.fee_amount,
            "discount_amount": self.discount_amount,
        }

    def action_recognize_in_store_card_sale(self):
        """Recognize a VAT-inclusive Paymob card sale. Not an Odoo POS order.

        Dr clearing for the gross amount. Cr net revenue and output VAT from the
        configured sales tax. The fee credits clearing separately. No customer
        invoice and no receivable. A second call returns the same move.
        """
        self.ensure_one()
        payout = self.payout_id
        raw = self._paymob_payload()
        if not is_proven_in_store_card_sale(raw):
            raise UserError(
                _("Paymob transaction %s is not a proven in-store card sale. No revenue was created.")
                % self.paymob_transaction_id
            )
        if self.resolution == "non_order_adjustment":
            raise UserError(
                _("Paymob transaction %s is a sale and cannot be posted as a non-order adjustment.")
                % self.paymob_transaction_id
            )
        Move = self.env["account.move"]
        existing = self._active_card_sale_move()
        if existing:
            return existing
        if self.accounting_classification != "in_store_card_sale":
            self.accounting_classification = "in_store_card_sale"
        config = payout._finance()
        payout._require_posting_setup([
            ("card sale revenue account", config.paymob_card_revenue_account_id),
            ("clearing account", config.paymob_clearing_account_id),
            ("commission account", config.paymob_commission_account_id),
            ("adjustment journal", config.adjustment_journal_id),
            ("sales VAT", config.paymob_sales_tax_id),
        ])
        revenue = config.paymob_card_revenue_account_id
        clearing = config.paymob_clearing_account_id
        commission = config.paymob_commission_account_id
        journal = config.adjustment_journal_id
        base = _money(self.settlement_base)
        fee = _money(self.fee_amount)
        if base <= 0:
            raise UserError(
                _("Paymob transaction %s has no settlement base. No revenue was created.")
                % self.paymob_transaction_id
            )
        tax, repartition, net, vat = payout._inclusive_sale_split(base)
        label = (
            "Paymob in-store card sale %s terminal %s — VAT-inclusive, not an Odoo POS order"
            % (self.paymob_transaction_id, raw.get("terminal_id") or "")
        )
        lines = [
            (0, 0, {"account_id": clearing.id, "name": label, "debit": base, "credit": 0.0}),
            (0, 0, {
                "account_id": revenue.id,
                "name": label,
                "debit": 0.0,
                "credit": net,
                "tax_ids": [(6, 0, tax.ids)],
            }),
            (0, 0, {
                "account_id": repartition.account_id.id,
                "name": "Output VAT %s on Paymob card sale %s" % (tax.name, self.paymob_transaction_id),
                "debit": 0.0,
                "credit": vat,
                "tax_line_id": tax.id,
                "tax_base_amount": net,
                "tax_repartition_line_id": repartition.id,
            }),
        ]
        if fee > 0:
            fee_label = "Paymob card-sale fee %s" % self.paymob_transaction_id
            lines.append((0, 0, {
                "account_id": commission.id, "name": fee_label, "debit": fee, "credit": 0.0,
            }))
            lines.append((0, 0, {
                "account_id": clearing.id, "name": fee_label, "debit": 0.0, "credit": fee,
            }))
        move = Move.create({
            "journal_id": journal.id,
            "ref": self._card_sale_recognition_ref(),
            "move_type": "entry",
            "line_ids": lines,
        })
        move.action_post()
        clearing_lines = move.line_ids.filtered(lambda line: line.account_id == clearing)
        if len(clearing_lines) == 2:
            clearing_lines.reconcile()
        return move

    def _membership_classification(self):
        self.ensure_one()
        return classify_member(self._member_payload())
