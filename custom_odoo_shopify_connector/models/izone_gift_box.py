# -*- coding: utf-8 -*-
"""Gift box component stock deduction (Requirement 2).

Standard Odoo would model this as a kit (phantom BoM) with ``mrp`` +
``sale_mrp``. ``mrp`` is NOT installed on the production database (module
list snapshot 2026-09-13), and installing it is a separate business decision.
This file therefore implements a minimal, self-contained component mechanism:

- The Gift Box stays one sellable product (Shopify still sees one product,
  the sale order line stays the Gift Box). It must NOT track inventory.
- When a delivery move of the Gift Box is validated (internal -> customer),
  component moves for ``qty_per_box * boxes`` are created and validated from
  the same source location. A return (customer -> internal) of the Gift Box
  puts the components back. Cancelling before delivery consumes nothing.
- Each origin move is processed once (``shopify.gift.box.consumption`` with a
  unique key), so re-validation / reruns never double-deduct.
- If ``mrp`` is later installed and the product gets a phantom BoM, this
  mechanism steps aside for that product (mrp explodes the kit itself).
- Shopify stock export for a Gift Box = number of complete boxes buildable
  from component availability.
"""
import logging

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError

from ..services import izone_finance_core as core

_logger = logging.getLogger(__name__)


def _has_phantom_bom(env, product):
    if "mrp.bom" not in env:
        return False
    try:
        boms = env["mrp.bom"].sudo()._bom_find(product, bom_type="phantom")
        return bool(boms.get(product))
    except Exception:  # pragma: no cover - defensive against API changes
        _logger.exception("Phantom BoM lookup failed for %s", product.display_name)
        return False


class ProductTemplate(models.Model):
    _inherit = "product.template"

    izone_is_gift_box = fields.Boolean(
        string="Gift Box (component deduction)",
        help="Selling this product deducts the configured component quantities "
        "at delivery. The gift box itself must not track inventory.",
    )
    izone_gift_box_component_ids = fields.One2many(
        "shopify.gift.box.component", "gift_box_tmpl_id", string="Gift Box Components"
    )

    @api.constrains("izone_is_gift_box", "is_storable")
    def _check_izone_gift_box_not_storable(self):
        for tmpl in self:
            if tmpl.izone_is_gift_box and tmpl.is_storable:
                raise ValidationError(
                    _(
                        "Gift box '%s' must not track inventory: its stock is derived from "
                        "its components (otherwise stock would be deducted twice)."
                    )
                    % tmpl.display_name
                )

    def _izone_gift_box_components(self, product=None):
        """[(component_product, qty_per_box)] or [] if not an active gift box."""
        self.ensure_one()
        if not self.izone_is_gift_box:
            return []
        if product and _has_phantom_bom(self.env, product):
            return []
        return [(c.component_product_id, c.quantity) for c in self.izone_gift_box_component_ids]


class ShopifyGiftBoxComponent(models.Model):
    _name = "shopify.gift.box.component"
    _description = "Gift Box Component"
    _order = "gift_box_tmpl_id, id"

    gift_box_tmpl_id = fields.Many2one(
        "product.template", string="Gift Box", required=True, ondelete="cascade", index=True
    )
    component_product_id = fields.Many2one(
        "product.product", string="Component", required=True, ondelete="restrict", index=True
    )
    quantity = fields.Float(string="Quantity per Box", required=True, default=1.0, digits="Product Unit")
    uom_id = fields.Many2one(related="component_product_id.uom_id", string="Unit")

    _quantity_positive = models.Constraint(
        "CHECK(quantity > 0)", "Component quantity per box must be positive."
    )
    _component_uniq = models.Constraint(
        "unique(gift_box_tmpl_id, component_product_id)",
        "A component can only be listed once per gift box.",
    )

    @api.constrains("gift_box_tmpl_id", "component_product_id")
    def _check_component(self):
        for line in self:
            if line.component_product_id.product_tmpl_id == line.gift_box_tmpl_id:
                raise ValidationError(_("A gift box cannot contain itself."))
            if line.component_product_id.product_tmpl_id.izone_is_gift_box:
                raise ValidationError(_("Nested gift boxes are not supported."))
            if not line.component_product_id.is_storable:
                raise ValidationError(
                    _("Component '%s' must track inventory.") % line.component_product_id.display_name
                )


