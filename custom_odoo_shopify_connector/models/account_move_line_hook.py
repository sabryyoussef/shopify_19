from odoo import api, models


class AccountMoveLine(models.Model):
    _inherit = "account.move.line"

    def reconcile(self):
        """After any reconciliation, re-check manual SCOD collection status.

        account.payment.state is a stored computed field in Odoo 19 and the
        in_process -> paid transition never reaches AccountPayment.write(), so
        AccountPayment.action_post() fires before reconciliation exists. The
        reconciliation itself is the single funnel used by the payment register
        wizard and by the connector, making it the reliable point to evaluate
        whether a manual SCOD payment has now fully paid a COD invoice.
        """
        result = super().reconcile()
        self._sync_manual_scod_collection_status()
        return result

    def _sync_manual_scod_collection_status(self):
        """Update sale_order.posta_cod_collection_status for affected payments.

        Only the sale order status is written. This never creates a
        posta.cod.event, never writes posta_event_key, never creates a payment,
        and never changes Posta webhook behaviour. A sale order whose collected
        status came from a real Posta COD event (posta_last_event_key set) is
        never rolled back.
        """
        try:
            moves = self.move_id
            payments = self.env["account.payment"].sudo().search(
                [("move_id", "in", moves.ids)]
            )
            if not payments:
                return
            for payment in payments:
                if not payment.journal_id:
                    continue
                if payment.journal_id.code != "SCOD":
                    continue
                if payment.state == "paid":
                    self.env["account.payment"]._sync_manual_cod_collection_to_collected(
                        payment
                    )
                elif payment.state in ("cancel", "canceled", "draft", "stopped"):
                    self.env["account.payment"]._sync_manual_cod_collection_to_pending(
                        payment
                    )
        except Exception:
            import logging

            logging.getLogger(__name__).exception(
                "Manual SCOD collection sync failed after reconcile"
            )
