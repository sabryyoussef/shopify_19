"""Persist Shopify discount application/allocation metadata (Phase A).

Never applies Odoo Loyalty rewards.
"""

import json
import logging

from odoo import _

from .discount_flags import metadata_enabled
from .discount_normalizer import DiscountNormalizer

_logger = logging.getLogger(__name__)


class DiscountMetadataService:
    def __init__(self, env):
        self.env = env
        self.normalizer = DiscountNormalizer()

    def assert_no_loyalty_reward_lines(self, order):
        """Hard anti-double-discount guard after import/update."""
        if "reward_id" not in order.order_line._fields:
            return
        reward_lines = order.order_line.filtered(lambda l: bool(l.reward_id))
        if reward_lines:
            _logger.error(
                "Shopify discount import produced loyalty reward lines on %s — forbidden",
                order.name,
            )
            raise ValueError(
                "Double-discount protection: Shopify import must not create "
                "Odoo Loyalty reward lines (order %s, lines %s)."
                % (order.name, reward_lines.ids)
            )

    def _resolve_currency(self, code):
        if not code:
            return False
        cur = self.env["res.currency"].with_context(active_test=False).search(
            [("name", "=", str(code).upper())], limit=1
        )
        return cur.id if cur else False

    def upsert_from_plan(self, order, plan, money_fields=True):
        """Write header discount fields + application/allocation rows from plan.

        When metadata flag is off, only optionally updates money-adjacent Char/Float
        header fields if money_fields and phase-A caller requests codes — but the
        standard caller gates this via metadata_enabled.
        """
        if not order:
            return
        header_vals = {}
        if money_fields:
            if plan.source_string():
                header_vals["shopify_discount_source"] = plan.source_string()
            elif "shopify_discount_source" in order._fields:
                header_vals["shopify_discount_source"] = False
            header_vals["shopify_total_discounts"] = plan.order_total_discounts
            header_vals["shopify_shipping_discount_amount"] = plan.shipping_discount_amount
            header_vals["shopify_discount_unallocated"] = plan.unallocated_discount
            if plan.codes_string():
                header_vals["shopify_discount_code_list"] = plan.codes_string()
            elif "shopify_discount_code_list" in order._fields:
                header_vals["shopify_discount_code_list"] = False
        if header_vals:
            order.write(header_vals)

        if not metadata_enabled(self.env):
            return

        App = self.env["shopify.discount.application"].sudo()
        Alloc = self.env["shopify.discount.allocation"].sudo()

        # Map shopify_line_item_id -> order line
        line_by_sid = {
            str(l.shopify_line_item_id): l
            for l in order.order_line
            if l.shopify_line_item_id and not l.display_type
        }

        keep_app_ids = []
        app_by_index = {}
        for app_plan in plan.applications:
            vals = {
                "order_id": order.id,
                "application_index": app_plan.application_index,
                "application_type": app_plan.application_type
                if app_plan.application_type
                in ("automatic", "discount_code", "manual", "script", "unknown")
                else "unknown",
                "target_type": app_plan.target_type or False,
                "target_selection": app_plan.target_selection or False,
                "allocation_method": app_plan.allocation_method or False,
                "value_type": app_plan.value_type or False,
                "value": app_plan.value,
                "code": app_plan.code or False,
                "title": app_plan.title or False,
                "description": app_plan.description or False,
                "shopify_raw": app_plan.raw or {},
            }
            existing = App.search(
                [
                    ("order_id", "=", order.id),
                    ("application_index", "=", app_plan.application_index),
                ],
                limit=1,
            )
            if existing:
                existing.write(vals)
                rec = existing
            else:
                rec = App.create(vals)
            keep_app_ids.append(rec.id)
            app_by_index[app_plan.application_index] = rec

        obsolete_apps = App.search(
            [("order_id", "=", order.id), ("id", "not in", keep_app_ids or [0])]
        )
        if obsolete_apps:
            obsolete_apps.unlink()

        keep_alloc_ids = []
        for alloc_plan in plan.allocations:
            app_rec = app_by_index.get(alloc_plan.application_index)
            line = line_by_sid.get(str(alloc_plan.shopify_line_item_id or ""))
            sid = alloc_plan.shopify_line_item_id or ""
            ship_key = alloc_plan.shipping_line_key or ""
            alloc_key = Alloc.build_allocation_key(
                alloc_plan.target_kind, sid, ship_key, alloc_plan.application_index
            )
            vals = {
                "order_id": order.id,
                "order_line_id": line.id if line else False,
                "application_id": app_rec.id if app_rec else False,
                "application_index": alloc_plan.application_index,
                "shopify_line_item_id": sid or False,
                "shipping_line_key": ship_key or False,
                "target_kind": alloc_plan.target_kind,
                "allocation_key": alloc_key,
                "amount": alloc_plan.amount,
                "amount_presentment": alloc_plan.amount_presentment
                if alloc_plan.amount_presentment is not None
                else 0.0,
                "currency_id": self._resolve_currency(alloc_plan.currency_code),
                "presentment_currency_id": self._resolve_currency(
                    alloc_plan.presentment_currency_code
                ),
                "shopify_raw": alloc_plan.raw or {},
                "active": True,
            }
            existing = Alloc.search(
                [("order_id", "=", order.id), ("allocation_key", "=", alloc_key)],
                limit=1,
            )
            if existing:
                existing.write(vals)
                rec = existing
            else:
                rec = Alloc.create(vals)
            keep_alloc_ids.append(rec.id)

        obsolete_allocs = Alloc.search(
            [("order_id", "=", order.id), ("id", "not in", keep_alloc_ids or [0])]
        )
        if obsolete_allocs:
            obsolete_allocs.unlink()

        self.assert_no_loyalty_reward_lines(order)
        _logger.info(
            "Shopify discount metadata upserted for %s apps=%s allocs=%s fallback=%s",
            order.name,
            len(keep_app_ids),
            len(keep_alloc_ids),
            plan.used_order_level_fallback,
        )

    def apply_from_payload(self, order, payload, money_fields=True):
        plan = self.normalizer.normalize(payload)
        self.upsert_from_plan(order, plan, money_fields=money_fields)
        return plan