class ShopifyGiftBoxConsumption(models.Model):
    _name = "shopify.gift.box.consumption"
    _description = "Gift Box Component Consumption Log"
    _order = "id desc"

    idempotency_key = fields.Char(required=True, index=True, readonly=True)
    origin_move_id = fields.Many2one("stock.move", required=True, index=True, ondelete="cascade")
    picking_id = fields.Many2one(related="origin_move_id.picking_id", store=True)
    sale_line_id = fields.Many2one("sale.order.line", index="btree_not_null", readonly=True)
    direction = fields.Selection([("deliver", "Delivered"), ("return", "Returned")], required=True)
    box_qty = fields.Float()
    component_move_ids = fields.One2many("stock.move", "izone_gift_box_consumption_id")
    note = fields.Char()

    _idempotency_key_uniq = models.Constraint(
        "unique(idempotency_key)", "Gift box components were already processed for this move."
    )


class StockMove(models.Model):
    _inherit = "stock.move"

    izone_gift_box_consumption_id = fields.Many2one(
        "shopify.gift.box.consumption", index="btree_not_null", copy=False, readonly=True,
        string="Gift Box Consumption",
    )

    def _izone_gift_box_direction(self):
        self.ensure_one()
        src, dst = self.location_id.usage, self.location_dest_id.usage
        if src == "internal" and dst == "customer":
            return "deliver"
        if src == "customer" and dst == "internal":
            return "return"
        return False

    def _izone_gift_box_candidates(self):
        return self.filtered(
            lambda m: m.state not in ("done", "cancel")
            and not m.izone_gift_box_consumption_id
            and m.product_id.product_tmpl_id.izone_is_gift_box
            and m._izone_gift_box_direction()
        )

    def _izone_box_qty(self):
        self.ensure_one()
        return self.product_uom._compute_quantity(self.quantity, self.product_id.uom_id)

    def _izone_check_gift_box_availability(self):
        """Raise before validation when components are insufficient (policy block)."""
        required = {}
        for move in self:
            if move._izone_gift_box_direction() != "deliver":
                continue
            config = self.env["shopify.finance.config"]._get_for_company(move.company_id)
            if config and config.gift_box_insufficient_policy == "allow_negative":
                continue
            components = move.product_id.product_tmpl_id._izone_gift_box_components(move.product_id)
            if not components:
                continue
            reqs = core.component_requirements(
                move._izone_box_qty(), [(comp.id, qty) for comp, qty in components]
            )
            for comp_id, qty in reqs.items():
                key = (move.location_id.id, comp_id)
                required[key] = required.get(key, 0.0) + qty
        shortages = []
        for (location_id, comp_id), qty in required.items():
            comp = self.env["product.product"].browse(comp_id)
            available = comp.with_context(location=location_id).free_qty
            missing = core.check_component_availability({comp_id: qty}, {comp_id: available})
            if missing:
                shortages.append(
                    _("%(p)s: need %(n)s, available %(a)s")
                    % {"p": comp.display_name, "n": qty, "a": available}
                )
        if shortages:
            raise UserError(
                _("Insufficient gift box component stock:\n%s") % "\n".join(shortages)
            )

    def _action_done(self, cancel_backorder=False):
        candidates = self._izone_gift_box_candidates()
        if candidates:
            candidates._izone_check_gift_box_availability()
        moves = super()._action_done(cancel_backorder=cancel_backorder)
        done = (candidates & moves.exists()).filtered(lambda m: m.state == "done") if candidates else candidates
        if done:
            done._izone_process_gift_box_components()
        return moves

    def _izone_process_gift_box_components(self):
        Consumption = self.env["shopify.gift.box.consumption"].sudo()
        for move in self:
            direction = move._izone_gift_box_direction()
            components = move.product_id.product_tmpl_id._izone_gift_box_components(move.product_id)
            if not direction or not components:
                continue
            key = core.make_idempotency_key("giftbox", move.id, direction)
            if Consumption.search_count([("idempotency_key", "=", key)]):
                continue
            box_qty = move._izone_box_qty()
            reqs = core.component_requirements(box_qty, [(comp.id, qty) for comp, qty in components])
            consumption = Consumption.create(
                {
                    "idempotency_key": key,
                    "origin_move_id": move.id,
                    "direction": direction,
                    "box_qty": box_qty,
                    "sale_line_id": move.sale_line_id.id if "sale_line_id" in move._fields else False,
                }
            )
            vals_list = []
            for comp_id, qty in reqs.items():
                comp = self.env["product.product"].browse(comp_id)
                if comp.uom_id.is_zero(qty):
                    continue
                vals_list.append(
                    {
                        "product_id": comp.id,
                        "product_uom_qty": qty,
                        "product_uom": comp.uom_id.id,
                        "location_id": move.location_id.id,
                        "location_dest_id": move.location_dest_id.id,
                        "company_id": move.company_id.id,
                        "origin": move.origin or move.picking_id.name or move.reference,
                        "partner_id": move.partner_id.id or move.picking_id.partner_id.id or False,
                        "izone_gift_box_consumption_id": consumption.id,
                    }
                )
            if not vals_list:
                continue
            comp_moves = self.sudo().create(vals_list)
            comp_moves._action_confirm(merge=False)
            comp_moves._action_assign()
            for comp_move in comp_moves:
                comp_move.quantity = comp_move.product_uom_qty
                comp_move.picked = True
            comp_moves._action_done()
            if move.picking_id:
                move.picking_id.message_post(
                    body=_("Gift box %(box)s x%(qty)s: %(dir)s components %(comps)s.")
                    % {
                        "box": move.product_id.display_name,
                        "qty": box_qty,
                        "dir": _("deducted") if direction == "deliver" else _("returned"),
                        "comps": ", ".join(
                            "%s x%s" % (m.product_id.display_name, m.quantity) for m in comp_moves
                        ),
                    }
                )


