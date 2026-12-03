import logging

from odoo.exceptions import UserError

from . import lifecycle_logger as llog
from .shopify_datetime import parse_shopify_datetime

_logger = logging.getLogger(__name__)

# Empty means migration is still closed: no fulfillment may validate a picking.
GO_LIVE_CUTOFF_PARAM = "shopify.go_live_cutoff"

# Shopify fulfillment.status values that mean the fulfillment was reversed.
_REVERSED_STATES = ("cancelled", "canceled", "reversed", "failure", "error")


class ShopifyFulfillmentService:
    """P4 — Shopify fulfillment -> Odoo delivery/picking.

    Shopify is the source of truth for Shopify-originated fulfillment events.
    Guarantees:
      * Idempotent on Shopify fulfillment id (never deliver twice).
      * Only fulfilled quantities are delivered (partial supported); remaining
        stays pending via a backorder.
      * Unmappable fulfillment lines fail safely (no unrelated stock delivered).
      * Reversal after a completed picking is detected and flagged, never
        auto-reverted.
      * Shopify-originated pickings are marked so the Odoo->Shopify shipping
        cron does not echo them back (loop guard).
    """

    def __init__(self, env):
        self.env = env

    # ------------------------------------------------------------------
    # Idempotency (Shopify fulfillment id is the primary key)
    # ------------------------------------------------------------------
    @staticmethod
    def _fulfillment_ids(payload):
        return [str(f.get("id")) for f in (payload.get("fulfillments") or []) if f.get("id")]

    @staticmethod
    def _tracking_numbers(fulfillment):
        """WP-E: normalize Shopify's tracking_number(s) fields to a list."""
        numbers = fulfillment.get("tracking_numbers")
        if not numbers:
            single = fulfillment.get("tracking_number")
            numbers = [single] if single else []
        return [str(n) for n in numbers if n]

    @staticmethod
    def _processed_set(order):
        return set(filter(None, (order.shopify_fulfillment_ids or "").split(",")))

    def _mark_processed(self, order, ids):
        if not ids:
            return
        existing = self._processed_set(order)
        existing.update(str(i) for i in ids)
        order.shopify_fulfillment_ids = ",".join(sorted(filter(None, existing)))

    # ------------------------------------------------------------------
    # Pickings / move lines
    # ------------------------------------------------------------------
    def _get_pickings(self, order):
        return order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))

    def _outgoing_pickings(self, order):
        return order.picking_ids.filtered(lambda p: p.picking_type_code == "outgoing")

    def _use_transit_flow(self, order, store=None):
        if "izone.shipment" not in self.env:
            return False
        Shipment = self.env["izone.shipment"]
        store = store or order.shopify_instance_id
        return Shipment._use_transit_flow(order=order, store=store)

    def _delivery_completed(self, order, store=None):
        if self._use_transit_flow(order, store):
            return order.izone_customer_delivery_completed()
        pickings = self._outgoing_pickings(order)
        if not pickings:
            return False
        return all(p.state == "done" for p in pickings)

    def _ensure_reserved(self, pickings):
        for picking in pickings:
            if picking.state not in ("assigned", "confirmed"):
                picking.action_assign()

    def _ml_demand_qty(self, ml):
        if "quantity" in ml._fields:
            return float(ml.quantity or 0.0)
        return float(getattr(ml, "product_uom_qty", 0.0) or 0.0)

    def _ml_done_qty(self, ml):
        if "picked" in ml._fields:
            return float(ml.quantity or 0.0) if ml.picked else 0.0
        return float(getattr(ml, "qty_done", 0.0) or 0.0)

    def _ml_set_done(self, ml, qty):
        vals = {}
        if "quantity" in ml._fields:
            vals["quantity"] = qty
        if "picked" in ml._fields:
            vals["picked"] = bool(qty)
        if "qty_done" in ml._fields:
            vals["qty_done"] = qty
        if vals:
            ml.write(vals)

    # ------------------------------------------------------------------
    # Fulfillment line mapping
    # ------------------------------------------------------------------
    def _build_fulfilled_map(self, fulfillments):
        result = {}
        for fulfillment in fulfillments or []:
            location_id = str(fulfillment.get("location_id") or "")
            for line in fulfillment.get("line_items") or []:
                key = (
                    str(line.get("variant_id") or "") or None,
                    line.get("sku") or None,
                    location_id or None,
                )
                try:
                    qty = float(line.get("quantity") or 0.0)
                except Exception:
                    qty = 0.0
                result[key] = result.get(key, 0.0) + qty
        return result

    def _match_qty(self, product, fulfilled_map):
        variant_id = str(getattr(product, "shopify_variant_id", "") or "") or None
        sku = product.default_code or None
        total = 0.0
        for key, qty in fulfilled_map.items():
            k_variant, k_sku, _loc = key
            if (k_variant and variant_id and k_variant == variant_id) or (
                k_sku and sku and k_sku == sku
            ):
                total += qty
        return total

    def _find_unmapped(self, order, fulfilled_map):
        """Return fulfilled keys that map to no order line (unsafe to deliver)."""
        order_variants = set()
        order_skus = set()
        for line in order.order_line:
            if line.display_type:
                continue
            vid = str(getattr(line.product_id, "shopify_variant_id", "") or "") or None
            if vid:
                order_variants.add(vid)
            if line.product_id.default_code:
                order_skus.add(line.product_id.default_code)
        unmapped = []
        for key, qty in fulfilled_map.items():
            if qty <= 0:
                continue
            k_variant, k_sku, _loc = key
            matched = (k_variant and k_variant in order_variants) or (
                k_sku and k_sku in order_skus
            )
            if not matched:
                unmapped.append((k_variant, k_sku, qty))
        return unmapped

    # ------------------------------------------------------------------
    # Applying quantities
    # ------------------------------------------------------------------
    def _set_map_quantities(self, order, pickings, fulfilled_map):
        self._ensure_reserved(pickings)
        for line in order.order_line:
            fulfilled_qty = self._match_qty(line.product_id, fulfilled_map)
            if not fulfilled_qty:
                continue
            remaining = fulfilled_qty
            for picking in pickings:
                for move in picking.move_ids.filtered(lambda m: m.product_id == line.product_id):
                    for ml in move.move_line_ids:
                        if remaining <= 0:
                            break
                        demand = self._ml_demand_qty(ml) or float(move.product_uom_qty or 0.0)
                        done = self._ml_done_qty(ml)
                        available = demand - done
                        if available <= 0:
                            available = float(move.product_uom_qty or 0.0) - done
                        if available <= 0:
                            continue
                        to_apply = min(available, remaining)
                        self._ml_set_done(ml, done + to_apply)
                        remaining -= to_apply

    def _set_full_quantities(self, pickings):
        self._ensure_reserved(pickings)
        for picking in pickings:
            for ml in picking.move_line_ids:
                demand = self._ml_demand_qty(ml)
                if not demand and ml.move_id:
                    demand = float(ml.move_id.product_uom_qty or 0.0)
                if demand and not self._ml_done_qty(ml):
                    self._ml_set_done(ml, demand)

    def _migration_stock_validation_allowed(self, fulfillments):
        """Whether these fulfillments may validate a picking.

        Applies to normal import, historical import, and fulfillment replay,
        because each of those calls ``handle_fulfillment``. An empty
        ``shopify.go_live_cutoff`` fails closed. A fulfillment with no
        ``created_at``, or a ``created_at`` before the cutoff, is not validated.
        """
        raw = (
            self.env["ir.config_parameter"].sudo().get_param(GO_LIVE_CUTOFF_PARAM) or ""
        ).strip()
        if not raw:
            return False
        cutoff = parse_shopify_datetime(raw)
        if not cutoff:
            return False
        for fulfillment in fulfillments or []:
            created = parse_shopify_datetime((fulfillment or {}).get("created_at"))
            if not created or created < cutoff:
                return False
        return True

    def _validate_pickings_with_done(self, pickings):
        """Validate pickings that have any done qty; auto-create backorders so
        remaining quantities stay pending in a new picking."""
        validated = self.env["stock.picking"]
        for picking in pickings:
            if picking.state in ("done", "cancel"):
                continue
            if not any(self._ml_done_qty(ml) > 0 for ml in picking.move_line_ids):
                continue
            res = picking.with_context(skip_sms=True).button_validate()
            if isinstance(res, dict) and res.get("res_model") == "stock.backorder.confirmation":
                ctx = dict(res.get("context") or {})
                ctx["skip_sms"] = True
                wizard = self.env["stock.backorder.confirmation"].with_context(**ctx).create(
                    {"pick_ids": [(6, 0, picking.ids)]}
                )
                wizard.process()
            elif isinstance(res, dict) and res.get("res_model"):
                raise UserError(
                    "Picking %s was not validated: unexpected wizard %s."
                    % (picking.display_name, res.get("res_model"))
                )
            picking.invalidate_recordset(["state"])
            if picking.state != "done":
                raise UserError(
                    "Picking %s is %s after validation; expected done."
                    % (picking.display_name, picking.state)
                )
            validated |= picking
        return validated

    def _apply_inbound_tracking(self, order, fulfillments):
        """WP-E: write Shopify fulfillment tracking number(s) onto the
        outgoing picking(s) (and per-package tracking when Shopify reports
        multiple numbers for a multi-package shipment). Never overwrites a
        tracking reference already set (idempotent on replay).

        When delivery_bosta marks the picking as odoo_bosta-owned, inbound
        Shopify/Bosta-app tracking must not create a second source of truth
        or overwrite newer Odoo tracking.
        """
        if not fulfillments:
            return
        pickings = self._outgoing_pickings(order)
        if not pickings:
            return
        for fulfillment in fulfillments:
            numbers = self._tracking_numbers(fulfillment)
            if not numbers:
                continue
            tracking_ref = ",".join(dict.fromkeys(numbers))
            for picking in pickings:
                owner = getattr(picking, "bosta_shipment_owner", False)
                if owner == "odoo_bosta":
                    continue
                shipblu_owner = getattr(picking, "shipblu_shipment_owner", False)
                if shipblu_owner == "odoo_shipblu":
                    continue
                vals = {}
                if not (picking.carrier_tracking_ref or "").strip():
                    vals["carrier_tracking_ref"] = tracking_ref
                if "bosta_shipment_owner" in picking._fields and not owner:
                    vals["bosta_shipment_owner"] = "legacy_shopify"
                if "shipblu_shipment_owner" in picking._fields and not shipblu_owner:
                    company_name = ""
                    if isinstance(fulfillment, dict):
                        company_name = str(
                            fulfillment.get("tracking_company")
                            or fulfillment.get("trackingCompany")
                            or ""
                        )
                    if "shipblu" in company_name.lower() or not company_name:
                        vals["shipblu_shipment_owner"] = "legacy_shopify"
                if vals:
                    picking.write(vals)
                if len(numbers) > 1:
                    packages = picking.move_line_ids.mapped("result_package_id")
                    for pkg, number in zip(packages, numbers):
                        if pkg and not (pkg.carrier_tracking_ref or "").strip():
                            pkg.write({"carrier_tracking_ref": str(number)})

    def _mark_shopify_origin(self, order):
        """Mark newly-completed pickings as Shopify-originated (loop guard)."""
        for picking in self._outgoing_pickings(order).filtered(lambda p: p.state == "done"):
            if getattr(picking, "bosta_shipment_owner", False) == "odoo_bosta":
                continue
            vals = {}
            if not picking.shopify_fulfillment_origin:
                vals["shopify_fulfillment_origin"] = "shopify"
            if picking.shopify_shipping_status != "done":
                vals["shopify_shipping_status"] = "done"
            if "bosta_shipment_owner" in picking._fields and not picking.bosta_shipment_owner:
                vals["bosta_shipment_owner"] = "legacy_shopify"
            if vals:
                picking.write(vals)

    # ------------------------------------------------------------------
    # Refund guard
    # ------------------------------------------------------------------
    def _apply_refund_guard(self, order):
        shippable_lines = order.order_line.filtered(
            lambda l: not l.display_type and l.product_id.type != "service"
        )
        if not shippable_lines:
            if getattr(order, "shopify_refunded", False):
                return True
            return False
        all_refunded = all(
            (line.shopify_refunded_qty or 0.0) >= line.product_uom_qty
            for line in shippable_lines
        )
        if all_refunded or (
            getattr(order, "shopify_refunded", False)
            and not any(line.shopify_refunded_qty for line in shippable_lines)
        ):
            return True
        return False

    # ------------------------------------------------------------------
    # Reversal handling
    # ------------------------------------------------------------------
    def _handle_reversal(self, order, reversed_ids, trace, store=None):
        store = store or order.shopify_instance_id
        if self._use_transit_flow(order, store):
            Shipment = self.env["izone.shipment"]
            wf = Shipment.handle_fulfillment_reversal(order, reversed_ids)
            mode = wf.get("mode")
            if mode == "transit_returned":
                trace.step(
                    llog.STEP_FULFILLMENT_REVERSAL_DETECTED,
                    so=order.name,
                    status="ok",
                    fulfillment=",".join(reversed_ids),
                    msg="transit stock returned to WH (workflow)",
                )
                return {"ok": True, "reversal": True, "delivery_completed": False}
            if mode == "customer_return_required":
                note = "Shopify fulfillment %s reversed/cancelled" % ",".join(reversed_ids)
                order.write(
                    {
                        "shopify_fulfillment_reversal_flagged": True,
                        "shopify_fulfillment_note": (
                            note + "; customer delivery done - manual return required"
                        )[:255],
                    }
                )
                trace.step(
                    llog.STEP_FULFILLMENT_REVERSAL_DETECTED,
                    so=order.name,
                    status="warn",
                    level=logging.WARNING,
                    fulfillment=",".join(reversed_ids),
                    msg="customer delivery completed; flagged for controlled return",
                )
                return {"ok": False, "reversal": True, "delivery_completed": True}
            trace.step(
                llog.STEP_FULFILLMENT_REVERSAL_DETECTED,
                so=order.name,
                status="ok",
                fulfillment=",".join(reversed_ids),
                msg="fulfillment reversed before customer delivery (%s)" % mode,
            )
            return {"ok": False, "reversal": True, "delivery_completed": False}

        completed = self._delivery_completed(order, store) or any(
            p.state == "done" for p in self._outgoing_pickings(order)
        )
        note = "Shopify fulfillment %s reversed/cancelled" % ",".join(reversed_ids)
        if completed:
            order.write(
                {
                    "shopify_fulfillment_reversal_flagged": True,
                    "shopify_fulfillment_note": (note + "; picking already done - manual return required")[:255],
                }
            )
            trace.step(
                llog.STEP_FULFILLMENT_REVERSAL_DETECTED,
                so=order.name,
                status="warn",
                level=logging.WARNING,
                fulfillment=",".join(reversed_ids),
                msg="picking already done; flagged for controlled return (no auto-revert)",
            )
            return {"ok": False, "reversal": True, "delivery_completed": True}
        # Not yet delivered -> just record, nothing to revert.
        trace.step(
            llog.STEP_FULFILLMENT_REVERSAL_DETECTED,
            so=order.name,
            status="ok",
            fulfillment=",".join(reversed_ids),
            msg="fulfillment reversed before delivery; no picking to revert",
        )
        return {"ok": False, "reversal": True, "delivery_completed": False}

    # ------------------------------------------------------------------
    # Main entry
    # ------------------------------------------------------------------
    def handle_fulfillment(self, order, store, payload, correlation_id=None, trace=None):
        result = {"ok": False, "delivery_completed": False, "mapping_failed": False,
                  "reversal": False, "applied": False}
        if not order or not payload:
            return result

        trace = trace or llog.LifecycleTrace(
            correlation_id=correlation_id,
            op=llog.OP_FULFILLMENT,
            shop_order=getattr(order, "shopify_order_id", None),
            so=order.name,
        )

        fulfillments = payload.get("fulfillments") or []
        all_ids = self._fulfillment_ids(payload)
        fulfillment_status = payload.get("fulfillment_status")

        trace.step(
            llog.STEP_FULFILLMENT_RECEIVED,
            so=order.name,
            fulfillment=",".join(all_ids) or None,
            msg="status=%s fulfillments=%s" % (fulfillment_status, len(fulfillments)),
        )

        try:
            order.shopify_fulfillment_status = fulfillment_status
        except Exception:
            pass

        # Reversal detection (fulfillment.status cancelled/reversed).
        reversed_ids = [
            str(f.get("id"))
            for f in fulfillments
            if (f.get("status") or "").strip().lower() in _REVERSED_STATES and f.get("id")
        ]
        if reversed_ids:
            return self._handle_reversal(order, reversed_ids, trace, store=store)

        if self._apply_refund_guard(order):
            trace.step(llog.STEP_PICKING_UPDATED, so=order.name, status="noop",
                       msg="skipped: order fully refunded")
            return result

        # Idempotency: process only NEW fulfillment ids.
        processed = self._processed_set(order)
        new_fulfillments = (
            [f for f in fulfillments if str(f.get("id")) not in processed]
            if all_ids
            else fulfillments
        )
        new_ids = [str(f.get("id")) for f in new_fulfillments if f.get("id")]
        if all_ids and not new_fulfillments:
            trace.step(
                llog.STEP_FULFILLMENT_DUPLICATE,
                so=order.name,
                status="idempotent",
                fulfillment=",".join(all_ids),
                msg="all fulfillment ids already processed",
            )
            return {
                "ok": True,
                "delivery_completed": self._delivery_completed(order, store),
                "mapping_failed": False,
                "reversal": False,
                "applied": False,
            }

        # WP-E: capture inbound tracking numbers regardless of whether the
        # fulfillment carries line-item detail.
        self._apply_inbound_tracking(order, new_fulfillments)

        fulfilled_map = self._build_fulfilled_map(new_fulfillments)

        # Safe mapping check: never deliver unrelated stock for an unmappable line.
        if fulfilled_map:
            unmapped = self._find_unmapped(order, fulfilled_map)
            if unmapped:
                note = "Unmapped fulfillment lines: %s" % unmapped
                order.write(
                    {
                        "shopify_fulfillment_mapping_failed": True,
                        "shopify_fulfillment_note": note[:255],
                    }
                )
                trace.step(
                    llog.STEP_FULFILLMENT_MAPPING_FAILED,
                    so=order.name,
                    status="failed",
                    level=logging.WARNING,
                    fulfillment=",".join(new_ids) or None,
                    msg=note,
                )
                result["mapping_failed"] = True
                return result
            trace.step(
                llog.STEP_FULFILLMENT_MAPPED,
                so=order.name,
                fulfillment=",".join(new_ids) or None,
                msg="mapped %s fulfillment line group(s)" % len(fulfilled_map),
            )

        if not self._migration_stock_validation_allowed(new_fulfillments):
            trace.step(
                llog.STEP_PICKING_UPDATED,
                so=order.name,
                status="guard",
                msg="migration stock guard: fulfillment not validated",
            )
            return {
                "ok": True,
                "delivery_completed": False,
                "mapping_failed": False,
                "reversal": False,
                "applied": False,
                "stock_guard": True,
            }

        pickings = self._get_pickings(order)
        if not pickings:
            # Nothing open to deliver (already delivered or no stock moves).
            self._mark_processed(order, new_ids)
            trace.step(llog.STEP_PICKING_UPDATED, so=order.name, status="noop",
                       msg="no open pickings; fulfillment_status=%s" % fulfillment_status)
            return {
                "ok": True,
                "delivery_completed": self._delivery_completed(order, store),
                "mapping_failed": False,
                "reversal": False,
                "applied": False,
            }

        is_full = fulfillment_status == "fulfilled"
        use_transit = self._use_transit_flow(order, store)
        if fulfilled_map:
            self._set_map_quantities(order, pickings, fulfilled_map)
            if is_full:
                # Full fulfillment: ensure any remaining open qty is delivered.
                self._set_full_quantities(self._get_pickings(order))
        elif is_full:
            self._set_full_quantities(pickings)
        else:
            trace.step(llog.STEP_PICKING_UPDATED, so=order.name, status="noop",
                       msg="fulfillment_status=%s (no line detail; no validation)" % fulfillment_status)
            self._mark_processed(order, new_ids)
            return {
                "ok": True,
                "delivery_completed": self._delivery_completed(order, store),
                "mapping_failed": False,
                "reversal": False,
                "applied": False,
            }

        open_pickings = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))
        if use_transit:
            shipment = self.env["izone.shipment"].on_shopify_marked_fulfilled_ready_for_bosta(order)
            # Shopify Fulfilled is warehouse readiness only. Physical stock
            # handover is exclusively driven by an authenticated carrier
            # pickup event.
            validated = self.env["stock.picking"]
            self._mark_processed(order, new_ids)
            self._mark_shopify_origin(order)
            delivery_completed = self._delivery_completed(order, store)
        else:
            validated = self._validate_pickings_with_done(open_pickings)
            self._mark_processed(order, new_ids)
            self._mark_shopify_origin(order)
            if "izone.shipment" in self.env:
                self.env["izone.shipment"].sync_recorded_customer_delivery_from_stock(
                    order, source="fulfillment_direct_out"
                )
            delivery_completed = self._delivery_completed(order, store)
        step = llog.STEP_FULFILLMENT_APPLIED if is_full else llog.STEP_PARTIAL_FULFILLMENT_APPLIED
        trace.step(
            step,
            so=order.name,
            fulfillment=",".join(new_ids) or None,
            msg="validated=%s delivery_completed=%s" % (len(validated), delivery_completed),
        )
        for picking in validated:
            trace.step(
                llog.STEP_PICKING_VALIDATED,
                so=order.name,
                status="ok",
                msg="picking=%s state=%s" % (picking.name, picking.state),
            )

        return {"ok": True, "delivery_completed": delivery_completed, "mapping_failed": False,
                "reversal": False, "applied": True}
