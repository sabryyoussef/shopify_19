# -*- coding: utf-8 -*-
"""Post-delivery returns.

Separate from izone.shipment. The outbound shipment stays Delivered.

Manual quantity exception: pass context izone_return_manual_exception and set
exception_reason. Normal pickup and receipt reject
qty_received > qty_picked > qty_requested.

Credit notes are posted per received delta. A posted Odoo credit note cannot
be increased later, so a later warehouse receipt creates another credit note
for the new quantity only. The Shopify refund id is stored once on this
document and on the first credit note. Later notes use a suffixed id so the
existing account.move.shopify_refund_id check still blocks a second webhook
credit. Shipping is credited once, and only when the refund payload carried
an explicit shipping amount.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError
from odoo.tools import float_compare, float_round

_logger = logging.getLogger(__name__)

RETURN_STATES = [
    ("requested", "Requested"),
    ("pickup_pending", "Pickup pending"),
    ("picked_up", "Picked up"),
    ("return_in_transit", "Return in transit"),
    ("partially_received", "Partially received"),
    ("warehouse_received", "Warehouse received"),
    ("completed", "Completed"),
    ("cancelled", "Cancelled"),
    ("exception", "Exception"),
]
OPEN_PICKUP = ("requested", "pickup_pending")
RECEIPT_STATES = ("picked_up", "return_in_transit", "partially_received", "warehouse_received")


class IzoneReturnOrder(models.Model):
    _name = "izone.return.order"
    _description = "Post-delivery Return"
    _order = "id desc"

    name = fields.Char(required=True, copy=False, default="New", index=True)
    sale_order_id = fields.Many2one("sale.order", required=True, index=True, ondelete="restrict")
    shopify_order_id = fields.Char(index=True)
    shopify_refund_id = fields.Char(index=True, copy=False)
    state = fields.Selection(RETURN_STATES, default="requested", required=True, index=True)
    carrier_reference = fields.Char(string="Carrier reference / return AWB")
    requested_at = fields.Datetime(default=fields.Datetime.now)
    picked_up_at = fields.Datetime()
    received_at = fields.Datetime()
    completed_at = fields.Datetime()
    credit_note_id = fields.Many2one("account.move", copy=False, readonly=True)
    credit_note_ids = fields.One2many("account.move", "izone_return_order_id")
    company_id = fields.Many2one("res.company", required=True, default=lambda self: self.env.company)
    warehouse_id = fields.Many2one("stock.warehouse")
    exception_reason = fields.Text()
    shipping_refund_amount = fields.Float(
        help="Credited once, and only when the Shopify refund payload included a shipping amount.",
    )
    shipping_credited = fields.Boolean(copy=False)
    line_ids = fields.One2many("izone.return.line", "return_order_id")
    event_ids = fields.One2many("izone.return.event", "return_order_id")
    picking_ids = fields.Many2many(
        "stock.picking",
        "izone_return_order_picking_rel",
        "return_order_id",
        "picking_id",
        string="Stock pickings",
        copy=False,
    )
    picking_count = fields.Integer(compute="_compute_counts")
    credit_note_count = fields.Integer(compute="_compute_counts")

    _shopify_refund_unique = models.Constraint(
        "unique(shopify_refund_id)",
        "This Shopify refund is already linked to a return.",
    )

    @api.depends("picking_ids", "credit_note_ids")
    def _compute_counts(self):
        for order in self:
            order.picking_count = len(order.picking_ids)
            order.credit_note_count = len(order.credit_note_ids)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get("name") or vals.get("name") == "New":
                vals["name"] = self.env["ir.sequence"].next_by_code("izone.return.order") or "RET"
        records = super().create(vals_list)
        records._check_requested_within_delivered()
        return records

    def write(self, vals):
        res = super().write(vals)
        if "line_ids" in vals or "state" in vals:
            self.filtered(lambda order: order.state != "cancelled")._check_requested_within_delivered()
        return res

    def _check_requested_within_delivered(self):
        """Active requested quantity cannot exceed what was delivered."""
        if self.env.context.get("izone_return_manual_exception"):
            missing = self.filtered(lambda order: not order.exception_reason)
            if missing:
                raise UserError(_("A manual return exception requires exception_reason."))
            return
        Line = self.env["izone.return.line"]
        rounding_default = 0.01
        for sale_line in self.mapped("line_ids.sale_order_line_id"):
            lines = Line.search(
                [
                    ("sale_order_line_id", "=", sale_line.id),
                    ("return_order_id.state", "!=", "cancelled"),
                ]
            )
            received = sum(lines.mapped("qty_received"))
            requested = sum(lines.mapped("qty_requested"))
            original = (sale_line.qty_delivered or 0.0) + received
            rounding = sale_line.product_uom_id.rounding or rounding_default
            if float_compare(requested, original, precision_rounding=rounding) > 0:
                raise UserError(
                    _(
                        "Return quantity %(requested)s for %(product)s exceeds delivered quantity %(delivered)s."
                    )
                    % {
                        "requested": requested,
                        "product": sale_line.product_id.display_name,
                        "delivered": original,
                    }
                )

    @api.model
    def _return_transit_location(self, warehouse):
        """Dedicated internal location under the warehouse. Not Courier/Transit.

        The shared XML location stays company-neutral. The operational location
        is created under the warehouse view so its name is WH/Return Transit
        and stock moves do not have to change that record's company.
        """
        if not warehouse:
            return self.env["stock.location"]
        location = self.env["stock.location"].search(
            [
                ("name", "=", "Return Transit"),
                ("usage", "=", "internal"),
                ("location_id", "=", warehouse.view_location_id.id),
                ("company_id", "in", (False, warehouse.company_id.id)),
            ],
            limit=1,
        )
        if location:
            return location
        return self.env["stock.location"].create(
            {
                "name": "Return Transit",
                "usage": "internal",
                "location_id": warehouse.view_location_id.id,
                "company_id": warehouse.company_id.id,
            }
        )

    @api.model
    def _return_damaged_location(self, warehouse):
        """Internal damaged bin under WH/Returns. Not a child of WH/Stock."""
        if not warehouse or not warehouse.view_location_id:
            return self.env["stock.location"]
        parent_name = "%s/Returns" % warehouse.view_location_id.name
        parent = self.env["stock.location"].search(
            [
                ("name", "in", ("Returns", parent_name)),
                ("usage", "=", "view"),
                ("location_id", "=", warehouse.view_location_id.id),
                ("company_id", "in", (False, warehouse.company_id.id)),
            ],
            limit=1,
        )
        if parent and parent.name != parent_name:
            parent.name = parent_name
        if not parent:
            parent = self.env["stock.location"].create(
                {
                    "name": parent_name,
                    "usage": "view",
                    "location_id": warehouse.view_location_id.id,
                    "company_id": warehouse.company_id.id,
                }
            )
        damaged = self.env["stock.location"].search(
            [
                ("name", "=", "Damaged"),
                ("usage", "=", "internal"),
                ("location_id", "=", parent.id),
                ("company_id", "in", (False, warehouse.company_id.id)),
            ],
            limit=1,
        )
        if not damaged:
            damaged = self.env["stock.location"].create(
                {
                    "name": "Damaged",
                    "usage": "internal",
                    "location_id": parent.id,
                    "company_id": warehouse.company_id.id,
                }
            )
        stock_path = warehouse.lot_stock_id.parent_path or ""
        damaged_path = damaged.parent_path or ""
        if stock_path and damaged_path.startswith(stock_path):
            raise UserError(_("Damaged returns location must stay outside sellable stock."))
        return damaged

    @api.model
    def _ensure_return_disposition_locations(self):
        """Create WH/Returns and WH/Returns/Damaged for each warehouse. Idempotent."""
        for warehouse in self.env["stock.warehouse"].search([]):
            self._return_transit_location(warehouse)
            self._return_damaged_location(warehouse)
        return True

    @api.model
    def create_from_shopify_refund(self, order, refund_payload):
        """Record a delivered-order refund as a return request. No stock, no credit note."""
        refund_payload = refund_payload or {}
        refund_id = str(refund_payload.get("id") or "") or False
        if refund_id:
            existing = self.search([("shopify_refund_id", "=", refund_id)], limit=1)
            if existing:
                return existing
        shipping = float(
            (refund_payload.get("shipping") or {}).get("amount")
            or refund_payload.get("shipping_amount")
            or 0.0
        )
        commands = []
        unmapped = False
        for item in refund_payload.get("refund_line_items") or []:
            qty = float(item.get("quantity") or 0.0)
            if qty <= 0:
                continue
            line_item_id = str(item.get("line_item_id") or "")
            sale_line = order.order_line.filtered(
                lambda line: not line.display_type
                and str(getattr(line, "shopify_line_item_id", "") or "") == line_item_id
            )[:1]
            if not sale_line and line_item_id:
                sale_line = order.order_line.filtered(
                    lambda line: not line.display_type and str(line.id) == line_item_id
                )[:1]
            if not sale_line or sale_line.is_delivery:
                unmapped = True
                continue
            subtotal = float(item.get("subtotal") or 0.0)
            unit_price = (subtotal / qty) if subtotal and qty else sale_line.price_unit
            commands.append(
                (
                    0,
                    0,
                    {
                        "product_id": sale_line.product_id.id,
                        "sale_order_line_id": sale_line.id,
                        "shopify_line_item_id": line_item_id,
                        "shopify_refund_line_id": str(item.get("id") or "") or False,
                        "qty_requested": qty,
                        "unit_price": unit_price,
                        "refund_amount": subtotal or (unit_price * qty),
                        "restock_disposition": item.get("restock_type") or False,
                    },
                )
            )
        vals = {
            "sale_order_id": order.id,
            "shopify_order_id": getattr(order, "shopify_order_id", False) or False,
            "shopify_refund_id": refund_id,
            "state": "requested",
            "requested_at": fields.Datetime.now(),
            "company_id": order.company_id.id,
            "warehouse_id": order.warehouse_id.id,
            "shipping_refund_amount": shipping if shipping > 0 else 0.0,
            "carrier_reference": refund_payload.get("tracking_number")
            or refund_payload.get("tracking_ref")
            or False,
            "line_ids": commands,
        }
        if unmapped or not commands:
            vals["state"] = "exception"
            vals["exception_reason"] = _(
                "Post-delivery refund could not be mapped to delivered product lines."
            )
        return self.create(vals)

    @api.model
    def apply_return_event(self, return_order, event_type, event_key, quantities=None, carrier_reference=None):
        """Idempotent return-leg event. Duplicate event_key is a no-op.

        event_type is one of return_pickup, return_in_transit, return_received.
        These words are not outbound shipment statuses.
        """
        if not return_order or not event_key:
            raise UserError(_("A return event needs a return order and an event key."))
        if event_type not in ("return_pickup", "return_in_transit", "return_received"):
            raise UserError(_("Unknown return-leg event %s.") % event_type)
        existing = self.env["izone.return.event"].search([("event_key", "=", event_key)], limit=1)
        if existing:
            if existing.state != "duplicate":
                existing.write(
                    {
                        "state": "duplicate",
                        "result_message": "Duplicate return event ignored.",
                    }
                )
            return existing
        event = self.env["izone.return.event"].create(
            {
                "name": event_key,
                "event_key": event_key,
                "event_type": event_type,
                "return_order_id": return_order.id,
                "sale_order_id": return_order.sale_order_id.id,
            }
        )
        if carrier_reference and not return_order.carrier_reference:
            return_order.carrier_reference = carrier_reference
        if event_type == "return_pickup":
            return_order.action_confirm_pickup()
        elif event_type == "return_in_transit":
            if return_order.state in OPEN_PICKUP:
                return_order.action_confirm_pickup()
            if return_order.state == "picked_up":
                return_order.state = "return_in_transit"
        elif event_type == "return_received":
            return_order.action_confirm_receipt(quantities)
        event.write({"state": "processed", "processed_at": fields.Datetime.now()})
        return event

    def action_confirm_pickup(self):
        """Move qty_picked from Customers to Return Transit. Idempotent."""
        for order in self:
            if order.state == "cancelled":
                raise UserError(_("Cancelled return %s cannot be picked up.") % order.name)
            if order.state not in OPEN_PICKUP:
                continue
            if not order.line_ids:
                raise UserError(_("Return %s has no lines to pick up.") % order.name)
            warehouse = order.warehouse_id or order.sale_order_id.warehouse_id
            transit = order._return_transit_location(warehouse)
            customer = self.env.ref("stock.stock_location_customers")
            if not warehouse or not transit:
                raise UserError(_("Return transit location is not configured."))
            moves = []
            for line in order.line_ids:
                qty = line.qty_picked or line.qty_requested
                order._check_qty_bounds(line, picked=qty, received=line.qty_received)
                line.qty_picked = qty
                if qty <= 0:
                    continue
                moves.append(
                    (
                        0,
                        0,
                        order._move_vals(line, qty, customer, transit, link_sale_line=False),
                    )
                )
            if not moves:
                raise UserError(_("Nothing to pick up on %s.") % order.name)
            picking = order._create_picking(
                warehouse.in_type_id,
                customer,
                transit,
                moves,
                {"izone_return_pickup": True},
            )
            order._validate_picking(picking)
            order.write(
                {
                    "picking_ids": [(4, picking.id)],
                    "state": "picked_up",
                    "picked_up_at": fields.Datetime.now(),
                }
            )
        return True

    def action_confirm_receipt(self, quantities=None, damaged_quantities=None):
        """Move newly confirmed quantities out of Return Transit.

        A plain number is an absolute Good / Restock total and keeps the damaged
        total already received. A dict ``{"good": x, "damaged": y}`` or
        ``damaged_quantities`` sets both absolute totals. Repeating the same
        totals does not create another move. Unconfirmed quantity stays in
        Return Transit. Damaged quantity never enters WH/Stock.
        """
        quantities = quantities or {}
        damaged_quantities = damaged_quantities or {}
        for order in self:
            if order.state == "cancelled":
                raise UserError(_("Cancelled return %s cannot be received.") % order.name)
            if order.state in OPEN_PICKUP or order.state == "exception":
                raise UserError(_("Pick up %s before receiving it.") % order.name)
            warehouse = order.warehouse_id or order.sale_order_id.warehouse_id
            transit = order._return_transit_location(warehouse)
            stock = warehouse.lot_stock_id
            damaged_location = order._return_damaged_location(warehouse)
            if not damaged_location:
                raise UserError(_("Damaged returns location is not configured."))
            good_moves = []
            damaged_moves = []
            targets = {}
            for line in order.line_ids:
                good_target, damaged_target = order._receipt_split_targets(
                    line, quantities, damaged_quantities
                )
                rounding = line.product_id.uom_id.rounding or 0.01
                if float_compare(good_target, 0.0, precision_rounding=rounding) < 0 or float_compare(
                    damaged_target, 0.0, precision_rounding=rounding
                ) < 0:
                    raise UserError(_("Received quantities cannot be negative."))
                total = good_target + damaged_target
                if float_compare(total, line.qty_requested or 0.0, precision_rounding=rounding) > 0:
                    raise UserError(_("Received quantity cannot exceed requested quantity."))
                order._check_qty_bounds(line, picked=line.qty_picked, received=total)
                done_good = order._done_receipt_qty(line, damaged=False)
                done_damaged = order._done_receipt_qty(line, damaged=True)
                if float_compare(good_target, done_good, precision_rounding=rounding) < 0 or float_compare(
                    damaged_target, done_damaged, precision_rounding=rounding
                ) < 0:
                    raise UserError(_("Received quantity cannot be reduced."))
                targets[line] = (good_target, damaged_target)
                good_delta = good_target - done_good
                damaged_delta = damaged_target - done_damaged
                if float_compare(good_delta, 0.0, precision_rounding=rounding) > 0:
                    good_moves.append(
                        (
                            0,
                            0,
                            order._move_vals(line, good_delta, transit, stock, link_sale_line=True),
                        )
                    )
                if float_compare(damaged_delta, 0.0, precision_rounding=rounding) > 0:
                    damaged_moves.append(
                        (
                            0,
                            0,
                            order._move_vals(
                                line,
                                damaged_delta,
                                transit,
                                damaged_location,
                                link_sale_line=True,
                                damaged=True,
                            ),
                        )
                    )
            picking_type = warehouse.int_type_id or warehouse.in_type_id
            new_pickings = self.env["stock.picking"]
            if good_moves:
                new_pickings |= order._validate_picking(
                    order._create_picking(
                        picking_type,
                        transit,
                        stock,
                        good_moves,
                        {"izone_return_receipt": True},
                    )
                )
            if damaged_moves:
                new_pickings |= order._validate_picking(
                    order._create_picking(
                        picking_type,
                        transit,
                        damaged_location,
                        damaged_moves,
                        {"izone_return_receipt": True, "izone_return_damaged": True},
                    )
                )
            if new_pickings:
                order.write({"picking_ids": [(4, picking.id) for picking in new_pickings]})
            for line in targets:
                good_done = order._done_receipt_qty(line, damaged=False)
                damaged_done = order._done_receipt_qty(line, damaged=True)
                line.write(
                    {
                        "qty_received_good": good_done,
                        "qty_received_damaged": damaged_done,
                        "qty_received": good_done + damaged_done,
                    }
                )
            order._refresh_after_receipt()
        return True

    def action_cancel(self):
        for order in self:
            if order.state == "cancelled":
                continue
            if order.state in OPEN_PICKUP and not order.picking_ids.filtered(
                lambda picking: picking.state == "done"
            ):
                order.state = "cancelled"
                continue
            order.write(
                {
                    "state": "exception",
                    "exception_reason": order.exception_reason
                    or _("Cannot cancel after pickup. Stock is in Return Transit."),
                }
            )
        return True

    def action_view_pickings(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Return pickings"),
            "res_model": "stock.picking",
            "view_mode": "list,form",
            "domain": [("id", "in", self.picking_ids.ids)],
        }

    def action_view_credit_notes(self):
        self.ensure_one()
        return {
            "type": "ir.actions.act_window",
            "name": _("Credit notes"),
            "res_model": "account.move",
            "view_mode": "list,form",
            "domain": [("id", "in", self.credit_note_ids.ids)],
        }

    @api.model
    def _credit_ready_returns(self, sale_order):
        if not sale_order:
            return self.env["account.move"]
        returns = self.search(
            [
                ("sale_order_id", "=", sale_order.id),
                ("state", "in", ("partially_received", "warehouse_received", "completed")),
            ]
        )
        credits = self.env["account.move"]
        for ret in returns:
            credits |= ret._credit_received_delta()
        return credits

    def _receipt_split_targets(self, line, quantities, damaged_quantities):
        """Absolute good and damaged totals for one line."""
        raw = None
        if line.id in quantities:
            raw = quantities[line.id]
        elif line.product_id.id in quantities:
            raw = quantities[line.product_id.id]
        damaged_raw = None
        if line.id in damaged_quantities:
            damaged_raw = damaged_quantities[line.id]
        elif line.product_id.id in damaged_quantities:
            damaged_raw = damaged_quantities[line.product_id.id]
        if isinstance(raw, dict):
            good = float(raw.get("good", raw.get("qty_received_good", 0)) or 0.0)
            damaged = float(raw.get("damaged", raw.get("qty_received_damaged", 0)) or 0.0)
            if damaged_raw is not None:
                damaged = float(damaged_raw or 0.0)
            return good, damaged
        if raw is not None:
            damaged = (
                float(damaged_raw or 0.0)
                if damaged_raw is not None
                else self._done_receipt_qty(line, damaged=True)
            )
            return float(raw or 0.0), damaged
        if damaged_raw is not None:
            return self._done_receipt_qty(line, damaged=False), float(damaged_raw or 0.0)
        good = float(line.qty_received_good or 0.0)
        damaged = float(line.qty_received_damaged or 0.0)
        if not good and not damaged and float_compare(
            line.qty_received or 0.0,
            self._done_receipt_qty(line),
            precision_rounding=line.product_id.uom_id.rounding or 0.01,
        ) > 0:
            return float(line.qty_received or 0.0), 0.0
        return good, damaged

    def _done_receipt_qty(self, line, damaged=None):
        moves = self.picking_ids.move_ids.filtered(
            lambda move: move.state == "done"
            and move.izone_post_delivery_receipt
            and move.product_id == line.product_id
            and (not line.sale_order_line_id or move.sale_line_id == line.sale_order_line_id)
        )
        if damaged is True:
            moves = moves.filtered("izone_return_damaged")
        elif damaged is False:
            moves = moves.filtered(lambda move: not move.izone_return_damaged)
        return sum(moves.mapped("quantity"))

    def _check_qty_bounds(self, line, picked, received):
        if self.env.context.get("izone_return_manual_exception"):
            if not self.exception_reason:
                raise UserError(_("A manual return exception requires exception_reason."))
            return
        rounding = line.product_id.uom_id.rounding or 0.01
        if float_compare(picked, line.qty_requested, precision_rounding=rounding) > 0:
            raise UserError(_("Picked quantity cannot exceed requested quantity."))
        if float_compare(received, picked, precision_rounding=rounding) > 0:
            raise UserError(_("Received quantity cannot exceed picked quantity."))

    def _move_vals(self, line, qty, source, dest, link_sale_line, damaged=False):
        vals = {
            "product_id": line.product_id.id,
            "product_uom_qty": qty,
            "product_uom": line.product_id.uom_id.id,
            "location_id": source.id,
            "location_dest_id": dest.id,
        }
        if link_sale_line and line.sale_order_line_id:
            vals["sale_line_id"] = line.sale_order_line_id.id
            vals["izone_post_delivery_receipt"] = True
        if damaged:
            vals["izone_return_damaged"] = True
        return vals

    def _create_picking(self, picking_type, source, dest, moves, extra):
        vals = {
            "picking_type_id": picking_type.id,
            "location_id": source.id,
            "location_dest_id": dest.id,
            "origin": self.name,
            "partner_id": self.sale_order_id.partner_id.id,
            "move_ids": moves,
        }
        vals.update(extra)
        return self.env["stock.picking"].create(vals)

    def _validate_picking(self, picking):
        picking.action_confirm()
        for move in picking.move_ids:
            move.quantity = move.product_uom_qty
            if "picked" in move._fields:
                move.picked = True
        ctx = {"skip_sms": True}
        result = picking.with_context(**ctx).button_validate()
        if isinstance(result, dict) and result.get("res_model") == "stock.backorder.confirmation":
            wctx = dict(result.get("context") or {})
            wctx.update(ctx)
            wizard = self.env["stock.backorder.confirmation"].with_context(**wctx).create(
                {"pick_ids": [(6, 0, picking.ids)]}
            )
            result = wizard.process_cancel_backorder()
        elif isinstance(result, dict) and result.get("res_model"):
            raise UserError(
                _("Return picking %s needs manual handling (%s).") % (picking.name, result.get("res_model"))
            )
        picking.invalidate_recordset(["state"])
        if picking.state != "done":
            raise UserError(_("Return picking %s was not validated (state %s).") % (picking.name, picking.state))
        return picking

    def _refresh_after_receipt(self):
        self.ensure_one()
        lines = self.line_ids
        rounding = 0.01
        any_received = any(
            float_compare(line.qty_received, 0.0, precision_rounding=rounding) > 0 for line in lines
        )
        all_received = bool(lines) and all(
            float_compare(line.qty_received, line.qty_requested, precision_rounding=line.product_id.uom_id.rounding or rounding)
            >= 0
            for line in lines
        )
        if all_received:
            self.state = "warehouse_received"
        elif any_received:
            self.state = "partially_received"
        if any_received and not self.received_at:
            self.received_at = fields.Datetime.now()
        self._credit_received_delta()
        if self.state == "warehouse_received" and all(
            float_compare(line.qty_credited, line.qty_received, precision_rounding=line.product_id.uom_id.rounding or rounding)
            >= 0
            for line in lines
        ):
            self.write({"state": "completed", "completed_at": fields.Datetime.now()})

    def _credit_received_delta(self):
        """Post a credit note for qty_received - qty_credited. No-op when nothing new was received."""
        credits = self.env["account.move"]
        for order in self:
            deltas = []
            for line in order.line_ids:
                delta = line.qty_received - line.qty_credited
                if float_compare(delta, 0.0, precision_rounding=line.product_id.uom_id.rounding or 0.01) > 0:
                    deltas.append((line, delta))
            include_shipping = (
                order.shipping_refund_amount > 0 and not order.shipping_credited and (deltas or order.line_ids)
            )
            if not deltas and not (include_shipping and any(line.qty_received > 0 for line in order.line_ids)):
                continue
            if not deltas:
                continue
            invoice = order._posted_invoice()
            if not invoice:
                _logger.info("Return %s is waiting for a posted invoice before credit.", order.name)
                continue
            credit = order._post_delta_credit(invoice, deltas, include_shipping)
            if credit:
                credits |= credit
        return credits

    def _posted_invoice(self):
        self.ensure_one()
        return self.env["account.move"].search(
            [
                ("move_type", "=", "out_invoice"),
                ("state", "=", "posted"),
                ("invoice_origin", "=", self.sale_order_id.name),
            ],
            limit=1,
        )

    def _post_delta_credit(self, invoice, deltas, include_shipping):
        self.ensure_one()
        commands = []
        for line, qty in deltas:
            inv_line = invoice.invoice_line_ids.filtered(
                lambda inv, product=line.product_id: inv.product_id == product
            )[:1]
            taxes = inv_line.tax_ids if inv_line else line.sale_order_line_id.tax_ids
            commands.append(
                (
                    0,
                    0,
                    {
                        "product_id": line.product_id.id,
                        "name": line.sale_order_line_id.name or line.product_id.display_name,
                        "quantity": qty,
                        "price_unit": float_round(line.unit_price or line.sale_order_line_id.price_unit, 2),
                        "tax_ids": [(6, 0, taxes.ids)],
                    },
                )
            )
        if include_shipping:
            ship_line = self.sale_order_id.order_line.filtered(lambda line: line.is_delivery)[:1]
            ship_vals = {
                "name": _("Shipping refund"),
                "quantity": 1,
                "price_unit": float_round(self.shipping_refund_amount, 2),
            }
            if ship_line:
                ship_vals["product_id"] = ship_line.product_id.id
                ship_vals["name"] = ship_line.name
                inv_ship = invoice.invoice_line_ids.filtered(
                    lambda inv, ship=ship_line: inv.product_id == ship.product_id
                )[:1]
                if inv_ship:
                    ship_vals["tax_ids"] = [(6, 0, inv_ship.tax_ids.ids)]
            commands.append((0, 0, ship_vals))
        refund_id = self.shopify_refund_id or ""
        move_model = self.env["account.move"]
        refund_key = False
        if refund_id and "shopify_refund_id" in move_model._fields:
            taken = move_model.search_count([("shopify_refund_id", "=", refund_id)])
            refund_key = refund_id if not taken else "%s#delta-%s" % (refund_id, taken + 1)
        vals = {
            "move_type": "out_refund",
            "partner_id": invoice.partner_id.id,
            "journal_id": invoice.journal_id.id,
            "invoice_origin": self.sale_order_id.name,
            "ref": _("Return %s") % self.name,
            "reversed_entry_id": invoice.id,
            "izone_return_order_id": self.id,
            "invoice_line_ids": commands,
        }
        if refund_key:
            vals["shopify_refund_id"] = refund_key
        credit = move_model.create(vals)
        credit.action_post()
        for line, qty in deltas:
            line.qty_credited += qty
        if include_shipping:
            self.shipping_credited = True
        if not self.credit_note_id:
            self.credit_note_id = credit.id
        return credit


class IzoneReturnLine(models.Model):
    _name = "izone.return.line"
    _description = "Post-delivery Return Line"

    return_order_id = fields.Many2one("izone.return.order", required=True, ondelete="cascade", index=True)
    product_id = fields.Many2one("product.product", required=True)
    sale_order_line_id = fields.Many2one("sale.order.line", index=True)
    shopify_line_item_id = fields.Char(index=True)
    qty_requested = fields.Float(required=True)
    qty_picked = fields.Float()
    qty_received = fields.Float(
        help="Confirmed received total: good plus damaged. This is the credited quantity.",
    )
    qty_received_good = fields.Float(string="Good / Restock")
    qty_received_damaged = fields.Float(string="Damaged / Do Not Restock")
    qty_credited = fields.Float()
    unit_price = fields.Float()
    refund_amount = fields.Float()
    restock_disposition = fields.Char(
        help="Shopify restock_type stored for audit. It does not create a stock move.",
    )

    def write(self, vals):
        res = super().write(vals)
        if any(
            key in vals
            for key in ("qty_requested", "qty_picked", "qty_received", "qty_received_good", "qty_received_damaged")
        ):
            for line in self:
                if line.return_order_id.state == "cancelled":
                    continue
                split = (line.qty_received_good or 0.0) + (line.qty_received_damaged or 0.0)
                received = max(line.qty_received or 0.0, split)
                line.return_order_id._check_qty_bounds(
                    line,
                    picked=line.qty_picked or 0.0,
                    received=received,
                )
        return res


class IzoneReturnEvent(models.Model):
    _name = "izone.return.event"
    _description = "Post-delivery Return Event"
    _order = "id desc"

    name = fields.Char(required=True)
    event_key = fields.Char(required=True, index=True)
    event_type = fields.Selection(
        [
            ("return_pickup", "Return pickup"),
            ("return_in_transit", "Return in transit"),
            ("return_received", "Return received"),
        ],
        required=True,
        index=True,
    )
    return_order_id = fields.Many2one(
        "izone.return.order",
        required=False,
        ondelete="cascade",
        index=True,
        help="Empty when a carrier event is stored unmatched and must not move stock.",
    )
    sale_order_id = fields.Many2one("sale.order", index=True)
    state = fields.Selection(
        [
            ("received", "Received"),
            ("processed", "Processed"),
            ("duplicate", "Duplicate"),
        ],
        default="received",
        required=True,
    )
    result_message = fields.Char()
    processed_at = fields.Datetime()

    _event_key_uniq = models.Constraint(
        "unique(event_key)",
        "Duplicate post-delivery return event.",
    )
