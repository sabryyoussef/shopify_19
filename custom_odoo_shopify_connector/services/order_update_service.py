import logging

from odoo import _
from odoo.tools import float_round

from . import lifecycle_logger as llog

_logger = logging.getLogger(__name__)

# Update strategy labels (greppable, stable).
STRATEGY_IN_PLACE = "in_place"
STRATEGY_ADJUSTMENT_REQUIRED = "adjustment_required"  # posted invoice, not yet paid
STRATEGY_REFUND_REQUIRED = "refund_required"  # paid / partially paid accounting docs
STRATEGY_SKIPPED_IGNORE = "skipped_mode_ignore"
STRATEGY_BLOCKED_MODE = "blocked_confirmed_mode_restricted"
STRATEGY_BLOCKED_STATE = "blocked_state"


class OrderUpdateService:
    """Sync Shopify order edits to existing Odoo sale orders."""

    def __init__(self, env, import_service=None):
        self.env = env
        self.import_service = import_service

    # ------------------------------------------------------------------
    # Accounting-state helpers
    # ------------------------------------------------------------------
    def _posted_invoices(self, order):
        return order.invoice_ids.filtered(
            lambda m: m.state == "posted" and m.move_type == "out_invoice"
        )

    def _has_posted_invoice(self, order):
        return bool(self._posted_invoices(order))

    def _is_paid(self, order):
        """True when any posted customer invoice has received payment."""
        return any(
            inv.payment_state in ("paid", "in_payment", "partial")
            for inv in self._posted_invoices(order)
        )

    def select_update_strategy(self, order, store):
        """Choose the safe update strategy for an existing order.

        Approved order-edit rules:
        - Draft / Sent / Confirmed-with-no-posted-invoice -> safe in-place edit.
        - Posted invoice (not paid)  -> adjustment/credit-note required; never
          modify the posted invoice directly.
        - Paid                       -> credit-note / refund required; never
          modify paid accounting documents.
        """
        mode = store.order_edit_sync_mode or "draft_sent"
        if mode == "ignore":
            return STRATEGY_SKIPPED_IGNORE
        if self._is_paid(order):
            return STRATEGY_REFUND_REQUIRED
        if self._has_posted_invoice(order):
            return STRATEGY_ADJUSTMENT_REQUIRED
        # No posted invoice -> pre-invoice edits are safe where allowed.
        if order.state in ("draft", "sent"):
            return STRATEGY_IN_PLACE
        if order.state == "sale":
            # Confirmed but not invoiced: allowed only when the store opts in
            # (keeps the conservative 'draft_sent' default unchanged).
            if mode in ("confirmed", "with_adjustments"):
                return STRATEGY_IN_PLACE
            return STRATEGY_BLOCKED_MODE
        return STRATEGY_BLOCKED_STATE

    def _terminal_edit_key(self, payload, strategy):
        updated = str((payload or {}).get("updated_at") or "")
        return "%s|%s" % (updated, strategy)

    def _record_terminal_edit(self, order, store, payload, strategy, reason):
        """Record first terminal accounting-edit decision; suppress identical retries.

        Returns True if this is the first time this key is recorded (emit audit log).
        """
        from odoo import fields

        key = self._terminal_edit_key(payload, strategy)
        if order.shopify_edit_terminal_key == key:
            return False
        order.write(
            {
                "shopify_edit_terminal_key": key,
                "shopify_edit_terminal_strategy": strategy,
                "shopify_edit_terminal_reason": reason,
                "shopify_edit_terminal_at": fields.Datetime.now(),
            }
        )
        return True

    def _log(self, store, message, payload, status="success", order_id=False, correlation_id=None):
        self.env["shopify.sync.log.mixin"].create_log(
            store=store,
            log_type="order",
            message=message,
            payload=payload,
            status=status,
            order_id=order_id,
            correlation_id=correlation_id,
        )

    def _can_update_lines_in_place(self, order, store):
        mode = store.order_edit_sync_mode or "draft_sent"
        if mode == "ignore":
            return False
        if order.state in ("draft", "sent"):
            return True
        if mode in ("confirmed", "with_adjustments") and order.state == "sale":
            posted = order.invoice_ids.filtered(
                lambda m: m.state == "posted" and m.move_type == "out_invoice"
            )
            return not posted
        return False

    def _update_order_header(self, order, payload, store=None):
        from .order_service import OrderService

        vals = {}
        if payload.get("total_price") is not None:
            try:
                vals["shopify_order_total"] = float(payload.get("total_price") or 0.0)
            except (TypeError, ValueError):
                pass
        fulfillment_status = payload.get("fulfillment_status") or "unfulfilled"
        vals["shopify_fulfillment_status"] = fulfillment_status
        from .shipment_status import extract_shipment_status_from_payload

        vals.update(extract_shipment_status_from_payload(payload))
        # P3: advance the reconciliation baseline so polling won't re-detect this
        # same edit as a change on the next run.
        if payload.get("updated_at"):
            vals["shopify_updated_at"] = str(payload.get("updated_at"))
        gateway_names = payload.get("payment_gateway_names") or []
        if isinstance(gateway_names, str):
            gateway_names = [gateway_names]
        if gateway_names:
            vals["shopify_payment_gateway"] = gateway_names[0]
        elif payload.get("gateway"):
            vals["shopify_payment_gateway"] = payload.get("gateway")

        # WP-G: note is pure metadata, always safe to re-sync.
        note = payload.get("note")
        if note is not None and (order.note or "") != note:
            vals["note"] = note

        # WP-H: order tags, always safe to re-sync.
        order_service = OrderService(self.env, import_service=self.import_service)
        tags = order_service.extract_tags(payload)
        if tags and (order.shopify_tags or "") != tags:
            vals["shopify_tags"] = tags

        # WP-G: currency changes are accounting-sensitive; only apply while no
        # posted invoice exists for this order.
        if not self._has_posted_invoice(order):
            currency_id = order_service._get_currency_id(payload.get("currency"))
            if currency_id and order.currency_id.id != currency_id:
                vals["currency_id"] = currency_id

        if vals:
            order.write(vals)
            self._notify_izone_lifecycle(order, payload)

        # WP-D: customer name + billing/shipping contacts are delivery/CRM
        # metadata, safe to re-sync whenever the header itself is (never
        # touches invoiced/paid accounting documents).
        order_service.sync_customer_and_addresses(
            order, payload, store=store or order.shopify_instance_id
        )

    def _find_line_by_shopify_id(self, order, line_item_id):
        return order.order_line.filtered(
            lambda l: l.shopify_line_item_id == str(line_item_id) and not l.display_type
        )[:1]

    def _write_product_line_qty(self, sale_line, order, quantity):
        """Never reduce product_uom_qty below qty_delivered when stock workflow applies."""
        if "izone.shipment" not in self.env:
            sale_line.write({"product_uom_qty": quantity})
            return True
        Shipment = self.env["izone.shipment"]
        if Shipment._use_transit_flow(order=order):
            if Shipment.sync_shopify_line_quantity(sale_line, quantity, order):
                return True
            _logger.info(
                "Skipped illegal Shopify qty sync on %s line %s (qty=%s, delivered=%s)",
                order.name,
                sale_line.id,
                quantity,
                sale_line.qty_delivered,
            )
            return False
        sale_line.write({"product_uom_qty": quantity})
        return True

    def _notify_izone_lifecycle(self, order, payload=None):
        if "izone.shipment" not in self.env:
            return
        Shipment = self.env["izone.shipment"]
        if not Shipment._use_transit_flow(order=order):
            return
        from .shipment_status import extract_shipment_status_from_payload

        raw = order.shopify_shipment_status_raw
        norm = order.shopify_shipment_status
        if payload:
            ext = extract_shipment_status_from_payload(payload)
            raw = ext.get("shopify_shipment_status_raw") or raw
            norm = ext.get("shopify_shipment_status") or norm
        if not raw and not norm:
            return
        status_token = raw or norm
        updated_at = (payload or {}).get("updated_at") or order.shopify_updated_at or ""
        event_key = "shopify:lifecycle:%s:%s:%s" % (order.id, status_token, updated_at)
        if norm == "delivered" or status_token == "delivered":
            Shipment.on_shopify_shipment_status(order, "delivered")
            return
        # Shopify shipment status strings (picked up, in transit, etc.) are not
        # proof of warehouse handover — never authorize WH→Transit stock moves.
        from odoo.addons.izone_shipping_workflow.services import lifecycle_core as iz_lc

        normalized = iz_lc.normalize_status(status_token) or iz_lc.normalize_status(norm)
        if normalized == iz_lc.STATE_HANDED:
            return
        Shipment.apply_carrier_status(
            order,
            status_token,
            carrier="shopify",
            event_key=event_key,
            tracking_ref=order.shopify_shipment_tracking_number,
        )

    def _shopify_effective_quantity(self, item):
        """Return Shopify's current line quantity after order edits.

        Shopify keeps ``quantity`` as the original ordered quantity and sets
        ``current_quantity`` to the live quantity after edits/removals. Older
        payloads may not include ``current_quantity``, so keep ``quantity`` as
        the compatibility fallback.
        """
        qty = item.get("current_quantity")
        if qty is None:
            qty = item.get("quantity")
        return float(qty or 0.0)

    def _sync_lines_in_place(self, order, payload, store):
        from .order_service import OrderService

        # Confirmed sale orders may be locked; safe pre-invoice edits require a
        # temporary unlock. The lock state is always restored afterwards.
        was_locked = bool(getattr(order, "locked", False))
        if was_locked:
            order.sudo().write({"locked": False})
        try:
            self._sync_lines_in_place_unlocked(order, payload, store)
        finally:
            if was_locked and order.exists():
                order.sudo().write({"locked": True})

    def _sync_lines_in_place_unlocked(self, order, payload, store):
        from .order_service import OrderService
        from .discount_flags import (
            metadata_enabled,
            metadata_update_when_invoiced,
            phase_a_enabled,
            update_normalizer_enabled,
        )
        from .discount_metadata_service import DiscountMetadataService

        order_service = OrderService(self.env, import_service=self.import_service)
        order_service.reset_discount_plan()

        use_phase_a = phase_a_enabled(self.env) and update_normalizer_enabled(self.env)
        if use_phase_a:
            line_items = order_service.prepare_line_items_with_discounts(payload)
        else:
            line_items = payload.get("line_items") or []
            # P7: propagate tax-inclusive flag so tax mapping matches import behaviour.
            taxes_included = bool(payload.get("taxes_included"))
            for item in line_items:
                item.setdefault("_shopify_taxes_included", taxes_included)

        payload_ids = {str(item.get("id")) for item in line_items if item.get("id")}

        variant_map_by_id, product_by_variant_id, product_by_sku = order_service._prepare_line_product_lookups(
            store, line_items
        )

        for item in line_items:
            line_item_id = str(item.get("id") or "")
            if not line_item_id:
                continue
            sale_line = self._find_line_by_shopify_id(order, line_item_id)
            quantity = self._shopify_effective_quantity(item)
            price = float(item.get("price") or 0.0)
            discount_pct = order_service._compute_discount_pct(item, quantity, price)
            discount_amount = order_service._line_discount_amount(item)

            if sale_line:
                qty_vals = {
                    "price_unit": float_round(price, 2),
                    "discount": discount_pct,
                    "shopify_original_price": float_round(price, 2),
                }
                if use_phase_a:
                    qty_vals["shopify_line_discount_amount"] = float_round(discount_amount, 2)
                sale_line.write(qty_vals)
                self._write_product_line_qty(sale_line, order, quantity)
            else:
                product = order_service._resolve_line_product(
                    item, store, variant_map_by_id, product_by_variant_id, product_by_sku
                )
                vals = order_service._build_order_line_vals(order, item, store, product)
                self.env["sale.order.line"].create(vals)

        for sale_line in order.order_line.filtered(
            lambda l: l.shopify_line_item_id and not l.display_type
        ):
            if sale_line.shopify_line_item_id not in payload_ids:
                self._write_product_line_qty(sale_line, order, 0.0)

        # WP-J: reconcile the delivery line with any shipping_lines change.
        order_service.sync_shipping_lines_on_update(order, store, payload)

        if use_phase_a:
            # Money+header always; metadata rows when metadata.enabled.
            # When invoiced/paid, caller may invoke metadata-only path separately.
            order_service._persist_discount_metadata(order, payload)

        self._log(
            store,
            _("Shopify order edit synced to sale order %s (in-place).") % order.name,
            {"shopify_order_id": order.shopify_order_id, "line_count": len(line_items)},
            order_id=order.shopify_order_id,
        )

    def sync_discount_metadata_only(self, order, payload, store):
        """Refresh discount metadata without changing SO money fields.

        Used when accounting state blocks money edits but
        shopify.discount.metadata_update_when_invoiced is enabled.
        """
        from .discount_flags import (
            metadata_enabled,
            metadata_update_when_invoiced,
            phase_a_enabled,
        )
        from .discount_metadata_service import DiscountMetadataService
        from .order_service import OrderService

        if not (
            phase_a_enabled(self.env)
            and metadata_enabled(self.env)
            and metadata_update_when_invoiced(self.env)
        ):
            return False
        order_service = OrderService(self.env, import_service=self.import_service)
        order_service.reset_discount_plan()
        plan = order_service._ensure_discount_plan(payload)
        # money_fields=False: do not overwrite totals/sources that may diverge
        # from locked invoice; still upsert application/allocation rows.
        DiscountMetadataService(self.env).upsert_from_plan(
            order, plan, money_fields=False
        )
        return True

    def _sync_lines_with_adjustments(self, order, payload, store):
        from ..services.refund_sync_service import RefundSyncService

        refund_service = RefundSyncService(self.env)
        invoice = refund_service._find_posted_invoice(order)
        line_items = payload.get("line_items") or []
        refund_line_items = []

        for item in line_items:
            line_item_id = str(item.get("id") or "")
            sale_line = self._find_line_by_shopify_id(order, line_item_id)
            if not sale_line:
                continue
            new_qty = self._shopify_effective_quantity(item)
            old_qty = sale_line.product_uom_qty
            if new_qty < old_qty and invoice:
                return_qty = old_qty - new_qty
                refund_line_items.append(
                    {
                        "line_item_id": line_item_id,
                        "quantity": return_qty,
                        "subtotal": sale_line.price_unit
                        * return_qty
                        * (1 - (sale_line.discount or 0.0) / 100.0),
                    }
                )
            self._write_product_line_qty(sale_line, order, new_qty)

        if refund_line_items and invoice:
            refund_payload = {
                "id": "order-edit-%s-%s" % (order.id, payload.get("updated_at") or ""),
                "refund_line_items": refund_line_items,
                "note": _("Shopify order edit adjustment"),
            }
            if not refund_service._refund_already_processed(refund_payload["id"]):
                mapped = refund_service._map_refund_lines(order, refund_line_items)
                refund_service._create_partial_credit_note(
                    store, order, invoice, refund_payload, mapped
                )

        self._log(
            store,
            _("Shopify order edit synced to sale order %s (with adjustments).") % order.name,
            {"shopify_order_id": order.shopify_order_id},
            order_id=order.shopify_order_id,
        )

    def update_order_from_payload(self, order, payload, store, trace=None):
        if not order or not store:
            return order

        if trace is None:
            trace = llog.LifecycleTrace(
                op=llog.OP_UPDATE,
                shop_order=order.shopify_order_id,
                so=order.name,
            )
        else:
            trace.bind(so=order.name)

        mode = store.order_edit_sync_mode or "draft_sent"
        strategy = self.select_update_strategy(order, store)
        trace.step(
            llog.STEP_UPDATE_STRATEGY_SELECTED,
            so=order.name,
            msg="strategy=%s state=%s mode=%s" % (strategy, order.state, mode),
        )

        if strategy == STRATEGY_SKIPPED_IGNORE:
            self._log(
                store,
                _("Shopify order edit ignored for %s (order_edit_sync_mode=ignore).")
                % order.name,
                {"shopify_order_id": order.shopify_order_id, "strategy": strategy},
                order_id=order.shopify_order_id,
                correlation_id=trace.correlation_id,
            )
            trace.step(llog.STEP_SKIPPED, so=order.name, status="skipped", msg=strategy)
            return order

        # Safe metadata header update is allowed in every non-ignore case: these
        # are Shopify tracking fields on the sale order, not accounting documents.
        self._update_order_header(order, payload, store=store)

        if strategy == STRATEGY_IN_PLACE:
            self._sync_lines_in_place(order, payload, store)
            trace.step(
                llog.STEP_SO_UPDATED,
                so=order.name,
                msg="lines synced in place",
            )
        elif strategy == STRATEGY_ADJUSTMENT_REQUIRED:
            if mode == "with_adjustments":
                # Accounting-safe: create credit notes for reductions instead of
                # touching the posted invoice.
                self._sync_lines_with_adjustments(order, payload, store)
                self.sync_discount_metadata_only(order, payload, store)
                trace.step(
                    llog.STEP_SO_UPDATED,
                    so=order.name,
                    msg="adjustments applied (credit note flow)",
                )
            else:
                # Terminal block: never modify posted invoice. Log once per
                # Shopify updated_at; suppress identical webhook/poll retries.
                self.sync_discount_metadata_only(order, payload, store)
                reason = _(
                    "Shopify edit for %s has a POSTED invoice; direct line "
                    "modification blocked. Adjustment/credit-note required "
                    "(enable order_edit_sync_mode=with_adjustments to automate)."
                ) % order.name
                first = self._record_terminal_edit(order, store, payload, strategy, reason)
                if first:
                    posted = self._posted_invoices(order)[:1]
                    self._log(
                        store,
                        "TERMINAL: " + reason,
                        {
                            "shopify_order_id": order.shopify_order_id,
                            "strategy": strategy,
                            "updated_at": (payload or {}).get("updated_at"),
                            "invoice": posted.name if posted else False,
                            "invoice_state": posted.state if posted else False,
                            "payment_state": posted.payment_state if posted else False,
                            "action_required": "manual_credit_note_or_with_adjustments",
                        },
                        status="skipped",
                        order_id=order.shopify_order_id,
                        correlation_id=trace.correlation_id,
                    )
                trace.step(
                    llog.STEP_SO_UPDATED,
                    so=order.name,
                    status="blocked",
                    msg="posted invoice: terminal%s"
                    % ("" if first else " (suppressed retry)"),
                )
        elif strategy == STRATEGY_REFUND_REQUIRED:
            # Terminal block: never alter paid accounting documents.
            self.sync_discount_metadata_only(order, payload, store)
            reason = _(
                "Shopify edit for %s has PAID accounting documents; direct "
                "modification blocked. Use credit note / refund / additional "
                "invoice per the accounting-safe flow."
            ) % order.name
            first = self._record_terminal_edit(order, store, payload, strategy, reason)
            if first:
                posted = self._posted_invoices(order)[:1]
                self._log(
                    store,
                    "TERMINAL: " + reason,
                    {
                        "shopify_order_id": order.shopify_order_id,
                        "strategy": strategy,
                        "updated_at": (payload or {}).get("updated_at"),
                        "invoice": posted.name if posted else False,
                        "invoice_state": posted.state if posted else False,
                        "payment_state": posted.payment_state if posted else False,
                        "action_required": "manual_credit_note_or_refund",
                    },
                    status="skipped",
                    order_id=order.shopify_order_id,
                    correlation_id=trace.correlation_id,
                )
            trace.step(
                llog.STEP_SO_UPDATED,
                so=order.name,
                status="blocked",
                msg="paid documents: terminal%s"
                % ("" if first else " (suppressed retry)"),
            )
        else:
            # BLOCKED_MODE / BLOCKED_STATE
            self._log(
                store,
                _(
                    "Shopify order edit for %s: header/address synced; line sync "
                    "skipped (state=%s, mode=%s, strategy=%s)."
                )
                % (order.name, order.state, mode, strategy),
                {"shopify_order_id": order.shopify_order_id, "strategy": strategy},
                status="success",
                order_id=order.shopify_order_id,
                correlation_id=trace.correlation_id,
            )
            trace.step(
                llog.STEP_SO_UPDATED,
                so=order.name,
                status="blocked",
                msg=strategy,
            )

        from .payment_fee_service import PaymentFeeService

        # WP-J: remap a still-draft invoice's journal when the payment method
        # changed, before the gateway string / fee amounts are re-applied.
        self._remap_payment_journal(order, store, payload)

        fee_service = PaymentFeeService(self.env, import_service=self.import_service)
        fee_service.apply_fees_for_order(order, store, payload)
        importer = self.import_service
        if importer is None:
            from .order_import_service import OrderImportService

            importer = OrderImportService(self.env)
        importer.sync_external_payment_references(order, store, payload)
        return order

    def _remap_payment_journal(self, order, store, payload):
        """WP-J: when a Shopify order edit changes the payment gateway and the
        order has no paid/posted-and-paid accounting yet, remap any draft
        invoice's journal to the (possibly new) gateway's journal.

        ``shopify.payment.gateway.odoo_journal_id`` is normally a bank/cash
        journal used for *payment registration*; that side is already
        re-resolved fresh from the current payload on every run of
        ``sync_financials_on_update``, so it needs no remap here. Only remap
        the invoice's own ``journal_id`` when the configured gateway journal
        is actually a 'sale' journal (the only type Odoo allows there) --
        otherwise this would raise validation errors on a normal bank/cash
        payment-journal setup. Never touches a journal once payment evidence
        exists on the order."""
        if not order or not store or self._is_paid(order):
            return

        from .payment_fee_service import PaymentFeeService

        fee_service = PaymentFeeService(self.env, import_service=self.import_service)
        gateway = fee_service.resolve_gateway(store, payload)
        if not gateway or not gateway.odoo_journal_id:
            return
        if gateway.odoo_journal_id.type != "sale":
            return

        draft_invoices = order.invoice_ids.filtered(
            lambda m: m.move_type == "out_invoice" and m.state == "draft"
        )
        to_remap = draft_invoices.filtered(lambda m: m.journal_id != gateway.odoo_journal_id)
        if to_remap:
            to_remap.write({"journal_id": gateway.odoo_journal_id.id})
            self._log(
                store,
                _("Draft invoice journal remapped to %s for sale order %s (payment method change).")
                % (gateway.odoo_journal_id.name, order.name),
                {"shopify_order_id": order.shopify_order_id, "invoice_ids": to_remap.ids},
                order_id=order.shopify_order_id,
            )
