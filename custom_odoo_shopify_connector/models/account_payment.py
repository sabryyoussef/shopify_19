import logging

from odoo import fields, models

_logger = logging.getLogger(__name__)


class AccountPayment(models.Model):
    _inherit = "account.payment"

    shopify_transaction_id = fields.Char(
        string="Shopify Transaction ID",
        index=True,
        help="Shopify payment transaction id for idempotent payment registration.",
    )
    posta_event_key = fields.Char(
        string="Posta Event Key",
        index=True,
        copy=False,
        help="Posta COD event id used for idempotent collection payments.",
    )

    _sql_constraints = [
        (
            "posta_event_key_uniq",
            "unique(posta_event_key)",
            "A payment was already registered for this Posta event.",
        ),
    ]

    SCOD_JOURNAL_CODE = "SCOD"

    # account.payment.state is a stored COMPUTED field in Odoo 19, so the
    # in_process -> paid transition is written directly by the ORM and never
    # reaches write(). action_post() is the reliable post-reconciliation hook:
    # the payment register wizard and the connector both call it right after
    # the payment is reconciled with its invoice(s).
    def action_post(self):
        result = super().action_post()
        self._run_scod_collection_sync()
        return result

    def action_cancel(self):
        invoice_ids_by_payment = {
            payment.id: self._get_reconciled_invoice_ids(payment)
            for payment in self
        }
        result = super().action_cancel()
        self._run_scod_collection_sync(
            captured_invoice_ids=invoice_ids_by_payment
        )
        return result

    def action_draft(self):
        invoice_ids_by_payment = {
            payment.id: self._get_reconciled_invoice_ids(payment)
            for payment in self
        }
        result = super().action_draft()
        self._run_scod_collection_sync(
            captured_invoice_ids=invoice_ids_by_payment
        )
        return result

    def write(self, vals):
        result = super().write(vals)
        if "state" in vals:
            self._run_scod_collection_sync()
        return result

    def _run_scod_collection_sync(self, captured_invoice_ids=None):
        """Apply the manual-COD collection status sync for the current state.

        Only sale_order.posta_cod_collection_status is written. This never
        creates a posta.cod.event, never writes posta_event_key, never creates
        a payment, and never changes Posta webhook behaviour.

        A sale order whose collected status came from a real Posta COD event
        (posta_last_event_key set) is never rolled back.
        """
        try:
            for payment in self:
                if not payment.journal_id:
                    continue
                if payment.journal_id.code != self.SCOD_JOURNAL_CODE:
                    continue
                if payment.state == "paid":
                    self._sync_manual_cod_collection_to_collected(payment)
                elif payment.state in ("cancel", "canceled", "draft", "stopped"):
                    invoice_ids = None
                    if captured_invoice_ids is not None:
                        invoice_ids = captured_invoice_ids.get(payment.id, [])
                    self._sync_manual_cod_collection_to_pending(
                        payment,
                        invoice_ids=invoice_ids,
                    )
        except Exception:
            # Never let the COD-status sync abort a payment write/post.
            _logger.exception("Manual SCOD collection sync failed for payments %s", self.ids)

    def _is_cod_order(self, so):
        if not so.shopify_payment_gateway:
            return False
        gw = so.shopify_payment_gateway.lower()
        return "cod" in gw or "cash_on_delivery" in gw or "cash on delivery" in gw

    def _find_cod_sale_order_for_invoice(self, invoice):
        sale_orders = invoice.invoice_line_ids.mapped("sale_line_ids.order_id").filtered(
            lambda so: so.state != "cancel" and bool(so.shopify_order_id)
        )

        if len(sale_orders) == 1:
            so = sale_orders
        elif len(sale_orders) > 1:
            _logger.warning(
                "Manual SCOD sync skipped invoice %s: multiple linked Shopify sale orders %s",
                invoice.id,
                sale_orders.ids,
            )
            return False
        else:
            so = False

        if not so and invoice.invoice_origin:
            matches = self.env["sale.order"].sudo().search(
                [
                    ("name", "=", invoice.invoice_origin),
                    ("shopify_order_id", "!=", False),
                    ("state", "!=", "cancel"),
                ],
                limit=2,
            )
            if len(matches) == 1:
                so = matches
            elif len(matches) > 1:
                _logger.warning(
                    "Manual SCOD sync skipped invoice %s: ambiguous invoice_origin %s",
                    invoice.id,
                    invoice.invoice_origin,
                )
                return False

        if so and not self._is_cod_order(so):
            return False
        return so

    def _sync_manual_cod_collection_to_collected(self, payment):
        for inv_id in self._get_reconciled_invoice_ids(payment):
            invoice = self.env["account.move"].browse(inv_id)
            if invoice.state != "posted":
                continue
            if invoice.move_type != "out_invoice":
                continue
            if invoice.payment_state != "paid":
                continue
            so = self._find_cod_sale_order_for_invoice(invoice)
            if not so:
                continue
            if so.posta_cod_collection_status == "collected":
                continue
            so.write({"posta_cod_collection_status": "collected"})

    def _sync_manual_cod_collection_to_pending(self, payment, invoice_ids=None):
        if invoice_ids is None:
            invoice_ids = self._get_reconciled_invoice_ids(payment)
        for inv_id in invoice_ids:
            invoice = self.env["account.move"].browse(inv_id)
            so = self._find_cod_sale_order_for_invoice(invoice)
            if not so:
                continue
            if so.posta_cod_collection_status != "collected":
                continue
            # Backed by a real Posta COD event: never roll back.
            if so.posta_last_event_key:
                continue
            if self._other_paid_payment_covers_invoice(inv_id, payment.id):
                continue
            so.write({"posta_cod_collection_status": "pending"})

    def _other_paid_payment_covers_invoice(self, invoice_id, exclude_payment_id):
        if not invoice_id:
            return False
        Payment = self.env["account.payment"]
        for other in Payment.sudo().search([("state", "=", "paid")]):
            if other.id == exclude_payment_id:
                continue
            if invoice_id in self._get_reconciled_invoice_ids(other):
                return True
        return False

    def _get_reconciled_invoice_ids(self, payment):
        """Ids of customer invoices reconciled with this payment.

        Odoo 19 stores reconciliation on account.partial.reconcile as the
        singular debit_move_id / credit_move_id (older releases used the
        debit_line_ids / credit_line_ids many2many).
        """
        if not payment.move_id or not payment.move_id.line_ids:
            return []
        payment_line_ids = payment.move_id.line_ids.ids
        payment_lines = payment.move_id.line_ids
        PartialReconcile = self.env["account.partial.reconcile"]
        invoice_ids = set()

        partials = PartialReconcile.search(
            [
                "|",
                ("debit_move_id", "in", payment_line_ids),
                ("credit_move_id", "in", payment_line_ids),
            ],
            limit=None,
        )
        for pr in partials:
            for cl in (pr.debit_move_id | pr.credit_move_id) - payment_lines:
                if cl.move_id and cl.move_id.move_type == "out_invoice":
                    invoice_ids.add(cl.move_id.id)

        return list(invoice_ids)
