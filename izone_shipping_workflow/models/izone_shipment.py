# -*- coding: utf-8 -*-
import json
from contextlib import contextmanager
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare
from psycopg2 import errors as pg_errors


from ..services import lifecycle_core as lc
from . import izone_shipment_event as ev_mod

_logger = logging.getLogger(__name__)

# Config parameter: when "True", the legacy behaviour (Shopify fulfillment
# validates the OUT picking into Courier/Transit) is restored. Default: off,
# Shopify "Fulfilled" only means "ready for courier pickup".
PARAM_HANDOVER_ON_FULFILLMENT = "izone_shipping_workflow.handover_on_fulfillment"
# Context key a caller sets when the goods physically left the warehouse
# (e.g. a carrier pickup event). Only then is the handover validated.
CTX_PHYSICAL_HANDOVER = "izone_physical_handover"
BOSTA_PROVENANCE_KEY = "izone_provenance"
BOSTA_PROVENANCE_WEBHOOK = "bosta_outbound_webhook"


class IzonePickingNotDone(UserError):
    """A stock picking could not be validated to state 'done'.

    Raised by ``_izone_validate_picking``. The caller must not advance the
    shipment; ``ingest_event`` keeps the event in ``needs_review``.
    """

LIFECYCLE_SELECTION = [
    (lc.STATE_DRAFT, "Draft"),
    (lc.STATE_READY, "Ready to ship"),
    (lc.STATE_READY_BOSTA_PICKUP, "Ready for Bosta pickup"),
    (lc.STATE_HANDED, "Handed to courier"),
    (lc.STATE_IN_TRANSIT, "In transit"),
    (lc.STATE_OUT_FOR_DELIVERY, "Out for delivery"),
    (lc.STATE_DELIVERY_ATTEMPTED, "Delivery attempted"),
    (lc.STATE_DELIVERED, "Delivered to customer"),
    (lc.STATE_FAILED, "Delivery failed"),
    (lc.STATE_REFUSED, "Refused"),
    (lc.STATE_UNREACHABLE, "Unreachable"),
    (lc.STATE_RETURNING, "Returning"),
    (lc.STATE_RETURNED, "Returned to stock"),
    (lc.STATE_CANCELLED, "Cancelled"),
]


