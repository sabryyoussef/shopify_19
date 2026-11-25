# -*- coding: utf-8 -*-
"""Company-level settings for iZone finance reconciliation (opt-in).

Nothing in the iZone finance features creates accounting documents or changes
existing behaviour until a configuration record exists for the company and the
required accounts/journals are filled in.
"""
from odoo import api, fields, models

from ..services import izone_finance_core as core


class ShopifyFinanceConfig(models.Model):
    _name = "shopify.finance.config"
    _description = "iZone Finance Reconciliation Settings"
    _rec_name = "company_id"

    company_id = fields.Many2one(
        "res.company",
        required=True,
        default=lambda self: self.env.company,
        ondelete="cascade",
    )
    currency_id = fields.Many2one(related="company_id.currency_id")

    # Generic adjustment journal (miscellaneous entries)
    adjustment_journal_id = fields.Many2one(
        "account.journal",
        string="Adjustment Journal",
        domain="[('type', '=', 'general'), ('company_id', '=', company_id)]",
        help="Journal for Paymob commission / carrier shipping-difference entries.",
    )
    auto_post_adjustments = fields.Boolean(
        string="Auto-post Adjustments",
        default=False,
        help="If disabled (default) generated adjustment documents stay in draft for review.",
    )
    auto_generate_adjustments = fields.Boolean(
        string="Auto-generate Adjustment Documents",
        default=False,
        help="If enabled, reconciliation jobs also generate the (draft) accounting documents.",
    )

    # A — Paymob electronic payment discount (customer credit note)
    paymob_discount_account_id = fields.Many2one(
        "account.account",
        string="Paymob Discount Account",
        help="Account used on credit-note lines for Paymob electronic-payment discounts (category A).",
    )
    # B — Paymob commission
    paymob_commission_account_id = fields.Many2one(
        "account.account",
        string="Paymob Commission Expense Account",
    )
    paymob_sales_tax_id = fields.Many2one(
        "account.tax",
        string="Paymob Card Sale VAT",
        domain="[('type_tax_use', '=', 'sale'), ('company_id', '=', company_id)]",
        help="Sales tax used to split VAT-inclusive Paymob in-store card totals. "
        "The rate comes from this tax. It is not hard-coded.",
    )
    paymob_card_revenue_account_id = fields.Many2one(
        "account.account",
        string="Paymob In-Store Card Sales",
    )
    paymob_bank_journal_id = fields.Many2one(
        "account.journal",
        string="Paymob Bank Journal",
        domain="[('type', '=', 'bank'), ('company_id', '=', company_id)]",
    )
    paymob_bank_account_id = fields.Many2one(
        "account.account",
        string="Paymob Bank Account",
    )
    paymob_transfer_fee_account_id = fields.Many2one(
        "account.account",
        string="Paymob Transfer Fee",
    )
    paymob_subscription_account_id = fields.Many2one(
        "account.account",
        string="Paymob Subscription Fee",
    )
    paymob_refund_account_id = fields.Many2one(
        "account.account",
        string="Paymob Refund / Chargeback",
    )
    paymob_clearing_account_id = fields.Many2one(
        "account.account",
        string="Paymob Clearing / Receivable Account",
        help="Counterpart of the commission expense (Paymob wallet / clearing account).",
    )
    # C — carrier (Bosta) shipping difference
    shipping_expense_account_id = fields.Many2one(
        "account.account",
        string="Shipping Expense Account",
    )
    shipping_payable_account_id = fields.Many2one(
        "account.account",
        string="Carrier Payable / Clearing Account",
    )
    # D — Posta / Bosta actual shipping fee (WP1060)
    cod_collection_account_id = fields.Many2one(
        "account.account",
        string="COD Collection Account",
        help="Clearing account credited when deducting carrier fees from COD collections.",
    )
    shopify_prepaid_collection_account_id = fields.Many2one(
        "account.account",
        string="Shopify Prepaid Clearing Account",
        help="Account credited when deducting carrier fees from prepaid / online orders.",
    )
    auto_post_posta_shipping_fees = fields.Boolean(
        string="Auto-post Posta Shipping Fees",
        default=False,
        help="When disabled (default), Posta shipping fee entries stay in draft for review.",
    )
    # Undelivered orders
    undelivered_policy = fields.Selection(
        [
            (core.POLICY_FLAG_ONLY, "Flag for review only (no accounting document)"),
            (core.POLICY_DRAFT_CREDIT_NOTE, "Create DRAFT shipping credit note"),
        ],
        default=core.POLICY_FLAG_ONLY,
        required=True,
        help="Treatment of invoiced shipping when an order is cancelled / rejected / returned "
        "without delivery. Credit notes are never posted automatically.",
    )
    undelivered_auto_evaluate = fields.Boolean(
        string="Evaluate Undelivered Orders Automatically",
        default=False,
        help="Evaluate shipping treatment whenever the shipment / Posta status of an order changes.",
    )
    # Gift box
    gift_box_insufficient_policy = fields.Selection(
        [
            ("block", "Block delivery validation"),
            ("allow_negative", "Allow negative component stock"),
        ],
        default="block",
        required=True,
    )
    # Historical import
    historical_sales_journal_id = fields.Many2one(
        "account.journal",
        domain="[('type', '=', 'sale'), ('company_id', '=', company_id)]",
    )
    historical_sales_account_id = fields.Many2one("account.account")
    historical_default_customer_id = fields.Many2one("res.partner")
    historical_purchase_journal_id = fields.Many2one(
        "account.journal",
        domain="[('type', '=', 'purchase'), ('company_id', '=', company_id)]",
    )
    historical_default_vendor_id = fields.Many2one("res.partner")

    _company_uniq = models.Constraint(
        "unique(company_id)",
        "Only one iZone finance configuration per company is allowed.",
    )

    @api.model
    def _get_for_company(self, company=None):
        company = company or self.env.company
        return self.sudo().search([("company_id", "=", company.id)], limit=1)
