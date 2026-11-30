# -*- coding: utf-8 -*-
import json
import logging

from odoo import SUPERUSER_ID, _, api, fields, models
from odoo.exceptions import AccessError, UserError
from odoo.tools import float_compare, float_is_zero

_logger = logging.getLogger(__name__)

# Posta statuses that must NEVER trigger COD payment
POSTA_NO_PAY_SHIPMENT = {
    "in_transit",
    "out_for_delivery",
    "attempted",
    "attempted_delivery",
    "failed",
    "failed_delivery",
    "failure",
    "returned",
    "rts",
    "return_to_shipper",
    "delivered",  # delivered alone is NOT collection
}

# Explicit collection signals (authoritative for cash)
POSTA_COLLECTED_SIGNALS = {
    "collected",
    "cod_collected",
    "cash_collected",
    "paid",
    "settled",
    "cod_paid",
    "payment_collected",
}


class PostaCodEvent(models.Model):
    """Durable Posta COD / shipment event log with idempotent payment processing."""

    _name = "posta.cod.event"
    _description = "Posta COD Collection Event"
    _order = "id desc"

    name = fields.Char(required=True, index=True)
    event_key = fields.Char(
        required=True,
        index=True,
        help="Unique Posta event id (idempotency key).",
    )
    sale_order_id = fields.Many2one("sale.order", index=True, ondelete="set null")
    shopify_order_id = fields.Char(index=True)
    order_name = fields.Char(index=True)
    tracking_ref = fields.Char(index=True)
    posta_shipment_status = fields.Char()
    collection_signal = fields.Char(
        help="Raw collection signal from Posta (collected/paid/settled/...).",
    )
    collected_amount = fields.Float()
    currency_id = fields.Many2one("res.currency")
    event_date = fields.Datetime()
    payload = fields.Text(help="Sanitized event payload for audit (no secrets).")
    state = fields.Selection(
        [
            ("received", "Received"),
            ("processed", "Processed"),
            ("skipped", "Skipped"),
            ("failed", "Failed"),
            ("duplicate", "Duplicate"),
        ],
        default="received",
        index=True,
        required=True,
    )
    result_message = fields.Char()
    payment_id = fields.Many2one("account.payment", copy=False)
    invoice_id = fields.Many2one("account.move", copy=False)

    _sql_constraints = [
        (
            "posta_cod_event_key_uniq",
            "unique(event_key)",
            "This Posta event was already received.",
        ),
    ]

    @api.model
    def _sanitize_payload(self, data):
        if not isinstance(data, dict):
            return json.dumps({"raw_type": type(data).__name__})
        blocked = {
            "secret",
            "token",
            "password",
            "api_key",
            "authorization",
            "signature",
        }
        clean = {}
        for k, v in data.items():
            if str(k).lower() in blocked:
                clean[k] = "***"
            else:
                clean[k] = v
        return json.dumps(clean, default=str)[:8000]

    @api.model
    def _norm(self, value):
        if value is None:
            return ""
        return str(value).strip().lower().replace(" ", "_").replace("-", "_")

    def _posta_manual_allowed(self):
        """Webhook and server jobs use sudo or the superuser and stay allowed.

        A normal user may read historical events but may not create or edit
        them unless they have Posta Integration Access.
        """
        if self.env.su or self.env.uid == SUPERUSER_ID:
            return True
        return self.env.user.has_group(
            "custom_odoo_shopify_connector.group_posta_integration"
        )

    @api.model
    def _ensure_admin_posta_access(self):
        """Keep the developer admin login entitled. Never touch other users."""
        group = self.env.ref(
            "custom_odoo_shopify_connector.group_posta_integration",
            raise_if_not_found=False,
        )
        admin = self.env.ref("base.user_admin", raise_if_not_found=False)
        if group and admin and group not in admin.group_ids:
            admin.sudo().write({"group_ids": [(4, group.id)]})

    def _check_posta_manual_access(self):
        if not self._posta_manual_allowed():
            raise AccessError(
                _(
                    "Posta integration is not enabled for this user. "
                    "Assign Posta Integration Access after commercial activation."
                )
            )

    @api.model
    def get_view(self, view_id=None, view_type="form", **options):
        """Block the Posta screen, including a direct action URL."""
        self._check_posta_manual_access()
        return super().get_view(view_id, view_type, **options)

    @api.model
    def get_views(self, views, options=None):
        self._check_posta_manual_access()
        return super().get_views(views, options)

    @api.model_create_multi
    def create(self, vals_list):
        self._check_posta_manual_access()
        return super().create(vals_list)

    def write(self, vals):
        self._check_posta_manual_access()
        return super().write(vals)

    @api.model
    def ingest_event(self, payload, source="webhook"):
        """Create+process a Posta event. Idempotent on event_key."""
        payload = payload or {}
        if (
            "izone.return.order" in self.env
            and self.env["izone.return.order"]._payload_is_customer_return_pickup(payload)
        ):
            return self._ignore_customer_return_pickup(payload)
        event_key = (
            payload.get("event_id")
            or payload.get("event_key")
            or payload.get("id")
            or payload.get("transaction_id")
        )
        if not event_key:
            raise UserError(_("Posta event missing event_id / event_key."))

        event_key = str(event_key)
        existing = self.sudo().search([("event_key", "=", event_key)], limit=1)
        if existing:
            existing.write(
                {
                    "state": "duplicate",
                    "result_message": existing.result_message
                    or "Duplicate event ignored (idempotent).",
                }
            )
            return existing

        shipment = payload.get("shipment_status") or payload.get("status") or ""
        collection = (
            payload.get("collection_status")
            or payload.get("cod_status")
            or payload.get("payment_status")
            or payload.get("collection_signal")
            or ""
        )
        amount = payload.get("collected_amount")
        if amount is None:
            amount = payload.get("amount")
        try:
            amount = float(amount) if amount is not None and amount != "" else 0.0
        except (TypeError, ValueError):
            amount = 0.0

        event = self.sudo().create(
            {
                "name": payload.get("name")
                or "Posta %s" % event_key,
                "event_key": event_key,
                "shopify_order_id": str(payload.get("shopify_order_id") or "") or False,
                "order_name": payload.get("order_name")
                or payload.get("order_reference")
                or False,
                "tracking_ref": payload.get("tracking_number")
                or payload.get("tracking_ref")
                or False,
                "posta_shipment_status": shipment or False,
                "collection_signal": collection or False,
                "collected_amount": amount,
                "event_date": fields.Datetime.now(),
                "payload": self._sanitize_payload(payload),
                "state": "received",
            }
        )
        event._process_event()
        return event

    def _ignore_customer_return_pickup(self, payload):
        """Do not apply CRP semantics on the COD/outbound webhook.

        The dedicated route is ``/bosta/webhook/customer_return``. A CRP payload
        posted here is stored as skipped and does not change shipment status,
        collection, or stock.
        """
        ReturnOrder = self.env["izone.return.order"]
        tracking = ReturnOrder._bosta_tracking_number(payload)
        state_code, _state_value, _timeline = ReturnOrder._bosta_state_parts(payload)
        event_key = str(
            payload.get("event_id")
            or payload.get("event_key")
            or payload.get("id")
            or payload.get("transaction_id")
            or "crp-ignored:%s:%s" % (tracking or "none", state_code if state_code is not False else "none")
        )
        existing = self.sudo().search([("event_key", "=", event_key)], limit=1)
        if existing:
            if existing.state != "duplicate":
                existing.write(
                    {
                        "state": "duplicate",
                        "result_message": existing.result_message
                        or "Duplicate event ignored (idempotent).",
                    }
                )
            return existing
        return self.sudo().create(
            {
                "name": payload.get("name") or "CRP ignored %s" % event_key,
                "event_key": event_key,
                "shopify_order_id": str(payload.get("shopify_order_id") or "") or False,
                "order_name": payload.get("order_name") or payload.get("order_reference") or False,
                "tracking_ref": tracking or False,
                "posta_shipment_status": False,
                "event_date": fields.Datetime.now(),
                "payload": self._sanitize_payload(payload),
                "state": "skipped",
                "result_message": (
                    "Customer Return Pickup was not applied on the COD webhook. "
                    "Use /bosta/webhook/customer_return."
                ),
            }
        )

    def _push_izone_lifecycle(self, order):
        """Forward Posta shipment signals to generic iZone shipping workflow (idempotent)."""
        if "izone.shipment" not in self.env or not order:
            return
        Shipment = self.env["izone.shipment"]
        ship = self._norm(self.posta_shipment_status)
        if not ship:
            return
        from odoo.addons.izone_shipping_workflow.services import lifecycle_core as iz_lc

        normalized = iz_lc.normalize_status(ship)
        if normalized == iz_lc.STATE_HANDED:
            return
        Shipment.apply_carrier_status(
            order,
            ship,
            carrier="posta",
            event_key="posta:lifecycle:%s" % self.event_key,
            tracking_ref=self.tracking_ref,
            payload={"posta_event_id": self.event_key},
        )

    def _resolve_sale_order(self):
        self.ensure_one()
        SaleOrder = self.env["sale.order"].sudo()
        order = SaleOrder.browse()
        if self.sale_order_id:
            return self.sale_order_id
        if self.shopify_order_id:
            order = SaleOrder.search(
                [("shopify_order_id", "=", str(self.shopify_order_id))], limit=1
            )
        if not order and self.order_name:
            name = str(self.order_name).lstrip("#")
            order = SaleOrder.search(
                ["|", ("name", "=", name), ("name", "=", name + "#")], limit=1
            )
            if not order:
                order = SaleOrder.search([("name", "ilike", name)], limit=1)
        if not order and self.tracking_ref:
            order = SaleOrder.search(
                [
                    "|",
                    ("posta_tracking_ref", "=", self.tracking_ref),
                    ("shopify_shipment_tracking_number", "=", self.tracking_ref),
                ],
                limit=1,
            )
        return order

    def _is_cod_order(self, order):
        gw = (order.shopify_payment_gateway or "").lower()
        return "cod" in gw or "cash on delivery" in gw or "cash_on_delivery" in gw

    def _cod_journal(self, order):
        Gateway = self.env["shopify.payment.gateway"].sudo()
        store = order.shopify_instance_id
        domain = [("gateway_type", "=", "cod"), ("active", "=", True)]
        if store:
            domain = [("instance_id", "=", store.id)] + domain
        gw = Gateway.search(domain, limit=1)
        if not gw:
            gw = Gateway.search(
                [("payment_code", "ilike", "Cash on Delivery"), ("active", "=", True)],
                limit=1,
            )
        return gw.odoo_journal_id if gw else self.env["account.journal"]

    def _process_event(self):
        self.ensure_one()
        order = self._resolve_sale_order()
        if not order:
            self.write(
                {
                    "state": "failed",
                    "result_message": "Could not resolve sale order from Posta event.",
                }
            )
            return

        self.sale_order_id = order.id
        ship_norm = self._norm(self.posta_shipment_status)
        coll_norm = self._norm(self.collection_signal)
        self._push_izone_lifecycle(order)

        # Always refresh Posta shipment status on the SO (never pays by itself).
        so_vals = {
            "posta_shipment_status": self.posta_shipment_status or ship_norm or False,
        }
        if self.tracking_ref:
            so_vals["posta_tracking_ref"] = self.tracking_ref

        is_collection = coll_norm in POSTA_COLLECTED_SIGNALS
        is_return = ship_norm in ("returned", "rts", "return_to_shipper") or coll_norm in (
            "returned",
            "rts",
            "not_collected",
            "failed",
        )
        is_attempt_fail = ship_norm in (
            "attempted",
            "attempted_delivery",
            "failed",
            "failed_delivery",
            "failure",
        )

        if is_return or (is_attempt_fail and not is_collection):
            status = "returned" if is_return and ship_norm in ("returned", "rts", "return_to_shipper") else "not_collected"
            if is_attempt_fail and not is_return:
                status = "failed" if "fail" in ship_norm else "not_collected"
            so_vals["posta_cod_collection_status"] = status
            order.write(so_vals)
            order.message_post(
                body=_(
                    "Posta event %(key)s: shipment=%(ship)s — no COD payment registered."
                )
                % {"key": self.event_key, "ship": self.posta_shipment_status or "-"}
            )
            self.write(
                {
                    "state": "skipped",
                    "result_message": "Non-collection Posta status; payment not registered.",
                }
            )
            return

        if not is_collection:
            # Delivered / in_transit / etc. without collection signal
            if order.posta_cod_collection_status not in ("collected", "amount_mismatch"):
                so_vals["posta_cod_collection_status"] = "pending"
            order.write(so_vals)
            order.message_post(
                body=_(
                    "Posta shipment update %(key)s: %(ship)s "
                    "(no collection signal — invoice payment unchanged)."
                )
                % {
                    "key": self.event_key,
                    "ship": self.posta_shipment_status or self.collection_signal or "-",
                }
            )
            self.write(
                {
                    "state": "skipped",
                    "result_message": "No authoritative collection signal; payment skipped.",
                }
            )
            return

        # --- Authoritative collection path ---
        if not self._is_cod_order(order):
            so_vals["posta_cod_collection_status"] = "exception"
            order.write(so_vals)
            self.write(
                {
                    "state": "skipped",
                    "result_message": "Order gateway is not COD; payment skipped.",
                }
            )
            return

        if order.posta_cod_collection_status == "collected" and order.posta_last_event_key:
            so_vals["posta_cod_collection_status"] = "collected"
            order.write(so_vals)
            self.write(
                {
                    "state": "duplicate",
                    "result_message": "Order already marked collected; no second payment.",
                }
            )
            return

        # Idempotent payment by event key on account.payment
        Payment = self.env["account.payment"].sudo()
        if Payment.search_count([("posta_event_key", "=", self.event_key)]):
            so_vals.update(
                {
                    "posta_cod_collection_status": "collected",
                    "posta_last_event_key": self.event_key,
                }
            )
            order.write(so_vals)
            self.write(
                {
                    "state": "duplicate",
                    "result_message": "Payment already exists for this Posta event_key.",
                }
            )
            return

        invoices = order.invoice_ids.filtered(
            lambda m: m.state == "posted" and m.move_type == "out_invoice"
        )
        if not invoices:
            so_vals["posta_cod_collection_status"] = "exception"
            order.write(so_vals)
            self.write(
                {
                    "state": "failed",
                    "result_message": "No posted customer invoice to pay.",
                }
            )
            return

        invoice = invoices.sorted("id")[-1]
        if invoice.payment_state in ("paid", "in_payment"):
            so_vals.update(
                {
                    "posta_cod_collection_status": "collected",
                    "posta_last_event_key": self.event_key,
                    "posta_collected_amount": self.collected_amount,
                    "posta_collection_date": fields.Datetime.now(),
                }
            )
            order.write(so_vals)
            self.write(
                {
                    "state": "skipped",
                    "invoice_id": invoice.id,
                    "result_message": "Invoice already paid; collection noted without new payment.",
                }
            )
            return

        residual = invoice.amount_residual
        currency = invoice.currency_id
        amount = self.collected_amount or 0.0
        if float_is_zero(amount, precision_rounding=currency.rounding):
            so_vals["posta_cod_collection_status"] = "exception"
            order.write(so_vals)
            self.write(
                {
                    "state": "failed",
                    "invoice_id": invoice.id,
                    "result_message": "Collected amount is zero.",
                }
            )
            return

        if float_compare(amount, residual, precision_rounding=currency.rounding) != 0:
            so_vals.update(
                {
                    "posta_cod_collection_status": "amount_mismatch",
                    "posta_collected_amount": amount,
                    "posta_collection_date": fields.Datetime.now(),
                    "posta_last_event_key": self.event_key,
                }
            )
            order.write(so_vals)
            order.message_post(
                body=_(
                    "Posta COD amount mismatch for event %(key)s: "
                    "collected=%(amt)s invoice residual=%(res)s. "
                    "Automatic payment blocked for finance review."
                )
                % {"key": self.event_key, "amt": amount, "res": residual}
            )
            self.write(
                {
                    "state": "failed",
                    "invoice_id": invoice.id,
                    "result_message": "Amount mismatch: collected=%s residual=%s"
                    % (amount, residual),
                }
            )
            return

        journal = self._cod_journal(order)
        if not journal:
            so_vals["posta_cod_collection_status"] = "exception"
            order.write(so_vals)
            self.write(
                {
                    "state": "failed",
                    "invoice_id": invoice.id,
                    "result_message": "Shopify COD Collection journal not configured.",
                }
            )
            return

        try:
            method_line = journal.inbound_payment_method_line_ids[:1]
            wizard = (
                self.env["account.payment.register"]
                .sudo()
                .with_context(active_model="account.move", active_ids=invoice.ids)
                .create(
                    {
                        "amount": amount,
                        "journal_id": journal.id,
                        "payment_method_line_id": method_line.id if method_line else False,
                    }
                )
            )
            payments = wizard._create_payments()
            to_validate = payments.filtered(lambda p: p.state in ("draft", "in_process"))
            if to_validate:
                if hasattr(to_validate, "action_validate"):
                    to_validate.action_validate()
                elif hasattr(to_validate, "action_post"):
                    to_validate.action_post()
            if payments:
                payments.write({"posta_event_key": self.event_key})
        except Exception as exc:
            _logger.exception("Posta COD payment failed for %s", order.name)
            so_vals["posta_cod_collection_status"] = "exception"
            order.write(so_vals)
            self.write(
                {
                    "state": "failed",
                    "invoice_id": invoice.id,
                    "result_message": "Payment registration error: %s" % exc,
                }
            )
            return

        so_vals.update(
            {
                "posta_cod_collection_status": "collected",
                "posta_collected_amount": amount,
                "posta_collection_date": fields.Datetime.now(),
                "posta_last_event_key": self.event_key,
            }
        )
        order.write(so_vals)
        order.message_post(
            body=_(
                "Posta COD collected (event %(key)s): amount %(amt)s via journal %(journal)s."
            )
            % {
                "key": self.event_key,
                "amt": amount,
                "journal": journal.display_name,
            }
        )
        self.write(
            {
                "state": "processed",
                "payment_id": payments[:1].id if payments else False,
                "invoice_id": invoice.id,
                "currency_id": currency.id,
                "result_message": "Payment registered.",
            }
        )