class IzoneShipment(models.Model):
    _name = "izone.shipment"
    _description = "iZone Shipment Lifecycle"
    _order = "id desc"

    name = fields.Char(required=True, default=lambda self: _("Shipment"))
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    sale_order_id = fields.Many2one("sale.order", required=True, index=True, ondelete="cascade")
    lifecycle_state = fields.Selection(LIFECYCLE_SELECTION, default=lc.STATE_DRAFT, required=True, index=True)
    transit_location_id = fields.Many2one("stock.location", domain="[('usage', '=', 'internal')]")
    handover_picking_ids = fields.Many2many(
        "stock.picking",
        "izone_shipment_handover_picking_rel",
        "shipment_id",
        "picking_id",
        string="Handover Pickings",
    )
    customer_picking_ids = fields.Many2many(
        "stock.picking",
        "izone_shipment_customer_picking_rel",
        "shipment_id",
        "picking_id",
        string="Customer Delivery Pickings",
    )
    return_picking_ids = fields.Many2many(
        "stock.picking",
        "izone_shipment_return_picking_rel",
        "shipment_id",
        "picking_id",
        string="Return Pickings",
    )
    event_ids = fields.One2many("izone.shipment.event", "shipment_id")
    bosta_outbound_ids = fields.One2many("izone.bosta.outbound.shipment", "shipment_id")
    customer_delivered = fields.Boolean(default=False, index=True)
    returned_to_stock = fields.Boolean(default=False, index=True)

    _sale_order_uniq = models.Constraint(
        "unique(sale_order_id)",
        "One shipment lifecycle record per sale order.",
    )

    # ------------------------------------------------------------------
    # Configuration
    # ------------------------------------------------------------------
    @api.model
    def _use_transit_flow(self, order=None, store=None):
        if store and getattr(store, "shopify_fulfillment_means_customer_delivery", False):
            return False
        if order:
            instance = getattr(order, "shopify_instance_id", None)
            if instance and getattr(instance, "shopify_fulfillment_means_customer_delivery", False):
                return False
        return (
            self.env["ir.config_parameter"].sudo().get_param("izone_shipping_workflow.use_transit", "True")
            == "True"
        )

    @api.model
    def _transit_location(self, company=None):
        company = company or self.env.company
        loc = self.env.ref("izone_shipping_workflow.stock_location_courier_transit", raise_if_not_found=False)
        if loc and (not loc.company_id or loc.company_id == company):
            return loc
        return self.env["stock.location"].search(
            [("name", "=", "Courier/Transit"), ("usage", "=", "internal"), ("company_id", "in", (False, company.id))],
            limit=1,
        )

    @api.model
    def for_order(self, order, create=True):
        shipment = self.search(
            [
                ("sale_order_id", "=", order.id),
                ("company_id", "=", order.company_id.id),
            ],
            limit=1,
        )
        if shipment or not create:
            return shipment
        transit = self._transit_location(order.company_id)
        return self.create(
            {
                "name": _("Shipment %s") % order.name,
                "sale_order_id": order.id,
                "company_id": order.company_id.id,
                "transit_location_id": transit.id if transit else False,
                "lifecycle_state": lc.STATE_READY if order.state == "sale" else lc.STATE_DRAFT,
            }
        )

    @api.model
    def on_shopify_marked_fulfilled_ready_for_bosta(self, order):
        """Shopify fulfilled by warehouse staff — ready for Bosta pickup (not delivered)."""
        if not self._use_transit_flow(order=order):
            return False
        shipment = self.for_order(order)
        shipment.lifecycle_state = lc.STATE_READY_BOSTA_PICKUP
        return shipment

    @api.model
    def ingest_event(
        self,
        event_key,
        carrier,
        raw_status,
        lifecycle_state,
        order=None,
        shipment=None,
        tracking_ref=None,
        payload=None,
        process=True,
    ):
        Event = self.env["izone.shipment.event"].sudo()
        existing = Event.search([("event_key", "=", event_key)], limit=1)
        provenance = self._izone_trusted_provenance(carrier, shipment, order)
        if existing and provenance and not existing.bosta_webhook_verified:
            # Authenticated redelivery: restore core fields from trusted
            # values (a pre-existing row may have been forged) and stamp.
            existing.write(
                {
                    "carrier": "bosta",
                    "lifecycle_state": lifecycle_state,
                    "shipment_id": provenance["shipment_id"],
                    "tracking_ref": tracking_ref,
                }
            )
            existing._izone_stamp_bosta_provenance(provenance)
        if existing:
            target = existing.shipment_id
            if process and target and existing.state in ("needs_review", "error") and existing.lifecycle_state:
                # Same event again: retry the stored event instead of
                # creating a second row. Done pickings are skipped downstream.
                target._izone_process_event(existing, existing.lifecycle_state)
                return existing
            existing.write({"state": "duplicate", "result_message": existing.result_message or "Duplicate event."})
            return existing
        if order and not shipment:
            shipment = self.for_order(order)
        provenance = self._izone_trusted_provenance(carrier, shipment, order)
        event = Event.create(
            {
                "name": "%s:%s" % (carrier, event_key),
                "event_key": event_key,
                "carrier": carrier or "unknown",
                "tracking_ref": tracking_ref,
                "raw_status": raw_status,
                "lifecycle_state": lifecycle_state,
                "shipment_id": shipment.id if shipment else False,
                "sale_order_id": order.id if order else (shipment.sale_order_id.id if shipment else False),
                "payload": json.dumps(payload or {}, default=str)[:8000],
            }
        )
        if provenance:
            event._izone_stamp_bosta_provenance(provenance)
        if process and shipment and lifecycle_state:
            shipment._izone_process_event(event, lifecycle_state)
        return event

    @api.model
    def _izone_trusted_provenance(self, carrier, shipment=None, order=None):
        """Provenance from the authenticated Bosta webhook contextvar, if it
        matches this carrier/shipment. Never derived from payload or context."""
        prov = ev_mod.current_bosta_provenance()
        if not prov or carrier != "bosta":
            return None
        if not shipment and order:
            shipment = self.for_order(order, create=False)
        if not shipment or shipment.id != prov.get("shipment_id"):
            return None
        return prov

    def _izone_process_event(self, event, lifecycle_state):
        """Apply one event inside a savepoint.

        Any failure rolls back every stock/shipment write of this attempt
        (no partial state) and the event row is kept for retry/review.
        """
        self.ensure_one()
        try:
            with self._izone_atomic():
                self._apply_lifecycle_state(lifecycle_state, source_event=event)
                event.invalidate_recordset(["state", "processed_at", "result_message"])
                if event.state == "skipped":
                    return event
            event.write({"state": "processed", "processed_at": fields.Datetime.now(), "result_message": "OK"})
        except IzonePickingNotDone as exc:
            _logger.warning("Shipment %s event %s needs review: %s", self.id, event.id, exc)
            event.write({"state": "needs_review", "result_message": str(exc)[:500]})
        except pg_errors.LockNotAvailable:
            _logger.warning("Shipment %s locked by another transaction; event %s kept for retry", self.id, event.id)
            event.write({"state": "needs_review", "result_message": "Shipment locked by a concurrent update; retry."})
        except Exception as exc:
            _logger.exception("Shipment event processing failed")
            event.write({"state": "error", "result_message": str(exc)[:500]})
        return event

    @api.model
    def map_carrier_status(self, *statuses):
        return lc.pick_strongest(*statuses)

    # ------------------------------------------------------------------
    # Stock legs
    # ------------------------------------------------------------------
    @contextmanager
    def _izone_atomic(self):
        """Savepoint that also drops the ORM cache when it rolls back.

        Without the invalidation a picking validated inside a failed attempt
        could still read ``done`` from the cache although the DB rolled back.
        """
        try:
            with self.env.cr.savepoint():
                yield
        except Exception:
            self.env.invalidate_all()
            raise

    def _izone_storable_lines(self):
        order = self.sale_order_id
        return order.order_line.filtered(
            lambda l: not l.display_type
            and l.product_id.type == "consu"
            and not l._is_delivery()
            and not getattr(l, "is_delivery", False)
        )

    def _izone_reconcile(self):
        """Per-product stock reconciliation of this shipment, from DONE moves only.

        ``{product_id: {ordered, handed, delivered, returned, in_transit, outstanding}}``
        in the product UoM.
        * ordered: sale lines (no section/note, no delivery/service lines)
        * handed: done moves into Courier/Transit
        * delivered: done moves into a customer location, minus done moves
          out of a customer location (post-delivery CRP receipts excluded)
        * returned: done moves Courier/Transit -> internal stock
        * in_transit = handed - delivered_from_transit - returned
        * outstanding = ordered - delivered
        """
        self.ensure_one()
        order = self.sale_order_id
        lines = self._izone_storable_lines()
        transit = self.transit_location_id or self._transit_location(self.company_id)
        rec = {}

        def row(pid):
            return rec.setdefault(
                pid, {"ordered": 0.0, "handed": 0.0, "delivered": 0.0, "from_transit": 0.0, "returned": 0.0}
            )

        for line in lines:
            row(line.product_id.id)["ordered"] += (line.product_uom_id or line.product_id.uom_id)._compute_quantity(
                line.product_uom_qty, line.product_id.uom_id
            )
        pickings = order.picking_ids | self.handover_picking_ids | self.customer_picking_ids | self.return_picking_ids
        moves = self.env["stock.move"].search(
            [("state", "=", "done"), "|", ("sale_line_id", "in", lines.ids), ("picking_id", "in", pickings.ids)]
        )
        product_ids = set(lines.product_id.ids)
        for move in moves:
            if move.product_id.id not in product_ids or move.izone_post_delivery_receipt:
                continue
            qty = move.product_qty
            src, dst = move.location_id, move.location_dest_id
            r = row(move.product_id.id)
            if transit and dst == transit and src != transit:
                r["handed"] += qty
            if dst.usage == "customer" and src.usage != "customer":
                r["delivered"] += qty
                if transit and src == transit:
                    r["from_transit"] += qty
            elif src.usage == "customer" and dst.usage != "customer":
                r["delivered"] -= qty
            if transit and src == transit and dst.usage == "internal" and dst != transit:
                r["returned"] += qty
        for r in rec.values():
            r["in_transit"] = r["handed"] - r["from_transit"] - r["returned"]
            r["outstanding"] = r["ordered"] - r["delivered"]
        return rec

    @api.model
    def _izone_fmt_rec(self, rec):
        return "; ".join(
            "product %s: ordered %g handed %g delivered %g returned %g in_transit %g outstanding %g"
            % (pid, r["ordered"], r["handed"], r["delivered"], r["returned"], r["in_transit"], r["outstanding"])
            for pid, r in sorted(rec.items())
        )

    def _izone_assert_delivery_complete(self):
        """Fail closed unless done customer moves cover every ordered quantity
        and no outgoing picking (e.g. a backorder) of the order is still active."""
        self.ensure_one()
        rec = self._izone_reconcile()
        if not any(r["ordered"] > 0 for r in rec.values()):
            raise IzonePickingNotDone(_("No storable ordered quantity; customer delivery cannot be verified."))
        short = {
            pid: r
            for pid, r in rec.items()
            if float_compare(
                r["delivered"], r["ordered"],
                precision_rounding=self.env["product.product"].browse(pid).uom_id.rounding or 0.01,
            ) < 0
        }
        active = self.sale_order_id.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
        )
        if short or active:
            raise IzonePickingNotDone(
                _("Delivery incomplete: outstanding quantity or active outgoing pickings (%s). %s")
                % (", ".join(active.mapped("name")) or "none", self._izone_fmt_rec(short or rec))
            )
        return rec

    def _izone_lock(self):
        """Row-lock the shipment(s); fail fast if a concurrent event holds it.

        FOR NO KEY UPDATE: exclusive between event processors, but it does not
        block inserts that only reference the shipment (FK KEY SHARE), so a
        concurrent event row is still stored and can go to needs_review."""
        if self.ids:
            self.env.cr.execute(
                "SELECT id FROM izone_shipment WHERE id IN %s FOR NO KEY UPDATE NOWAIT", (tuple(self.ids),)
            )

    @api.model
    def _izone_validate_picking(self, picking, backorder=True):
        """The only supported way to validate a stock leg in this module.

        * ``skip_sms``: stock_sms' ``_pre_action_done_hook`` otherwise returns
          the ``confirm.stock.sms`` wizard instead of validating (company
          setting ``stock_confirmation_type='sms'`` is a business choice and
          is not changed here).
        * backorder wizard: processed explicitly. ``backorder=True`` keeps the
          historical intent (create a backorder for the missing quantity).
        * any other wizard/action, or a picking that is not ``done`` after
          the call, raises ``IzonePickingNotDone``.
        """
        picking.ensure_one()
        if picking.state == "done":
            return picking
        if picking.state == "cancel":
            raise IzonePickingNotDone(_("Picking %s is cancelled.") % picking.name)
        ctx = {"skip_sms": True}
        res = picking.with_context(**ctx).button_validate()
        if isinstance(res, dict) and res.get("res_model") == "stock.backorder.confirmation":
            wctx = dict(res.get("context") or {})
            wctx.update(ctx)
            wizard = self.env["stock.backorder.confirmation"].with_context(**wctx).create(
                {"pick_ids": [(6, 0, picking.ids)]}
            )
            res = wizard.process() if backorder else wizard.process_cancel_backorder()
        elif isinstance(res, dict) and res.get("res_model"):
            raise IzonePickingNotDone(
                _("Picking %s was not validated: unexpected wizard %s.") % (picking.name, res.get("res_model"))
            )
        picking.invalidate_recordset(["state"])
        if picking.state != "done":
            raise IzonePickingNotDone(
                _("Picking %s is in state %s after validation, expected done.") % (picking.name, picking.state)
            )
        return picking

    @api.model
    def _izone_handover_on_fulfillment(self):
        return (
            self.env["ir.config_parameter"].sudo().get_param(PARAM_HANDOVER_ON_FULFILLMENT, "False") == "True"
        )

    @api.model
    def _payload_dict(self, payload):
        if isinstance(payload, dict):
            return payload
        if not payload:
            return {}
        try:
            return json.loads(payload)
        except (TypeError, ValueError):
            return {}

    def _bosta_pickup_authorized(self, source_event=None):
        """True only when server-side proof exists (HIGH-2).

        The event must carry protected provenance stamped by the authenticated
        Bosta webhook path and be linked to a positively correlated
        ``izone.bosta.outbound.shipment`` of this shipment/company. JSON
        payload keys and context flags grant nothing. Re-evaluated on every
        call, including needs_review retries.
        """
        if not source_event or getattr(source_event, "_name", None) != "izone.shipment.event":
            return False
        if len(self) != 1 or len(source_event) != 1:
            return False
        event = source_event.sudo()
        if not event.exists():
            return False
        outbound = event.bosta_outbound_id
        return bool(
            event.carrier == "bosta"
            and event.bosta_webhook_verified
            and event.bosta_physical_pickup
            and event.lifecycle_state == lc.STATE_HANDED
            and outbound
            and event.shipment_id.id == self.id
            and event.bosta_verified_shipment_id.id == self.id
            and outbound.shipment_id.id == self.id
            and outbound.company_id == self.company_id
        )

    @api.model
    def bosta_pickup_provenance_payload(self, correlation_reason=None, physical_pickup=True):
        """Build event payload markers set only by authenticated Bosta webhook ingest."""
        return {
            BOSTA_PROVENANCE_KEY: BOSTA_PROVENANCE_WEBHOOK,
            "bosta_webhook_authenticated": True,
            "bosta_correlation_verified": True,
            "bosta_physical_pickup": bool(physical_pickup),
            "bosta_correlation_reason": correlation_reason or "",
        }

    def handover_pickings(self, pickings, source_event=None):
        """Validate outgoing pickings to Courier/Transit.

        Stock moves only when ``source_event`` carries authenticated Bosta webhook
        pickup provenance. Shopify fulfilled / Posta / generic transit never
        authorize handover here.
        Every picking must reach ``done`` or nothing is written.
        """
        self.ensure_one()
        pickings = pickings.filtered(lambda p: p.state not in ("done", "cancel"))
        physical = self._bosta_pickup_authorized(source_event)
        if not physical:
            if lc._PRIORITY.get(self.lifecycle_state, 0) < lc._PRIORITY[lc.STATE_READY]:
                self.lifecycle_state = lc.STATE_READY
            return self.env["stock.picking"]
        if not pickings:
            return self.env["stock.picking"]
        transit = self.transit_location_id or self._transit_location(self.company_id)
        if not transit:
            raise UserError(_("Courier/Transit location is not configured."))
        validated = self.env["stock.picking"]
        with self._izone_atomic():
            self._izone_lock()
            for picking in pickings:
                if picking.picking_type_code != "outgoing":
                    continue
                picking.write({"location_dest_id": transit.id, "izone_transit_handover": True})
                for move in picking.move_ids:
                    move.write({"location_dest_id": transit.id})
                self._izone_validate_picking(picking, backorder=True)
                validated |= picking
            if validated:
                self.write(
                    {
                        "handover_picking_ids": [(4, p.id) for p in validated],
                        "lifecycle_state": lc.STATE_HANDED,
                    }
                )
        return validated

    def _products_in_transit(self):
        """{(product_id): qty} still in transit for this order (approximation from handover moves)."""
        self.ensure_one()
        qty_by_product = {}
        transit = self.transit_location_id
        if not transit:
            return qty_by_product
        for picking in self.handover_picking_ids.filtered(lambda p: p.state == "done"):
            for move in picking.move_ids.filtered(
                lambda m: m.state == "done"
                and m.product_id.type in ("consu", "product")
                and not (m.sale_line_id and m.sale_line_id.is_delivery)
            ):
                pid = move.product_id.id
                qty_by_product[pid] = qty_by_product.get(pid, 0.0) + move.product_uom_qty
        for picking in self.customer_picking_ids.filtered(lambda p: p.state == "done"):
            for move in picking.move_ids.filtered(lambda m: m.state == "done"):
                pid = move.product_id.id
                qty_by_product[pid] = qty_by_product.get(pid, 0.0) - move.product_uom_qty
        for picking in self.return_picking_ids.filtered(lambda p: p.state == "done"):
            for move in picking.move_ids.filtered(lambda m: m.state == "done"):
                pid = move.product_id.id
                qty_by_product[pid] = qty_by_product.get(pid, 0.0) - move.product_uom_qty
        return {k: v for k, v in qty_by_product.items() if v > 0}

    def deliver_to_customer(self):
        """Complete the customer leg; sets customer_delivered only when stock moved.

        * after a done handover: Transit -> Customers picking (reuses an open
          customer-leg picking of this shipment instead of creating another);
        * without a done handover (Shopify fulfilled is not a handover): the
          original OUT pickings are validated WH/Stock -> Customers. They must
          be fully reserved, otherwise ``IzonePickingNotDone``.
        * Fail closed (WP6-B3): after validation, done customer moves must
          cover every ordered quantity and no outgoing picking/backorder may
          stay active. A partial delivery of the handed-over portion is NOT
          kept: the whole attempt rolls back and the event goes to review.
        * No eligible picking (none, or all cancelled): delivered only when
          done customer moves already cover the full ordered quantity (an
          earlier completed delivery); otherwise ``IzonePickingNotDone``.
        """
        self.ensure_one()
        with self._izone_atomic():
            self._izone_lock()
            self.invalidate_recordset(["customer_delivered", "returned_to_stock"])
            if self.returned_to_stock:
                raise UserError(
                    _("Cannot deliver to customer after stock was returned for %s.")
                    % self.sale_order_id.display_name
                )
            if self.customer_delivered:
                return self.customer_picking_ids.filtered(lambda p: p.state == "done")
            order = self.sale_order_id
            if self.handover_picking_ids.filtered(lambda p: p.state == "done"):
                pickings = self._izone_customer_leg_from_transit(order)
            else:
                pickings = self._izone_direct_customer_pickings(order)
            for picking in pickings:
                self._izone_validate_picking(picking, backorder=False)
            self._izone_assert_delivery_complete()
            done_customer = order.picking_ids.filtered(
                lambda p: p.state == "done" and p.location_dest_id.usage == "customer"
            )
            self.write(
                {
                    "customer_picking_ids": [(4, p.id) for p in (pickings | done_customer)],
                    "lifecycle_state": lc.STATE_DELIVERED,
                    "customer_delivered": True,
                }
            )
        return pickings

    def _izone_customer_leg_from_transit(self, order):
        warehouse = order.warehouse_id
        if not warehouse:
            raise UserError(_("No warehouse on order %s") % order.name)
        transit = self.transit_location_id or self._transit_location(self.company_id)
        customer_loc = self.env.ref("stock.stock_location_customers")
        open_legs = self.customer_picking_ids.filtered(
            lambda p: p.izone_customer_leg and p.state not in ("done", "cancel")
        )
        if open_legs:
            for move in open_legs.move_ids.filtered(lambda m: m.state not in ("done", "cancel")):
                move.quantity = move.product_uom_qty
                move.picked = True
            return open_legs
        products = self._products_in_transit()
        move_lines = []
        for pid, qty in products.items():
            if qty <= 0:
                continue
            product = self.env["product.product"].browse(pid)
            sale_line = order.order_line.filtered(
                lambda l: l.product_id.id == pid and not l.display_type
            )[:1]
            move_vals = {
                "product_id": pid,
                "product_uom_qty": qty,
                "product_uom": product.uom_id.id,
                "location_id": transit.id,
                "location_dest_id": customer_loc.id,
            }
            if sale_line:
                move_vals["sale_line_id"] = sale_line.id
            move_lines.append((0, 0, move_vals))
        if not move_lines:
            return self.env["stock.picking"]
        picking = self.env["stock.picking"].create(
            {
                "picking_type_id": warehouse.out_type_id.id,
                "location_id": transit.id,
                "location_dest_id": customer_loc.id,
                "origin": order.name,
                "partner_id": order.partner_shipping_id.id or order.partner_id.id,
                "move_ids": move_lines,
                "izone_customer_leg": True,
            }
        )
        # The picking type may recompute the header locations; keep the leg coherent.
        picking.write({"location_id": transit.id, "location_dest_id": customer_loc.id})
        picking.action_confirm()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            move.picked = True
        return picking

    def _izone_direct_customer_pickings(self, order):
        pickings = order.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing"
            and p.state not in ("done", "cancel")
            and not p.izone_customer_leg
        )
        for picking in pickings:
            short = picking.move_ids.filtered(
                lambda m: m.state not in ("done", "cancel")
                and float_compare(m.quantity, m.product_uom_qty, precision_rounding=m.product_uom.rounding) < 0
            )
            if short:
                raise IzonePickingNotDone(
                    _("Picking %s is not fully reserved; customer delivery needs review.") % picking.name
                )
            picking.move_ids.filtered(lambda m: m.state not in ("done", "cancel")).picked = True
        return pickings

    def return_transit_to_stock(self):
        """Return products from Courier/Transit to WH/Stock (pre-delivery only).

        Fail closed (WP6-B3): ``returned_to_stock`` is set only when done
        return moves (Transit -> internal stock) verifiably cover everything
        that was handed over and not delivered. Nothing handed over, an
        inconsistent reconciliation or missing Transit inventory raises
        ``IzonePickingNotDone`` (event -> needs_review).
        """
        self.ensure_one()
        if self.customer_delivered:
            _logger.info(
                "Pre-delivery return blocked: %s is already customer_delivered",
                self.sale_order_id.display_name,
            )
            return self.env["stock.picking"]
        if self.returned_to_stock:
            return self.return_picking_ids.filtered(lambda p: p.state == "done")
        with self._izone_atomic():
            self._izone_lock()
            order = self.sale_order_id
            warehouse = order.warehouse_id
            transit = self.transit_location_id or self._transit_location(self.company_id)
            if not warehouse or not transit:
                raise IzonePickingNotDone(_("Warehouse or Courier/Transit location missing; return needs review."))
            stock_loc = warehouse.lot_stock_id
            rec = self._izone_reconcile()
            if not any(r["handed"] > 0 for r in rec.values()):
                raise IzonePickingNotDone(
                    _("Nothing was verifiably handed over to Courier/Transit; return to stock cannot be verified. %s")
                    % self._izone_fmt_rec(rec)
                )
            Quant = self.env["stock.quant"]
            move_lines = []
            for pid, r in rec.items():
                product = self.env["product.product"].browse(pid)
                rounding = product.uom_id.rounding or 0.01
                if float_compare(r["in_transit"], 0.0, precision_rounding=rounding) < 0:
                    raise IzonePickingNotDone(_("Inconsistent transit reconciliation. %s") % self._izone_fmt_rec(rec))
                if float_compare(r["in_transit"], 0.0, precision_rounding=rounding) == 0:
                    continue
                on_hand = sum(Quant.search([("product_id", "=", pid), ("location_id", "=", transit.id)]).mapped("quantity"))
                if float_compare(on_hand, r["in_transit"], precision_rounding=rounding) < 0:
                    raise IzonePickingNotDone(
                        _("Courier/Transit holds %(h)g of product %(p)s, expected %(e)g; return needs review.")
                        % {"h": on_hand, "p": pid, "e": r["in_transit"]}
                    )
                sale_line = order.order_line.filtered(lambda l: l.product_id.id == pid and not l.display_type)[:1]
                vals = {
                    "product_id": pid,
                    "product_uom_qty": r["in_transit"],
                    "product_uom": product.uom_id.id,
                    "location_id": transit.id,
                    "location_dest_id": stock_loc.id,
                }
                if sale_line:
                    vals["sale_line_id"] = sale_line.id
                move_lines.append((0, 0, vals))
            picking = self.env["stock.picking"]
            if move_lines:
                picking = self.env["stock.picking"].create(
                    {
                        "picking_type_id": warehouse.in_type_id.id,
                        "location_id": transit.id,
                        "location_dest_id": stock_loc.id,
                        "origin": _("Return %s") % order.name,
                        "partner_id": order.partner_id.id,
                        "move_ids": move_lines,
                        "izone_return_leg": True,
                    }
                )
                picking.write({"location_id": transit.id, "location_dest_id": stock_loc.id})
                picking.action_confirm()
                for move in picking.move_ids:
                    move.quantity = move.product_uom_qty
                    move.picked = True
                self._izone_validate_picking(picking, backorder=False)
                self.write({"return_picking_ids": [(4, picking.id)]})
            after = self._izone_reconcile()
            if not any(r["returned"] > 0 for r in after.values()) or any(
                abs(r["in_transit"]) > 1e-6 for r in after.values()
            ):
                raise IzonePickingNotDone(_("Return to stock not verified. %s") % self._izone_fmt_rec(after))
            self.write({"lifecycle_state": lc.STATE_RETURNED, "returned_to_stock": True})
        self._notify_finance_if_needed()
        return picking

    def _apply_lifecycle_state(self, state, source_event=None):
        self.ensure_one()
        state = lc.normalize_status(state) or state
        allowed, reason = lc.transition_allowed(
            self.lifecycle_state,
            state,
            customer_delivered=self.customer_delivered,
            returned_to_stock=self.returned_to_stock,
        )
        if not allowed:
            _logger.info(
                "Ignored lifecycle transition %s -> %s on %s (%s)",
                self.lifecycle_state,
                state,
                self.sale_order_id.display_name,
                reason,
            )
            if source_event:
                source_event.write(
                    {
                        "state": "skipped",
                        "result_message": reason,
                        "processed_at": fields.Datetime.now(),
                    }
                )
            return
        if lc.should_complete_customer_delivery(state):
            if not self.customer_delivered:
                self.deliver_to_customer()
            if not self.customer_delivered:
                raise IzonePickingNotDone(_("Customer delivery was not completed."))
            if self.customer_delivered:
                self._notify_invoice_on_customer_delivery()
        elif lc.should_return_to_stock(state):
            # Fail closed. A returned/returning/refused signal after the
            # customer already received the goods is not an outbound reversal.
            if self.customer_delivered:
                _logger.info(
                    "Carrier return status %s ignored for delivered shipment %s",
                    state,
                    self.sale_order_id.display_name,
                )
                return
            if not self.returned_to_stock:
                self.return_transit_to_stock()
            if not self.returned_to_stock:
                raise IzonePickingNotDone(_("Return to stock was not completed."))
        elif state == lc.STATE_HANDED:
            if not self._bosta_pickup_authorized(source_event):
                raise IzonePickingNotDone(
                    _("Physical WH-to-transit handover requires authenticated Bosta pickup provenance.")
                )
            open_out = self.sale_order_id.picking_ids.filtered(
                lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
            )
            done_handover = self.handover_picking_ids.filtered(lambda p: p.state == "done")
            if not done_handover:
                validated = self.handover_pickings(open_out, source_event=source_event)
                if not validated:
                    raise IzonePickingNotDone(
                        _("Confirmed carrier pickup has no eligible outgoing picking; review required.")
                    )
            self.lifecycle_state = lc.STATE_HANDED
        elif state in (
            lc.STATE_IN_TRANSIT,
            lc.STATE_OUT_FOR_DELIVERY,
            lc.STATE_DELIVERY_ATTEMPTED,
            lc.STATE_READY_BOSTA_PICKUP,
        ):
            self.lifecycle_state = state
        elif lc.is_retryable_failure(state):
            self.lifecycle_state = state
        elif state == lc.STATE_UNREACHABLE:
            self.lifecycle_state = state
        else:
            self.lifecycle_state = state

    @api.model
    def apply_carrier_status(
        self, order, *raw_statuses, carrier="posta", event_key=None, tracking_ref=None, payload=None
    ):
        if not self._use_transit_flow(order=order):
            return False
        shipment = self.for_order(order)
        state = self.map_carrier_status(*raw_statuses)
        if not state:
            return False
        key = event_key or "carrier:%s:%s:%s" % (carrier, order.id, state)
        self.ingest_event(
            key,
            carrier,
            "/".join(str(s) for s in raw_statuses if s),
            state,
            order=order,
            shipment=shipment,
            tracking_ref=tracking_ref,
            payload=payload if payload is not None else {"statuses": list(raw_statuses)},
        )
        return True

    @api.model
    def on_shopify_shipment_status(self, order, normalized_status):
        if not self._use_transit_flow(order=order, store=order.shopify_instance_id):
            return False
        state = lc.normalize_status(normalized_status)
        if state != lc.STATE_DELIVERED:
            shipment = self.for_order(order, create=False)
            if shipment and state:
                shipment.lifecycle_state = state
            return False
        shipment = self.for_order(order)
        key = "shopify:shipment_status:%s:%s" % (order.id, normalized_status)
        self.ingest_event(
            key,
            "shopify",
            normalized_status,
            lc.STATE_DELIVERED,
            order=order,
            shipment=shipment,
        )
        return True

    @api.model
    def sync_shopify_line_quantity(self, sale_line, new_qty, order):
        """Safe line qty sync — never violate qty_delivered."""
        shipment = self.for_order(order, create=False)
        delivered = sale_line.qty_delivered or 0.0
        if new_qty >= delivered:
            sale_line.write({"product_uom_qty": new_qty})
            return True
        if delivered <= 0:
            sale_line.write({"product_uom_qty": new_qty})
            return True
        if shipment and shipment.customer_delivered:
            return False
        if shipment and shipment.returned_to_stock:
            sale_line.write({"product_uom_qty": new_qty})
            return True
        if shipment and shipment.lifecycle_state in (
            lc.STATE_HANDED,
            lc.STATE_IN_TRANSIT,
            lc.STATE_OUT_FOR_DELIVERY,
            lc.STATE_RETURNED,
            lc.STATE_FAILED,
            lc.STATE_REFUSED,
        ):
            if delivered <= 0:
                sale_line.write({"product_uom_qty": new_qty})
                return True
        return False

    @api.model
    def handle_fulfillment_reversal(self, order, reversed_ids):
        shipment = self.for_order(order, create=False)
        if not shipment or not self._use_transit_flow(order=order):
            return {"mode": "legacy"}
        if shipment.customer_delivered:
            # Do not call return_transit_to_stock. Post-delivery reversal is
            # out of scope for the outbound shipment.
            return {"mode": "customer_return_required", "shipment_id": shipment.id}
        if shipment.lifecycle_state in (lc.STATE_HANDED, lc.STATE_IN_TRANSIT, lc.STATE_OUT_FOR_DELIVERY):
            shipment.return_transit_to_stock()
            return {"mode": "transit_returned", "shipment_id": shipment.id}
        return {"mode": "noop", "shipment_id": shipment.id}

    @api.model
    def _legacy_stock_delivery_sync_enabled(self):
        """Mirror already-recorded customer delivery into shipment state (no new stock moves)."""
        return (
            self.env["ir.config_parameter"].sudo().get_param(
                "izone_shipping_workflow.legacy_stock_delivery_sync", "True"
            )
            == "True"
        )

    @api.model
    def _stock_evidence_direct_customer_delivery(self, order):
        """Done pickings/moves show product reached the customer (not transit-only)."""
        if not order:
            return False
        done_customer = order.picking_ids.filtered(
            lambda p: p.state == "done" and p.location_dest_id.usage == "customer"
        )
        if not done_customer:
            return False
        open_out = order.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
        )
        if open_out:
            return False
        lines = order.order_line.filtered(
            lambda l: not l.display_type and l.product_id.is_storable
        )
        if not lines:
            return bool(done_customer)
        return all((line.qty_delivered or 0.0) > 0.0 for line in lines)

    @api.model
    def sync_recorded_customer_delivery_from_stock(self, order, source="stock_evidence"):
        """Record customer_delivered when stock already proves delivery (legacy direct OUT).

        Does not validate pickings, fabricate events, or invoice by itself.
        """
        if not order or not self._use_transit_flow(order=order):
            return self.env["izone.shipment"]
        if not self._legacy_stock_delivery_sync_enabled():
            return self.env["izone.shipment"]
        if not self._stock_evidence_direct_customer_delivery(order):
            return self.env["izone.shipment"]
        shipment = self.for_order(order, create=False) or self.for_order(order)
        if shipment.customer_delivered:
            return shipment
        # Handover without a customer leg: stock may still be in transit only.
        if shipment.handover_picking_ids.filtered(lambda p: p.state == "done"):
            if not order.picking_ids.filtered(
                lambda p: p.state == "done" and p.location_dest_id.usage == "customer"
            ):
                return shipment
        shipment.write(
            {
                "customer_delivered": True,
                "lifecycle_state": lc.STATE_DELIVERED,
            }
        )
        _logger.info(
            "Recorded customer delivery from stock evidence for %s (source=%s)",
            order.name,
            source,
        )
        shipment._notify_invoice_on_customer_delivery()
        return shipment

    def _notify_invoice_on_customer_delivery(self):
        """Ask the Shopify connector to invoice COD orders on real delivery.

        The shipping module does not depend on the connector. Missing connector
        or an invoice error must not undo the customer stock move.
        """
        self.ensure_one()
        if not self.customer_delivered:
            return False
        order = self.sale_order_id
        store = order.shopify_instance_id if "shopify_instance_id" in order._fields else False
        if not store:
            return False
        try:
            from odoo.addons.custom_odoo_shopify_connector.services.order_import_service import (
                OrderImportService,
            )
            from odoo.addons.custom_odoo_shopify_connector.services.refund_sync_service import (
                RefundSyncService,
            )
        except ImportError:
            _logger.info(
                "Shopify connector unavailable; skip delivery invoice for %s",
                order.display_name,
            )
            return False
        try:
            invoiced = OrderImportService(self.env).trigger_invoice_on_delivery(order, store)
        except Exception:
            _logger.exception(
                "Invoice-on-customer-delivery failed for %s", order.display_name
            )
            return False
        try:
            RefundSyncService(self.env).process_pending_refunds(store, order)
        except Exception:
            _logger.exception(
                "Pending refund retry failed for %s", order.display_name
            )
        return invoiced

    def _notify_finance_if_needed(self):
        order = self.sale_order_id
        if hasattr(order, "_izone_evaluate_undelivered_shipping"):
            try:
                order._izone_evaluate_undelivered_shipping()
            except Exception:
                _logger.exception("Finance undelivered evaluation failed for %s", order.name)
