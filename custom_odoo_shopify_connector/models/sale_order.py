from odoo import api, fields, models, _
from odoo.exceptions import UserError


class SaleOrder(models.Model):
    _inherit = "sale.order"

    def action_confirm(self):
        """FIX-002: keep the original Shopify order date on confirmation.

        sale.order._prepare_confirmation_values() resets date_order to now;
        for Shopify orders date_order is Shopify ``created_at`` and must be
        preserved (operational dates of pickings/invoices are unaffected).
        """
        keep = {o.id: o.date_order for o in self if o.shopify_order_id and o.date_order}
        res = super().action_confirm()
        for order in self:
            original = keep.get(order.id)
            if original and order.date_order != original:
                order.date_order = original
        return res

    shopify_order_id = fields.Char(
        string="Shopify Order ID",
        index=True,
        copy=False,
        help="ID of the corresponding order in Shopify used for idempotent imports.",
    )
    shopify_instance_id = fields.Many2one(
        "shopify.store",
        string="Shopify Store",
        index=True,
        help="Shopify store this order was imported from.",
    )
    shopify_fulfillment_status = fields.Char(
        string="Shopify Fulfillment Status",
        index=True,
        help="Raw fulfillment status from Shopify (e.g. fulfilled, partial, unfulfilled).",
    )
    shopify_updated_at = fields.Char(
        string="Shopify Updated At",
        index=True,
        copy=False,
        help="Raw Shopify order updated_at timestamp of the last synced state. Used by "
        "polling reconciliation (P3) to detect changed orders without re-running CREATE.",
    )
    shopify_fulfillment_ids = fields.Char(
        string="Shopify Fulfillment IDs",
        copy=False,
        index=True,
        help="Comma-separated Shopify fulfillment ids already applied (idempotency).",
    )
    shopify_fulfilled = fields.Boolean(
        string="Shopify Fulfilled",
        compute="_compute_shopify_fulfilled",
        store=True,
        index=True,
        help="True when this order's fulfillment/tracking has been successfully pushed to Shopify.",
    )
    shopify_fulfillment_mapping_failed = fields.Boolean(
        string="Fulfillment Mapping Failed",
        default=False,
        index=True,
        copy=False,
        help="A Shopify fulfillment line could not be safely mapped to an Odoo "
        "stock move. Flagged for manual review; no stock was delivered.",
    )
    shopify_fulfillment_reversal_flagged = fields.Boolean(
        string="Fulfillment Reversal Flagged",
        default=False,
        index=True,
        copy=False,
        help="A Shopify fulfillment was cancelled/reversed after the Odoo picking "
        "was already done. Flagged for controlled return/reversal; the completed "
        "picking is never auto-reverted.",
    )
    shopify_fulfillment_note = fields.Char(
        string="Fulfillment Review Note",
        copy=False,
        help="Human-readable note explaining a flagged fulfillment mapping/reversal case.",
    )
    # Carrier shipment tracking from Shopify Fulfillment.shipment_status
    # (distinct from shopify_fulfillment_status = fulfilled/partial/unfulfilled).
    shopify_shipment_status = fields.Selection(
        selection=[
            ("confirmed", "Confirmed"),
            ("ready", "Ready"),
            ("in_transit", "In Transit"),
            ("out_for_delivery", "Out for Delivery"),
            ("attempted_delivery", "Attempted Delivery"),
            ("delivered", "Delivered"),
            ("failed_delivery", "Failed Delivery"),
        ],
        string="Shopify Shipment Status",
        index=True,
        copy=False,
        help="Normalized Shopify fulfillment shipment_status (carrier tracking). "
        "Not the same as fulfillment_status (fulfilled/partial/unfulfilled) "
        "and not inferred from Odoo warehouse delivery.",
    )
    shopify_shipment_status_raw = fields.Char(
        string="Shopify Shipment Status (Raw)",
        copy=False,
        index=True,
        help="Raw Shopify fulfillment.shipment_status value for debugging.",
    )
    shopify_shipment_tracking_number = fields.Char(
        string="Shopify Shipment Tracking",
        copy=False,
        index=True,
        help="Tracking number from the Shopify fulfillment carrying shipment_status.",
    )
    # Posta COD collection (source of truth for cash collection — not Shopify delivered)
    posta_shipment_status = fields.Char(
        string="Posta Shipment Status",
        copy=False,
        index=True,
        help="Latest shipment/delivery status reported by Posta.",
    )
    posta_cod_collection_status = fields.Selection(
        selection=[
            ("pending", "Pending"),
            ("collected", "Collected"),
            ("not_collected", "Not Collected"),
            ("failed", "Failed"),
            ("returned", "Returned"),
            ("exception", "Exception"),
            ("amount_mismatch", "Amount Mismatch — Review"),
        ],
        string="COD Collection Status",
        default="pending",
        index=True,
        copy=False,
        help="Posta COD cash collection status. Payment is registered only when Collected.",
    )
    posta_is_cod_order = fields.Boolean(
        string="Is COD Order",
        compute="_compute_posta_is_cod_order",
        help="Display-only: Shopify payment gateway is Cash on Delivery. Not stored; "
        "drives visibility of the COD collection status (WP4 UAT).",
    )
    posta_collected_amount = fields.Monetary(
        string="Posta Collected Amount",
        currency_field="currency_id",
        copy=False,
    )
    posta_collection_date = fields.Datetime(
        string="Posta Collection Date",
        copy=False,
    )
    posta_tracking_ref = fields.Char(
        string="Posta Reference / Tracking",
        copy=False,
        index=True,
    )
    posta_last_event_key = fields.Char(
        string="Posta Last Event Key",
        copy=False,
        index=True,
        help="Idempotency key of the last processed Posta COD event.",
    )
    invoice_payment_state_display = fields.Char(
        string="Invoice Payment Status",
        compute="_compute_invoice_payment_state_display",
        help="Payment state of the latest posted customer invoice (for list columns).",
    )

    @api.depends("shopify_fulfillment_status")
    def _compute_shopify_fulfilled(self):
        for order in self:
            order.shopify_fulfilled = order.shopify_fulfillment_status == "fulfilled"

    @api.depends("invoice_ids", "invoice_ids.state", "invoice_ids.payment_state", "invoice_ids.move_type")
    def _compute_invoice_payment_state_display(self):
        for order in self:
            invs = order.invoice_ids.filtered(
                lambda m: m.state == "posted" and m.move_type == "out_invoice"
            )
            if not invs:
                order.invoice_payment_state_display = False
            else:
                order.invoice_payment_state_display = invs.sorted("id")[-1].payment_state

    shopify_cancelled = fields.Boolean(
        string="Shopify Cancelled",
        default=False,
        index=True,
        help="True when this order was cancelled in Shopify.",
    )
    shopify_cancel_reason = fields.Char(
        string="Shopify Cancel Reason",
        help="Cancellation reason received from Shopify or sent from Odoo.",
    )
    shopify_is_archived = fields.Boolean(
        string="Shopify Archived",
        default=False,
        index=True,
        copy=False,
        help="True when the Shopify order is closed/archived (closed_at set). "
        "Metadata only — does not change Odoo Sales Order workflow.",
    )
    shopify_archived_at = fields.Datetime(
        string="Shopify Archived At",
        copy=False,
        help="Timestamp when the Shopify order was archived/closed.",
    )
    shopify_reopen_pending_review = fields.Boolean(
        string="Shopify Reopen Pending Review",
        default=False,
        index=True,
        copy=False,
        help="Shopify cancelled order was reopened; manual review required. "
        "Odoo Sales Order state is never auto-reset.",
    )
    shopify_reopened_at = fields.Datetime(
        string="Shopify Reopened At",
        copy=False,
        help="When the connector detected a Shopify cancelled-order reopen.",
    )
    shopify_reopen_payload = fields.Text(
        string="Shopify Reopen Payload Ref",
        copy=False,
        help="Safe truncated snapshot of reopen webhook fields for audit.",
    )
    shopify_reopen_replacement_id = fields.Many2one(
        "sale.order",
        string="Reopen Replacement Quotation",
        copy=False,
        ondelete="set null",
        help="Draft quotation created manually after a Shopify reopen review.",
    )
    shopify_reopen_original_id = fields.Many2one(
        "sale.order",
        string="Reopen Original Order",
        copy=False,
        ondelete="set null",
        index=True,
        help="Original cancelled Sales Order this replacement quotation was created from.",
    )

    shopify_refunded = fields.Boolean(
        string="Shopify Refunded",
        default=False,
        index=True,
        help="True when this order's refund has been synced between Odoo and Shopify.",
    )
    shopify_refund_date = fields.Datetime(
        string="Shopify Refund Date",
        help="Timestamp when the refund was synced/processed.",
        index=True,
    )
    shopify_refunded_amount = fields.Float(
        string="Shopify Refunded Amount",
        help="Cumulative refund amount synced from Shopify.",
    )
    shopify_payment_gateway = fields.Char(
        string="Shopify Payment Gateway",
        index=True,
        help="Primary payment gateway name from the Shopify order payload.",
    )
    shopify_order_total = fields.Float(
        string="Shopify Order Total",
        help="Total price from Shopify (gross).",
    )
    shopify_net_received = fields.Float(
        string="Shopify Net Received",
        help="Shopify-side calculated estimate only. Paymob reconciliation does not write this field.",
    )
    shopify_amount_paid = fields.Float(
        string="Shopify Amount Paid",
        help="Cumulative amount registered from Shopify payments.",
    )
    shopify_gateway_fee = fields.Float(
        string="Shopify Gateway Fee",
        help="Shopify-side estimated gateway fee only. Not the Paymob fee.",
    )
    paymob_order_amount = fields.Float(
        string="Paymob Order Amount",
        help="Paymob discount_details original_amount_cents, before the campaign discount.",
        copy=False,
    )
    paymob_discount_amount = fields.Float(
        string="Paymob Campaign Discount",
        help="Explicit Paymob campaign amount (discount_amount_cents). "
        "Reduces Paymob clearing. Does not include CAF and does not touch "
        "Accounts Receivable.",
        copy=False,
    )
    paymob_caf_amount = fields.Float(
        string="Paymob CAF",
        help="Instant-refund convenience fee paid by the customer and included "
        "in the card charge. Not a campaign discount and not Paymob commission. "
        "Display only.",
        copy=False,
    )
    paymob_gross_payment = fields.Float(
        string="Paymob Gross / Card Charge",
        help="Actual Paymob card charge. Includes CAF when the customer opted in. "
        "Not the Shopify order total.",
        copy=False,
    )
    paymob_fee_amount = fields.Float(
        string="Paymob Fee",
        help="Actual Paymob merchant fee, VAT included. Not the Shopify fee estimate.",
        copy=False,
    )
    paymob_net_settlement = fields.Float(
        string="Paymob Net Settlement",
        help="Card charge minus CAF minus the Paymob fee. Independent of "
        "shopify_net_received.",
        copy=False,
    )
    shopify_fee_discount_pending = fields.Float(
        string="Pending Fee Discount",
        help="Fee amount to apply as global discount at invoicing (invoice_discount mode).",
    )
    shopify_exchange_parent_id = fields.Many2one(
        "sale.order",
        string="Exchange Parent Order",
        ondelete="set null",
        index=True,
        help="Original order when this sale order is a replacement from an exchange.",
    )
    shopify_exchange_child_ids = fields.One2many(
        "sale.order",
        "shopify_exchange_parent_id",
        string="Exchange Replacement Orders",
    )
    shopify_exchange_price_diff = fields.Float(
        string="Exchange Price Difference",
        help="Replacement total minus returned total (positive = customer owes more).",
    )
    shopify_discount_source = fields.Char(
        string="Shopify Discount Source",
        help="Normalized discount sources from Shopify "
        "(coupon, automatic, manual, script, unknown).",
        index=True,
    )
    shopify_discount_code_list = fields.Char(
        string="Shopify Discount Codes",
        index=True,
        copy=False,
        help="Comma-separated Shopify discount codes applied to this order.",
    )
    shopify_total_discounts = fields.Float(
        string="Shopify Total Discounts",
        copy=False,
        help="Mirror of Shopify order total_discounts (shop currency).",
    )
    shopify_shipping_discount_amount = fields.Float(
        string="Shopify Shipping Discount",
        copy=False,
        help="Shipping discount amount (kept separate from product line discounts).",
    )
    shopify_discount_unallocated = fields.Float(
        string="Shopify Unallocated Discount",
        copy=False,
        help="Diagnostic: header total_discounts not explained by line+shipping allocations.",
    )
    shopify_discount_application_ids = fields.One2many(
        "shopify.discount.application",
        "order_id",
        string="Shopify Discount Applications",
        copy=False,
    )
    shopify_discount_allocation_ids = fields.One2many(
        "shopify.discount.allocation",
        "order_id",
        string="Shopify Discount Allocations",
        copy=False,
    )
    shopify_exchange_key = fields.Char(
        string="Shopify Exchange Key",
        index=True,
        help="Idempotency key for exchange processing (e.g. exchange-<order_id>).",
    )
    shopify_tags = fields.Char(
        string="Shopify Tags",
        index=True,
        help="Comma-separated order tags synced from Shopify.",
    )

    # Phase 6: terminal/idempotent accounting-edit decisions
    shopify_edit_terminal_key = fields.Char(
        string="Shopify Edit Terminal Key",
        index=True,
        copy=False,
        help="Idempotency key for a terminal post-invoice/paid edit decision.",
    )
    shopify_edit_terminal_strategy = fields.Char(
        string="Shopify Edit Terminal Strategy",
        copy=False,
    )
    shopify_edit_terminal_reason = fields.Text(
        string="Shopify Edit Terminal Reason",
        copy=False,
    )
    shopify_edit_terminal_at = fields.Datetime(
        string="Shopify Edit Terminal At",
        copy=False,
    )
    shopify_refund_terminal_ids = fields.Text(
        string="Shopify Refund Terminal IDs",
        copy=False,
        help=(
            "JSON list of Shopify refund IDs that were terminal-skipped before "
            "the pending-retry change. A missing invoice is no longer recorded here."
        ),
    )
    shopify_pending_refund_payloads = fields.Text(
        string="Shopify Pending Refund Payloads",
        copy=False,
        help=(
            "JSON object of Shopify refund id to refund payload. Written when "
            "refunds/create arrives before a posted customer invoice. Retried "
            "once that invoice exists. Not a terminal skip."
        ),
    )

    shopify_sync_log_count = fields.Integer(
        compute="_compute_shopify_timeline_counts",
    )
    shopify_credit_note_count = fields.Integer(
        compute="_compute_shopify_timeline_counts",
    )

    def _compute_shopify_timeline_counts(self):
        Log = self.env["shopify.sync.log"].sudo()
        Move = self.env["account.move"].sudo()
        for order in self:
            domain_logs = []
            if order.shopify_order_id:
                domain_logs = [("shopify_id", "=", order.shopify_order_id)]
            elif order.shopify_instance_id:
                domain_logs = [("store_id", "=", order.shopify_instance_id.id)]
            order.shopify_sync_log_count = Log.search_count(domain_logs) if domain_logs else 0
            order.shopify_credit_note_count = Move.search_count(
                [
                    ("move_type", "=", "out_refund"),
                    ("invoice_origin", "=", order.name),
                ]
            )

    def action_shopify_order_timeline(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Shopify Order Timeline"),
            "res_model": "sale.order",
            "res_id": self.id,
            "view_mode": "form",
            "target": "current",
            "context": {"shopify_timeline_mode": True},
        }

    def action_view_shopify_sync_logs(self):
        self.ensure_one()
        domain = [("store_id", "=", self.shopify_instance_id.id)] if self.shopify_instance_id else []
        if self.shopify_order_id:
            domain = [("shopify_id", "=", self.shopify_order_id)]
        return {
            "type": "ir.actions.act_window",
            "name": _("Shopify Sync Logs"),
            "res_model": "shopify.sync.log",
            "view_mode": "list,form",
            "domain": domain,
        }

    def action_view_shopify_credit_notes(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Credit Notes"),
            "res_model": "account.move",
            "view_mode": "list,form",
            "domain": [
                ("move_type", "=", "out_refund"),
                ("invoice_origin", "=", self.name),
            ],
        }

    def action_open_shopify_exchange_wizard(self):
        self.ensure_one()
        if not self.shopify_order_id:
            raise UserError(_("This order has no Shopify Order ID, so the exchange form cannot open."))
        if not self.shopify_instance_id:
            raise UserError(_(
                "This order is not linked to a Shopify store, so the exchange form cannot open. "
                "Set Shopify Store on the order, then try again."
            ))
        return {
            "type": "ir.actions.act_window",
            "name": _("Shopify Exchange"),
            "res_model": "shopify.exchange.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_sale_order_id": self.id,
                "default_store_id": self.shopify_instance_id.id,
            },
        }

    def action_open_shopify_cancel_wizard(self):
        self.ensure_one()
        if not self.shopify_order_id or not self.shopify_instance_id:
            return False
        return {
            "type": "ir.actions.act_window",
            "name": _("Cancel in Shopify"),
            "res_model": "shopify.cancel.order.wizard",
            "view_mode": "form",
            "target": "new",
            "context": {
                "default_sale_order_id": self.id,
                "default_store_id": self.shopify_instance_id.id,
            },
        }

    def action_mark_shopify_reopen_reviewed(self):
        """Clear pending-review flag only — never change SO state."""
        for order in self:
            if not order.shopify_reopen_pending_review:
                continue
            order.write({"shopify_reopen_pending_review": False})
            order.message_post(
                body=_(
                    "Shopify reopen marked as reviewed. "
                    "Sales Order state was not changed."
                )
            )
            # Close matching activities if still open.
            activities = self.env["mail.activity"].sudo().search(
                [
                    ("res_model", "=", "sale.order"),
                    ("res_id", "=", order.id),
                    (
                        "summary",
                        "=",
                        "Shopify order reopened — manual review required",
                    ),
                ]
            )
            activities.action_feedback(feedback=_("Marked reopen reviewed."))
        return True

    def action_view_shopify_reopen_replacement(self):
        self.ensure_one()
        if not self.shopify_reopen_replacement_id:
            return False
        return {
            "type": "ir.actions.act_window",
            "name": _("Reopen Replacement Quotation"),
            "res_model": "sale.order",
            "res_id": self.shopify_reopen_replacement_id.id,
            "view_mode": "form",
            "target": "current",
        }

    def action_create_shopify_reopen_replacement(self):
        """Create one linked draft quotation from safe commercial data only."""
        self.ensure_one()
        if self.shopify_reopen_replacement_id:
            raise UserError(
                _(
                    "A replacement quotation already exists (%s). "
                    "Open it instead of creating another."
                )
                % self.shopify_reopen_replacement_id.display_name
            )
        if not self.shopify_reopen_pending_review and not self.shopify_reopened_at:
            raise UserError(
                _("This order has no Shopify reopen review to act on.")
            )

        line_cmds = []
        for line in self.order_line.filtered(lambda l: not l.display_type):
            line_cmds.append(
                (
                    0,
                    0,
                    {
                        "product_id": line.product_id.id,
                        "name": line.name,
                        "product_uom_qty": line.product_uom_qty,
                        "product_uom_id": line.product_uom_id.id,
                        "price_unit": line.price_unit,
                        "discount": line.discount,
                        "tax_ids": [(6, 0, line.tax_ids.ids)],
                    },
                )
            )
        if not line_cmds:
            raise UserError(
                _("Cannot create a replacement quotation without product lines.")
            )

        vals = {
            "partner_id": self.partner_id.id,
            "partner_invoice_id": self.partner_invoice_id.id or self.partner_id.id,
            "partner_shipping_id": self.partner_shipping_id.id or self.partner_id.id,
            "company_id": self.company_id.id,
            "pricelist_id": self.pricelist_id.id,
            "currency_id": self.currency_id.id,
            "payment_term_id": self.payment_term_id.id,
            "warehouse_id": self.warehouse_id.id,
            "shopify_instance_id": self.shopify_instance_id.id,
            "shopify_reopen_original_id": self.id,
            "origin": _("Reopen replacement for %s") % self.name,
            "client_order_ref": _("REOPEN-%s")
            % (self.client_order_ref or self.name),
            "note": self.note,
            "order_line": line_cmds,
            # Intentionally omit shopify_order_id (unique) and financial flags.
        }
        replacement = self.env["sale.order"].create(vals)
        self.write({"shopify_reopen_replacement_id": replacement.id})
        self.message_post(
            body=_(
                "Created reopen replacement quotation %(name)s. "
                "Original Sales Order state unchanged."
            )
            % {"name": replacement.display_name}
        )
        replacement.message_post(
            body=_(
                "Replacement quotation for reopened Shopify order "
                "(original: %(name)s)."
            )
            % {"name": self.display_name}
        )
        return {
            "type": "ir.actions.act_window",
            "name": _("Reopen Replacement Quotation"),
            "res_model": "sale.order",
            "res_id": replacement.id,
            "view_mode": "form",
            "target": "current",
        }

    # WP1: Odoo 19 ignores ``_sql_constraints``; the legacy
    # unique(shopify_order_id) was never created in the database.
    # One Odoo order per (store, Shopify order id). Orders without a Shopify id
    # (manual, reopen replacement, exchange) are not constrained. Orders with a
    # Shopify id but no store are grouped under store 0 so they cannot duplicate
    # each other either.
    _shopify_order_store_uniq = models.UniqueIndex(
        "(COALESCE(shopify_instance_id, 0), shopify_order_id) "
        "WHERE shopify_order_id IS NOT NULL AND shopify_order_id <> ''",
        "This Shopify order is already imported for this store.",
    )

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        Store = self.env["shopify.store"].sudo()
        for rec, vals in zip(records, vals_list):
            if not vals.get("shopify_order_id"):
                continue
            shopify_user_id = False
            sid = vals.get("shopify_instance_id")
            if sid:
                store = Store.browse(sid)
                if store.exists():
                    user = store._resolve_import_order_salesperson_user()
                    shopify_user_id = user.id if user else False
            if not shopify_user_id:
                from ..services.order_service import OrderService

                shopify_user_id = OrderService(self.env)._resolve_shopify_user_id(store=None)
            if shopify_user_id:
                rec.user_id = shopify_user_id
        return records


class SaleOrderPostaCodDisplay(models.Model):
    _inherit = "sale.order"

    @api.depends("shopify_payment_gateway")
    def _compute_posta_is_cod_order(self):
        # Same gateway rule as account.payment._is_cod_order (display only).
        for order in self:
            gw = (order.shopify_payment_gateway or "").lower()
            order.posta_is_cod_order = bool(gw) and (
                "cod" in gw or "cash_on_delivery" in gw or "cash on delivery" in gw
            )
