import logging

from odoo import _, fields
from odoo.exceptions import ValidationError
from odoo.tools import float_round
from .refund_plan import (
    order_payload_refund_action,
    plan_credit_amount,
    refund_transactions_amount,
    status_refund_id,
)

_logger = logging.getLogger(__name__)


class RefundSyncService:
    """Sync Shopify refunds to Odoo partial or full credit notes."""

    def __init__(self, env):
        self.env = env

    def _log(self, store, message, payload, status="success", order_id=False):
        self.env["shopify.sync.log.mixin"].create_log(
            store=store,
            log_type="refund",
            message=message,
            payload=payload,
            status=status,
            order_id=order_id,
        )

    def _find_posted_invoice(self, order):
        return self.env["account.move"].search(
            [
                ("move_type", "=", "out_invoice"),
                ("state", "=", "posted"),
                ("invoice_origin", "=", order.name),
            ],
            limit=1,
        )

    def _refund_already_processed(self, refund_id):
        if not refund_id:
            return False
        return bool(
            self.env["account.move"].search_count([("shopify_refund_id", "=", refund_id)])
        )

    def _refund_terminal_ids(self, order):
        import json
        raw = order.shopify_refund_terminal_ids or "[]"
        try:
            data = json.loads(raw)
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def _mark_refund_terminal(self, order, refund_id):
        import json
        ids = self._refund_terminal_ids(order)
        rid = str(refund_id)
        if rid in ids:
            return False
        ids.append(rid)
        order.write({"shopify_refund_terminal_ids": json.dumps(ids)})
        return True

    def _remove_refund_terminal_marker(self, order, refund_id):
        import json

        rid = str(refund_id or "")
        if not rid:
            return False
        ids = self._refund_terminal_ids(order)
        if rid not in ids:
            return False
        ids = [x for x in ids if x != rid]
        order.write({"shopify_refund_terminal_ids": json.dumps(ids)})
        return True

    def _pending_refund_map(self, order):
        import json

        raw = order.shopify_pending_refund_payloads or "{}"
        try:
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_pending_refunds(self, order, data):
        import json

        order.write({"shopify_pending_refund_payloads": json.dumps(data)})

    def _remember_pending_refund(self, order, refund_payload):
        """Persist refund payload until a posted invoice exists (not a terminal skip)."""
        import json

        refund_id = str((refund_payload or {}).get("id") or "")
        if not refund_id:
            return False
        data = self._pending_refund_map(order)
        data[refund_id] = refund_payload
        self._write_pending_refunds(order, data)
        self._remove_refund_terminal_marker(order, refund_id)
        return True

    def _forget_pending_refund(self, order, refund_id):
        refund_id = str(refund_id or "")
        if not refund_id:
            return False
        data = self._pending_refund_map(order)
        if refund_id not in data:
            return False
        data.pop(refund_id, None)
        self._write_pending_refunds(order, data)
        return True

    def rehydrate_legacy_terminal_refunds(self, store, order):
        """Recover pre-fix terminal markers using stored refunds/create webhook payloads."""
        import json

        if not (store and order):
            return False
        terminal = self._refund_terminal_ids(order)
        if not terminal:
            return False
        Event = self.env["shopify.webhook.event"].sudo()
        pending = self._pending_refund_map(order)
        changed = False
        for rid in list(terminal):
            if self._refund_already_processed(rid):
                self._remove_refund_terminal_marker(order, rid)
                changed = True
                continue
            if rid in pending:
                self._remove_refund_terminal_marker(order, rid)
                changed = True
                continue
            event = Event.search(
                [
                    ("store_id", "=", store.id),
                    ("topic", "=", "refunds/create"),
                    ("payload", "ilike", rid),
                ],
                order="create_date desc",
                limit=1,
            )
            if not event or not event.payload:
                continue
            try:
                payload = json.loads(event.payload)
            except Exception:
                continue
            if str(payload.get("id") or "") != rid:
                continue
            pending[rid] = payload
            self._remove_refund_terminal_marker(order, rid)
            changed = True
        if changed:
            self._write_pending_refunds(order, pending)
        return changed

    def process_pending_refunds(self, store, order):
        """Create credit notes for pending refunds once a posted invoice exists."""
        credits = self.env["account.move"]
        if not store or not order:
            return credits
        self.rehydrate_legacy_terminal_refunds(store, order)
        pending = self._pending_refund_map(order)
        if not pending or not self._find_posted_invoice(order):
            return credits
        for refund_id, payload in list(pending.items()):
            body = dict(payload) if isinstance(payload, dict) else {}
            body.setdefault("id", refund_id)
            credit = self.sync_refund_from_webhook(store, order, body)
            if credit:
                credits |= credit
        return credits

    def flush_pending_refunds_when_invoiced(self, store, order):
        """Shared hook after workflow posting: retry pending/legacy refunds."""
        return self.process_pending_refunds(store, order)

    def _map_refund_lines(self, order, refund_line_items):
        """Return list of dicts: sale_line, qty, amount."""
        mapped = []
        for rli in refund_line_items or []:
            line_item_id = str(rli.get("line_item_id") or "")
            qty = float(rli.get("quantity") or 0.0)
            if qty <= 0:
                continue
            subtotal = float(rli.get("subtotal") or 0.0)
            sale_line = order.order_line.filtered(
                lambda l: l.shopify_line_item_id == line_item_id and not l.display_type
            )[:1]
            if not sale_line and line_item_id:
                sale_line = order.order_line.filtered(
                    lambda l: str(l.id) == line_item_id and not l.display_type
                )[:1]
            mapped.append(
                {
                    "sale_line": sale_line,
                    "qty": qty,
                    "amount": subtotal,
                    "line_item_id": line_item_id,
                }
            )
        return mapped

    def _create_partial_credit_note(self, store, order, invoice, refund_payload, mapped_lines):
        refund_id = str(refund_payload.get("id") or "")
        line_commands = []
        for entry in mapped_lines:
            sale_line = entry["sale_line"]
            qty = entry["qty"]
            if sale_line:
                inv_line = invoice.invoice_line_ids.filtered(
                    lambda l: l.product_id == sale_line.product_id
                    and l.name == sale_line.name
                )[:1]
                if not inv_line:
                    inv_line = invoice.invoice_line_ids.filtered(
                        lambda l: l.product_id == sale_line.product_id
                    )[:1]
                price = entry["amount"] / qty if qty else sale_line.price_unit
                line_commands.append(
                    (
                        0,
                        0,
                        {
                            "product_id": sale_line.product_id.id,
                            "name": sale_line.name,
                            "quantity": qty,
                            "price_unit": float_round(price, 2),
                            "tax_ids": [(6, 0, (inv_line.tax_ids if inv_line else sale_line.tax_id).ids)],
                        },
                    )
                )
                sale_line.write(
                    {"shopify_refunded_qty": (sale_line.shopify_refunded_qty or 0.0) + qty}
                )
            elif entry["amount"] > 0:
                line_commands.append(
                    (
                        0,
                        0,
                        {
                            "name": _("Shopify refund line %s") % entry["line_item_id"],
                            "quantity": 1,
                            "price_unit": entry["amount"],
                        },
                    )
                )

        shipping_amount = float(
            (refund_payload.get("shipping") or {}).get("amount")
            or refund_payload.get("shipping_amount")
            or 0.0
        )
        if shipping_amount > 0:
            line_commands.append(
                (
                    0,
                    0,
                    {
                        "name": _("Shipping refund"),
                        "quantity": 1,
                        "price_unit": shipping_amount,
                    },
                )
            )

        if not line_commands:
            return self.env["account.move"]

        refund_total = sum(entry["amount"] for entry in mapped_lines) + shipping_amount
        # Remaining creditable amount (tax included) after earlier credit notes.
        action, remaining, prior = self._plan_credit(order, invoice, refund_id, None)
        if action == "none":
            return self.env["account.move"]

        credit = self.env["account.move"].create(
            {
                "move_type": "out_refund",
                "partner_id": invoice.partner_id.id,
                "journal_id": invoice.journal_id.id,
                "invoice_origin": order.name,
                "ref": self._refund_ref(order, refund_id, prior),
                "reversed_entry_id": invoice.id,
                "invoice_line_ids": line_commands,
            }
        )
        if credit.amount_total > remaining + 0.005:
            # Compare tax-included totals; never post a credit beyond what remains.
            amount_total = credit.amount_total
            credit.unlink()
            raise ValidationError(
                _(
                    "refund_exceeds_invoice order=%(order)s refund_id=%(rid)s requested=%(req)s "
                    "remaining=%(rem)s prior_credit_notes=%(prior)s"
                )
                % {
                    "order": order.name,
                    "rid": refund_id,
                    "req": amount_total,
                    "rem": remaining,
                    "prior": prior.mapped("name"),
                }
            )
        credit.action_post()
        credit.write(
            {
                "shopify_refunded": True,
                "shopify_refund_date": fields.Datetime.now(),
                "shopify_refund_id": refund_id or False,
            }
        )
        order.write(
            {
                "shopify_refunded_amount": (order.shopify_refunded_amount or 0.0) + refund_total,
                "shopify_refunded": True,
                "shopify_refund_date": fields.Datetime.now(),
            }
        )
        self._log(
            store,
            _("Partial credit note %s created for Shopify order %s.")
            % (credit.name, order.shopify_order_id),
            {"credit_note": credit.name, "refund_id": refund_id},
            order_id=order.shopify_order_id,
        )
        return credit

    def _prior_credit_notes(self, invoice):
        """Posted credit notes already issued against ``invoice`` (never cancelled here)."""
        return self.env["account.move"].search(
            [
                ("move_type", "=", "out_refund"),
                ("state", "=", "posted"),
                ("reversed_entry_id", "=", invoice.id),
            ],
            order="id",
        )

    def _refund_ref(self, order, refund_id, prior):
        ref = _("Shopify refund %s") % (refund_id or order.shopify_order_id)
        if prior:
            ref = "%s (%s %s)" % (ref, _("after"), ", ".join(prior.mapped("name")))
        return ref

    def _plan_credit(self, order, invoice, refund_id, requested):
        prior = self._prior_credit_notes(invoice)
        action, amount = plan_credit_amount(
            invoice.amount_total, sum(prior.mapped("amount_total")), requested
        )
        if action == "exceeds":
            raise ValidationError(
                _(
                    "refund_exceeds_invoice order=%(order)s refund_id=%(rid)s requested=%(req)s "
                    "remaining=%(rem)s prior_credit_notes=%(prior)s"
                )
                % {
                    "order": order.name,
                    "rid": refund_id,
                    "req": requested,
                    "rem": amount,
                    "prior": prior.mapped("name"),
                }
            )
        return action, amount, prior

    def _scale_credit_to_amount(self, credit, amount):
        """Scale a draft reversal so its total equals ``amount`` (never above it)."""
        total = credit.amount_total
        if not total:
            return
        factor = amount / total
        lines = credit.invoice_line_ids.filtered(lambda l: l.display_type == "product")
        for line in lines:
            line.price_unit = float_round(line.price_unit * factor, 2)
        main = lines.sorted(lambda l: abs(l.price_subtotal), reverse=True)[:1]
        for _attempt in range(4):
            diff = float_round(credit.amount_total - amount, 2)
            if not diff or not main or not main.quantity:
                break
            ratio = (main.price_total / main.price_subtotal) if main.price_subtotal else 1.0
            main.price_unit = float_round(main.price_unit - diff / ratio / main.quantity, 2)
        for _attempt in range(10):
            if float_round(credit.amount_total - amount, 2) <= 0 or not main:
                break
            main.price_unit = float_round(main.price_unit - 0.01, 2)

    def _create_full_reversal(self, store, order, invoice, refund_payload, requested=None):
        refund_id = str(refund_payload.get("id") or "")
        action, amount, prior = self._plan_credit(order, invoice, refund_id, requested)
        if action == "none":
            self._log(
                store,
                _("Refund %s for order %s skipped: invoice %s is already fully credited.")
                % (refund_id or "-", order.name, invoice.name),
                {"refund_id": refund_id, "prior_credit_notes": prior.mapped("name")},
                status="skipped",
                order_id=order.shopify_order_id,
            )
            return self.env["account.move"]
        credit = invoice._reverse_moves(
            default_values_list=[{"ref": self._refund_ref(order, refund_id, prior)}]
        )
        if credit and action == "amount":
            # Only the newly refunded amount; earlier credit notes stay untouched.
            self._scale_credit_to_amount(credit, amount)
        if credit:
            credit.action_post()
            credit.write(
                {
                    "shopify_refunded": True,
                    "shopify_refund_date": fields.Datetime.now(),
                    "shopify_refund_id": refund_id or False,
                }
            )
            order.write(
                {
                    "shopify_refunded": True,
                    "shopify_refund_date": fields.Datetime.now(),
                    "shopify_refunded_amount": (order.shopify_refunded_amount or 0.0) + credit.amount_total,
                }
            )
            self._log(
                store,
                _("%s credit note %s created for Shopify order %s.")
                % (_("Full") if action == "full" else _("Remaining-amount"), credit.name, order.shopify_order_id),
                {"credit_note": credit.name, "refund_id": refund_id, "prior_credit_notes": prior.mapped("name")},
                order_id=order.shopify_order_id,
            )
        return credit

    def _maybe_return_after_full_reversal(self, store, order, credit, note=None):
        """WP-C: after a full credit-note reversal (refund or cancel), create a
        return picking for any already-delivered (DONE) outgoing pickings, per
        ``refund_restock_mode``. No-op for credit_note_only or nothing shipped."""
        if not credit or (store.refund_restock_mode or "credit_note_only") == "credit_note_only":
            return self.env["stock.picking"]
        from .return_picking_service import ReturnPickingService

        return ReturnPickingService(self.env).create_return_for_cancelled_order(
            store, order, note
        )

    def sync_refund_from_webhook(self, store, order, refund_payload):
        refund_id = str(refund_payload.get("id") or "")
        if refund_id and "izone.return.order" in self.env:
            existing_return = self.env["izone.return.order"].search(
                [("shopify_refund_id", "=", refund_id)], limit=1
            )
            if existing_return:
                self._forget_pending_refund(order, refund_id)
                return existing_return.credit_note_id or self.env["account.move"]
        if self._refund_already_processed(refund_id):
            self._forget_pending_refund(order, refund_id)
            self._remove_refund_terminal_marker(order, refund_id)
            return self.env["account.move"]
        if self._customer_already_delivered(order) and "izone.return.order" in self.env:
            self.env["izone.return.order"].create_from_shopify_refund(order, refund_payload)
            self._forget_pending_refund(order, refund_id)
            self._log(
                store,
                _(
                    "PENDING RETURN: Refund %s for delivered order %s is a return "
                    "request. No credit note until warehouse receipt."
                )
                % (refund_id, order.name),
                refund_payload,
                status="skipped",
                order_id=order.shopify_order_id,
            )
            return self.env["account.move"]

        invoice = self._find_posted_invoice(order)
        if not invoice:
            if refund_id in self._refund_terminal_ids(order):
                self._remove_refund_terminal_marker(order, refund_id)
            self._remember_pending_refund(order, refund_payload)
            self._log(
                store,
                _(
                    "PENDING: Refund %s for order %s is waiting for a posted "
                    "invoice. No credit note and no stock move yet."
                )
                % (refund_id, order.name),
                refund_payload,
                status="skipped",
                order_id=order.shopify_order_id,
            )
            return self.env["account.move"]

        mode = store.refund_sync_mode or "line_level"
        refund_line_items = refund_payload.get("refund_line_items") or []
        credit = self.env["account.move"]

        if mode == "full" or not refund_line_items:
            requested = None if refund_line_items else refund_transactions_amount(refund_payload)
            credit = self._create_full_reversal(store, order, invoice, refund_payload, requested=requested)
            self._maybe_return_after_full_reversal(
                store, order, credit, refund_payload.get("note")
            )
        else:
            mapped = self._map_refund_lines(order, refund_line_items)
            if not mapped:
                credit = self._create_full_reversal(store, order, invoice, refund_payload)
                self._maybe_return_after_full_reversal(
                    store, order, credit, refund_payload.get("note")
                )
            else:
                credit = self._create_partial_credit_note(
                    store, order, invoice, refund_payload, mapped
                )
                if credit and store.refund_restock_mode in ("odoo_restock", "both"):
                    from .return_picking_service import ReturnPickingService

                    ReturnPickingService(self.env).create_return_from_refund(
                        store, order, refund_payload, mapped
                    )
        if credit:
            self._forget_pending_refund(order, refund_id)
            self._remove_refund_terminal_marker(order, refund_id)
        return credit

    def _customer_already_delivered(self, order):
        if not order or "izone.shipment" not in self.env:
            return False
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        return bool(shipment and shipment.customer_delivered)

    def sync_cancel_reversal(self, store, order, cancel_reason=None):
        """Create credit note for posted invoice when Shopify order is cancelled."""
        if not store or not order:
            return self.env["account.move"]
        if (store.cancel_sync_mode or "credit_note") == "cancel_only":
            return self.env["account.move"]

        cancel_refund_id = "cancel-%s" % (order.shopify_order_id or order.id)
        if self._refund_already_processed(cancel_refund_id):
            return self.env["account.move"]

        invoice = self._find_posted_invoice(order)
        if not invoice:
            return self.env["account.move"]

        refund_payload = {
            "id": cancel_refund_id,
            "note": cancel_reason or _("Shopify order cancelled"),
        }
        credit = self._create_full_reversal(store, order, invoice, refund_payload)
        if credit:
            self._log(
                store,
                _("Credit note %s created for cancelled Shopify order %s.")
                % (credit.name, order.shopify_order_id),
                {"credit_note": credit.name, "reason": cancel_reason},
                order_id=order.shopify_order_id,
            )
        return credit

    def payload_is_cancelled(self, payload):
        """True when Shopify has voided or cancelled the order."""
        payload = payload or {}
        if payload.get("cancelled_at"):
            return True
        return (payload.get("financial_status") or "").strip().lower() == "voided"

    def customer_already_received(self, order):
        """True when the customer-delivery leg has already posted.

        Handed-to-courier with an open reservation is still pre-delivery.
        """
        if not order:
            return False
        if self._customer_already_delivered(order):
            return True
        for line in order.order_line:
            if line.display_type or getattr(line, "is_delivery", False):
                continue
            if line.qty_delivered:
                return True
        return False

    def _zero_open_shipping(self, store, order):
        """Drop uninvoiced, undelivered shipping so a void cannot be invoiced."""
        product = store.delivery_product_id if store else False
        if not product or not order:
            return
        lines = order.order_line.filtered(
            lambda line: line.product_id == product
            and not line.display_type
            and not line.qty_invoiced
            and not line.qty_delivered
            and line.product_uom_qty
        )
        if lines:
            lines.write({"product_uom_qty": 0.0})

    def apply_polled_cancellation(self, store, order, payload):
        """Cancel a pre-delivery Shopify void. Delivered orders are left alone."""
        if not self.payload_is_cancelled(payload):
            return False
        if not order or order.state == "cancel" or order.shopify_cancelled:
            return False
        if self.customer_already_received(order):
            return False
        reason = (payload or {}).get("cancel_reason") or "shopify"
        return self.cancel_order_from_shopify(store, order, reason)

    def cancel_order_from_shopify(self, store, order, cancel_reason=None):
        """
        Cancel an Odoo sale order in response to Shopify cancellation.
        - Cancels draft invoices (no CN).
        - Cancels open/unfinished pickings.
        - Creates CN only when a posted invoice exists (via sync_cancel_reversal).
        - Cancels the sale order itself.
        Idempotent for already-cancelled orders.
        """
        if not order:
            return False
        if order.state == "cancel" or order.shopify_cancelled:
            return True

        if getattr(order, "locked", False):
            order.sudo().write({"locked": False})

        # Cancel draft invoices safely (never create CN for drafts)
        for invoice in order.invoice_ids.filtered(lambda m: m.state == "draft"):
            try:
                invoice.button_cancel()
            except Exception:
                invoice.write({"state": "cancel"})

        # Cancel unfinished stock operations
        for picking in order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel")):
            try:
                picking.action_cancel()
            except Exception:
                picking.write({"state": "cancel"})

        # An open shipping charge must not survive a pre-delivery void.
        # Invoiced shipping is left for the credit note.
        self._zero_open_shipping(store, order)

        # CN only if posted invoice exists
        self.sync_cancel_reversal(store, order, cancel_reason)

        # WP-C: goods already shipped (outgoing picking DONE) must come back
        # into stock per refund_restock_mode, independent of whether a credit
        # note/invoice exists for this cancellation.
        if (store.refund_restock_mode or "credit_note_only") != "credit_note_only":
            from .return_picking_service import ReturnPickingService

            ReturnPickingService(self.env).create_return_for_cancelled_order(
                store, order, cancel_reason
            )

        if order.state != "cancel":
            try:
                order.action_cancel()
            except Exception:
                order.write({"state": "cancel"})

        order.write(
            {
                "shopify_cancelled": True,
                "shopify_cancel_reason": cancel_reason or "shopify",
            }
        )
        self._log(
            store,
            _("Odoo sale order %s cancelled from Shopify.") % order.name,
            {"odoo_order": order.name, "reason": cancel_reason},
            order_id=order.shopify_order_id,
        )
        return True

    def sync_refund_from_order_payload(self, store, order, payload):
        """Handle refunds embedded on an order payload (import / poll / backfill).

        Prefer Shopify ``refunds`` array when present. Also run when
        financial_status is refunded/partially_refunded. COD / restock-only
        returns can leave financial_status as pending while still including
        refund line items — those must still create credit notes once an
        invoice exists.
        """
        financial_status = (payload.get("financial_status") or "").lower()
        refunds = payload.get("refunds") or []
        credits = self.env["account.move"]

        if refunds:
            for refund in refunds:
                credits |= self.sync_refund_from_webhook(store, order, refund)
            return credits

        status_id = status_refund_id(order.shopify_order_id or order.id)
        action = order_payload_refund_action(
            financial_status, False, self._refund_already_processed(status_id)
        )
        if action == "full_reversal":
            invoice = self._find_posted_invoice(order)
            if invoice:
                # Deterministic id: re-polling must not reverse the invoice again.
                credits = self._create_full_reversal(store, order, invoice, {"id": status_id})
        return credits

    def build_shopify_refund_payload(self, credit_note, sale_order):
        """Build Shopify Refunds API payload from Odoo credit note lines."""
        store = sale_order.shopify_instance_id
        restock_type = (store.outbound_refund_restock_type if store else "no_restock") or "no_restock"
        refund_line_items = []
        for inv_line in credit_note.invoice_line_ids.filtered(lambda l: not l.display_type):
            sale_line = sale_order.order_line.filtered(
                lambda l: l.product_id == inv_line.product_id and l.shopify_line_item_id
            )[:1]
            if not sale_line:
                continue
            refund_line_items.append(
                {
                    "line_item_id": int(sale_line.shopify_line_item_id),
                    "quantity": int(inv_line.quantity),
                    "restock_type": restock_type,
                }
            )

        amount = credit_note.amount_total
        payload = {
            "refund": {
                "notify": True,
                "note": credit_note.ref or "",
                "refund_line_items": refund_line_items,
                "transactions": [
                    {
                        "kind": "refund",
                        "amount": str(amount),
                        "gateway": sale_order.shopify_payment_gateway or "manual",
                    }
                ],
            }
        }
        if not refund_line_items:
            payload["refund"].pop("refund_line_items", None)
        return payload