class ShopifyStockService(models.AbstractModel):
    _inherit = "shopify.stock.service"

    @api.model
    def _compute_base_quantity(self, product, store, location=None):
        tmpl = product.product_tmpl_id
        components = tmpl._izone_gift_box_components(product) if tmpl.izone_is_gift_box else []
        if not components:
            return super()._compute_base_quantity(product, store, location=location)
        available = {
            comp.id: super(ShopifyStockService, self)._compute_base_quantity(comp, store, location=location)
            for comp, _qty in components
        }
        return core.kit_available_qty([(comp.id, qty) for comp, qty in components], available)

    @api.model
    def _izone_gift_boxes_for_components(self, products):
        if not products:
            return self.env["product.product"]
        lines = self.env["shopify.gift.box.component"].sudo().search(
            [("component_product_id", "in", products.ids), ("gift_box_tmpl_id.izone_is_gift_box", "=", True)]
        )
        return lines.mapped("gift_box_tmpl_id.product_variant_ids")

    @api.model
    def _get_products_for_export(self, export_from, products=None):
        result = super()._get_products_for_export(export_from, products=products)
        return result | self._izone_gift_boxes_for_components(result)

    @api.model
    def schedule_stock_export(self, products):
        if products and not self.env.context.get("shopify_skip_stock_export"):
            products = products | self._izone_gift_boxes_for_components(products.exists())
        return super().schedule_stock_export(products)


class ShopifyStockImportQueueLine(models.Model):
    _inherit = "shopify.stock.import.queue.line"

    def _process_line(self, auto_apply_inventory_adjustment=True):
        self.ensure_one()
        if self.product_id and self.product_id.product_tmpl_id.izone_is_gift_box:
            self.state = "skipped"
            self.message = _(
                "Skipped gift box %s: its stock is derived from components and is never "
                "imported from Shopify."
            ) % self.product_id.display_name
            return
        return super()._process_line(auto_apply_inventory_adjustment=auto_apply_inventory_adjustment)
