import logging

import psycopg2.errors

from odoo import _
from odoo.exceptions import ValidationError
from odoo.tools import float_round

from .discount_flags import codes_on_order_enabled, metadata_enabled, phase_a_enabled
from .discount_metadata_service import DiscountMetadataService
from .discount_normalizer import DiscountNormalizer
from .shopify_datetime import payload_created_at
from .partner_matching import email_match_value, normalize_eg_phone, phone_match_decision
from .shipping_amounts import shipping_amounts


class ShopifyOrderConcurrentImport(Exception):
    """WP1: a concurrent transaction committed this Shopify order (or its
    mapping) but the row is not visible in our snapshot. The current
    transaction must be rolled back and retried; nothing was created."""

_logger = logging.getLogger(__name__)


class OrderService:
    def __init__(self, env, import_service=None):
        self.env = env
        # import_service is optional and used for tax / additional helpers
        self.import_service = import_service
        self._discount_normalizer = DiscountNormalizer()
        self._discount_plan = None

    def _find_existing_order(self, payload, store):
        SaleOrder = self.env["sale.order"]
        shopify_order_id = payload.get("id")
        client_ref = "SHOPIFY-%s" % shopify_order_id if shopify_order_id else False

        if shopify_order_id:
            # WP1: scope by store first (uniqueness is per store), then fall
            # back to legacy orders imported without a store.
            sid = str(shopify_order_id)
            if store:
                existing = SaleOrder.search(
                    [("shopify_order_id", "=", sid), ("shopify_instance_id", "=", store.id)], limit=1
                )
                if existing:
                    return existing
            existing = SaleOrder.search(
                [("shopify_order_id", "=", sid), ("shopify_instance_id", "=", False)], limit=1
            )
            if existing:
                return existing

            mapping = (
                self.env["shopify.order.map"]
                .search(
                    [
                        ("store_id", "=", store.id if store else False),
                        ("shopify_order_id", "=", str(shopify_order_id)),
                    ],
                    limit=1,
                )
            )
            if mapping and mapping.odoo_order_id:
                return mapping.odoo_order_id

        if client_ref:
            ref_domain = [("client_order_ref", "=", client_ref)]
            if store:
                ref_domain.append(("shopify_instance_id", "in", [store.id, False]))
            existing = SaleOrder.search(ref_domain, limit=1)
            if existing:
                return existing

        return False

    # WP1 constraint names (Odoo 19: "<table>_<attribute name without leading _>")
    SO_UNIQUE_CONSTRAINT = "sale_order_shopify_order_store_uniq"
    MAP_UNIQUE_CONSTRAINT = "shopify_order_map_shopify_order_map_unique"

    def _lock_shopify_order(self, store, shopify_order_id):
        """Serialize concurrent imports of the same Shopify order (same store)
        for the rest of the current transaction."""
        if not shopify_order_id:
            return
        key = "shopify_order:%s:%s" % (store.id if store else 0, shopify_order_id)
        self.env.cr.execute("SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))", (key,))

    @staticmethod
    def _is_unique_violation(exc, constraint_name):
        if not isinstance(exc, psycopg2.errors.UniqueViolation):
            return False
        diag = getattr(exc, "diag", None)
        return bool(diag and diag.constraint_name == constraint_name)

    def _create_order_record(self, order_vals, payload, store):
        """Create the sale.order in a savepoint. If a concurrent transaction
        won the race (our unique index fired), return the existing order."""
        SaleOrder = self.env["sale.order"]
        try:
            with self.env.cr.savepoint():
                return SaleOrder.create(order_vals), True
        except psycopg2.errors.UniqueViolation as exc:
            if not self._is_unique_violation(exc, self.SO_UNIQUE_CONSTRAINT):
                raise
            existing = False
            for _attempt in range(2):
                self.env.invalidate_all()
                existing = self._find_existing_order(payload, store)
                if existing:
                    break
            if not existing:
                raise ShopifyOrderConcurrentImport(
                    "Shopify order %s (store %s) was committed by a concurrent transaction "
                    "that is not visible in this snapshot; retry in a new transaction"
                    % (payload.get("id"), store.id if store else 0)
                ) from exc
            _logger.info(
                "Shopify order %s already imported (concurrent create); reusing %s",
                payload.get("id"), existing.name,
            )
            return existing, False

    def _build_order_vals(self, payload, store, partner):
        shopify_order_id = payload.get("id")
        client_ref = "SHOPIFY-%s" % shopify_order_id if shopify_order_id else False

        order_vals = {
            "partner_id": partner.id,
            "company_id": store.company_id.id if store and store.company_id else False,
            "client_order_ref": client_ref,
            "origin": payload.get("name"),
            "shopify_order_id": str(shopify_order_id) if shopify_order_id else False,
            "shopify_instance_id": store.id if store else False,
        }
        # Shopify ``created_at`` is the authoritative order/sale timestamp.
        # Odoo stores datetimes as naive UTC. Missing or invalid values are
        # deliberately omitted so sale.order's normal default remains safe.
        created_at = payload_created_at(payload)
        if created_at:
            order_vals["date_order"] = created_at
        gateway_names = payload.get("payment_gateway_names") or []
        if isinstance(gateway_names, str):
            gateway_names = [gateway_names]
        if gateway_names:
            order_vals["shopify_payment_gateway"] = gateway_names[0]
        elif payload.get("gateway"):
            order_vals["shopify_payment_gateway"] = payload.get("gateway")
        if payload.get("total_price") is not None:
            try:
                order_vals["shopify_order_total"] = float(payload.get("total_price") or 0.0)
            except (TypeError, ValueError):
                pass
        fulfillment_status = payload.get("fulfillment_status") or "unfulfilled"
        order_vals["shopify_fulfillment_status"] = fulfillment_status
        from .shipment_status import extract_shipment_status_from_payload

        order_vals.update(extract_shipment_status_from_payload(payload))
        if payload.get("updated_at"):
            order_vals["shopify_updated_at"] = str(payload.get("updated_at"))
        shopify_user_id = self._resolve_shopify_user_id(store)
        if shopify_user_id:
            order_vals["user_id"] = shopify_user_id

        if phase_a_enabled(self.env):
            plan = self._ensure_discount_plan(payload)
            if plan.source_string():
                order_vals["shopify_discount_source"] = plan.source_string()
            order_vals["shopify_total_discounts"] = plan.order_total_discounts
            order_vals["shopify_shipping_discount_amount"] = plan.shipping_discount_amount
            order_vals["shopify_discount_unallocated"] = plan.unallocated_discount
            if codes_on_order_enabled(self.env) and plan.codes_string():
                order_vals["shopify_discount_code_list"] = plan.codes_string()
        else:
            discount_source = self.extract_discount_sources(payload)
            if discount_source:
                order_vals["shopify_discount_source"] = discount_source

        # WP-G: order note (Shopify "note" -> SO Terms & Conditions / note field).
        note = payload.get("note")
        if note:
            order_vals["note"] = note

        # WP-H: Shopify order tags, stored as a normalized comma-separated string.
        tags = self.extract_tags(payload)
        if tags:
            order_vals["shopify_tags"] = tags

        # Order naming: either use Odoo sequence or Shopify order number with optional prefix
        if store and not store.use_odoo_sequence:
            shopify_name = payload.get("name")  # e.g. "#1044"
            number = (shopify_name or "").lstrip("#") or str(shopify_order_id or "")
            if number:
                prefix = store.order_prefix or ""
                order_vals["name"] = "%s%s" % (prefix, number)

        return order_vals

    def _get_currency_id(self, currency_code):
        """WP-G: resolve a Shopify currency code to an active Odoo currency.
        Never auto-creates/activates a currency; silently skips when unknown
        or disabled so single-currency setups are unaffected."""
        if not currency_code:
            return False
        currency = self.env["res.currency"].search(
            [("name", "=", str(currency_code).upper()), ("active", "=", True)],
            limit=1,
        )
        return currency.id if currency else False

    @staticmethod
    def extract_tags(payload):
        """WP-H: normalize the raw Shopify order 'tags' value (comma-separated
        string or list) into a stable comma-separated string, or False."""
        tags = payload.get("tags")
        if not tags:
            return False
        if isinstance(tags, (list, tuple)):
            parts = [str(t).strip() for t in tags if str(t).strip()]
        else:
            parts = [t.strip() for t in str(tags).split(",") if t.strip()]
        return ", ".join(parts) if parts else False

    def _resolve_shopify_user_id(self, store=None):
        """Salesperson for Shopify-imported orders (cron-safe when store field is set)."""
        if store:
            user = store._resolve_import_order_salesperson_user()
            return user.id if user else False

        Users = self.env["res.users"].sudo()
        shopify_user = self.env.ref(
            "custom_odoo_shopify_connector.user_shopify",
            raise_if_not_found=False,
        )
        if not shopify_user:
            shopify_user = Users.search(
                [("login", "=", "shopify@system.local"), ("active", "=", True)],
                limit=1,
            )
        if not shopify_user:
            shopify_user = Users.search(
                [("name", "=", "Shopify"), ("active", "=", True)],
                order="id asc",
                limit=1,
            )
        if not shopify_user:
            shopify_user = Users.search(
                [("login", "=", "shopify.connector.import"), ("active", "=", True)],
                limit=1,
            )
        return shopify_user.id if shopify_user else False

    def _ensure_order_mapping(self, store, shopify_order_id, order):
        """Get-or-create the (store, shopify_order_id) mapping. Never creates
        a second mapping; a concurrent duplicate is absorbed via savepoint."""
        if not (store and shopify_order_id):
            return
        Map = self.env["shopify.order.map"].sudo()
        domain = [("store_id", "=", store.id), ("shopify_order_id", "=", str(shopify_order_id))]
        existing = Map.search(domain, limit=1)
        if existing:
            return existing
        try:
            with self.env.cr.savepoint():
                return Map.create(
                    {
                        "store_id": store.id,
                        "shopify_order_id": str(shopify_order_id),
                        "odoo_order_id": order.id,
                    }
                )
        except psycopg2.errors.UniqueViolation as exc:
            if not self._is_unique_violation(exc, self.MAP_UNIQUE_CONSTRAINT):
                raise
            for _attempt in range(2):
                self.env.invalidate_all()
                found = Map.search(domain, limit=1)
                if found:
                    return found
            raise ShopifyOrderConcurrentImport(
                "Shopify order map (store %s, order %s) was committed by a concurrent transaction "
                "that is not visible in this snapshot; retry in a new transaction"
                % (store.id, shopify_order_id)
            ) from exc

    def _sku_product_candidates(self, sku):
        """Return every product.product that currently holds this default_code."""
        ProductProduct = self.env["product.product"].with_context(active_test=False)
        if not sku:
            return ProductProduct.browse()
        return ProductProduct.search([("default_code", "=", sku)])

    def _raise_ambiguous_product_sku(self, store, item, sku, candidates):
        raise ValidationError(
            _(
                "ambiguous_product_sku store_id=%(store)s shopify_variant_id=%(vid)s "
                "sku=%(sku)s candidate_product_ids=%(ids)s"
            )
            % {
                "store": store.id if store else False,
                "vid": item.get("variant_id"),
                "sku": sku,
                "ids": candidates.ids,
            }
        )

    def _prepare_line_product_lookups(self, store, line_items):
        ProductProduct = self.env["product.product"]
        VariantMap = self.env["shopify.variant.map"]

        variant_ids = list(
            {
                str(item.get("variant_id"))
                for item in (line_items or [])
                if item.get("variant_id")
            }
        )
        skus = list({(item.get("sku") or "").strip() for item in (line_items or []) if item.get("sku")})

        variant_map_by_id = {}
        if store and variant_ids:
            variant_maps = VariantMap.search(
                [
                    ("store_id", "=", store.id),
                    ("shopify_variant_id", "in", variant_ids),
                ]
            )
            variant_map_by_id = {str(m.shopify_variant_id): m for m in variant_maps}

        product_by_variant_id = {}
        if variant_ids:
            products_by_variant = ProductProduct.search([("shopify_variant_id", "in", variant_ids)])
            product_by_variant_id = {str(p.shopify_variant_id): p for p in products_by_variant}

        # Group ALL candidates per SKU. Never collapse duplicates (last-wins).
        product_by_sku = {}
        if skus:
            empty = ProductProduct.browse()
            products_by_sku = ProductProduct.with_context(active_test=False).search(
                [("default_code", "in", skus)]
            )
            for product in products_by_sku:
                code = product.default_code
                if not code:
                    continue
                product_by_sku[code] = product_by_sku.get(code, empty) | product

        return variant_map_by_id, product_by_variant_id, product_by_sku

    def _resolve_line_product(
        self,
        item,
        store,
        variant_map_by_id,
        product_by_variant_id,
        product_by_sku,
    ):
        ProductProduct = self.env["product.product"]

        sku = (item.get("sku") or "").strip()
        name = item.get("name") or _("Shopify Item")
        price = float(item.get("price") or 0.0)
        variant_id = item.get("variant_id")

        product = False

        # 1) Existing shopify.variant.map (store + Shopify variant id) is authoritative.
        if variant_id and store:
            mapping = variant_map_by_id.get(str(variant_id))
            if mapping:
                product = mapping.product_id

        # 2) Explicit product.product.shopify_variant_id
        if not product and variant_id:
            product = product_by_variant_id.get(str(variant_id))

        # 3) SKU fallback only when exactly one eligible Odoo product holds this code.
        if not product and sku:
            candidates = product_by_sku.get(sku) or ProductProduct.browse()
            if len(candidates) == 1:
                product = candidates
            elif len(candidates) > 1:
                self._raise_ambiguous_product_sku(store, item, sku, candidates)

        # 4) Auto-create product if still not found (when enabled on store)
        if not product:
            if store and not store.auto_create_product_if_not_found:
                raise ValidationError(
                    _(
                        "Product not found in Odoo for SKU '%(sku)s' (variant %(variant)s). "
                        "Map the variant in Product Mapping or enable Auto Create Products on the store."
                    )
                    % {
                        "sku": sku or "-",
                        "variant": variant_id or "-",
                    }
                )
            vals = {
                "name": name,
                "default_code": sku,
                "lst_price": price,
            }
            product = ProductProduct.create(vals)
            if sku:
                product_by_sku[sku] = product
            if variant_id:
                product_by_variant_id[str(variant_id)] = product

        return product

    def _ensure_discount_plan(self, payload):
        """Cache a DiscountPlan for the current payload when Phase A is enabled."""
        if self._discount_plan is not None:
            return self._discount_plan
        self._discount_plan = self._discount_normalizer.normalize(payload)
        return self._discount_plan

    def reset_discount_plan(self):
        self._discount_plan = None

    def _line_discount_amount(self, item):
        """Return absolute discount amount for a Shopify line item."""
        if phase_a_enabled(self.env) and self._discount_plan is not None:
            return self._discount_plan.amount_for_line(item)
        discount_amount = 0.0
        discount_allocations = item.get("discount_allocations") or []
        if discount_allocations:
            for alloc in discount_allocations:
                try:
                    discount_amount += float(alloc.get("amount") or 0.0)
                except Exception:
                    continue
        else:
            try:
                discount_amount = float(item.get("total_discount") or 0.0)
            except Exception:
                discount_amount = 0.0
        # Order-level proportional share (set by prepare_line_items_with_discounts)
        if item.get("_odoo_order_discount_share") is not None:
            try:
                discount_amount = float(item.get("_odoo_order_discount_share") or 0.0)
            except Exception:
                pass
        return max(discount_amount, 0.0)

    def prepare_line_items_with_discounts(self, payload):
        """
        Return a shallow-copied list of line items with discounts normalized.
        When order total_discounts is present but lines have no allocations /
        total_discount, distribute the order discount proportionally by line total.
        """
        if phase_a_enabled(self.env):
            plan = self._ensure_discount_plan(payload)
            return plan.line_items

        items = [dict(item or {}) for item in (payload.get("line_items") or [])]
        if not items:
            return items

        # P7: propagate order-level tax-inclusive flag so tax mapping can pick a
        # matching tax-inclusive/exclusive Odoo tax per line.
        taxes_included = bool(payload.get("taxes_included"))
        for item in items:
            item["_shopify_taxes_included"] = taxes_included

        any_line_discount = any(
            (item.get("discount_allocations") or [])
            or float(item.get("total_discount") or 0.0) > 0.0
            for item in items
        )
        try:
            order_total_discount = float(payload.get("total_discounts") or 0.0)
        except Exception:
            order_total_discount = 0.0

        if any_line_discount or order_total_discount <= 0.0:
            return items

        line_totals = []
        for item in items:
            qty = float(item.get("quantity") or 0.0)
            price = float(item.get("price") or 0.0)
            line_totals.append(max(qty * price, 0.0))
        base = sum(line_totals)
        if not base:
            return items

        allocated = 0.0
        # Remainder goes to the last line with value, never to a zero-priced
        # (gift) line where a discount percentage cannot represent it.
        last_idx = max(i for i, total in enumerate(line_totals) if total > 0)
        for idx, item in enumerate(items):
            if not line_totals[idx]:
                item["_odoo_order_discount_share"] = 0.0
                continue
            if idx == last_idx:
                share = float_round(order_total_discount - allocated, 2)
            else:
                share = float_round(order_total_discount * (line_totals[idx] / base), 2)
                allocated += share
            item["_odoo_order_discount_share"] = max(share, 0.0)
        return items

    def _compute_discount_pct(self, item, quantity, price):
        if phase_a_enabled(self.env) and self._discount_plan is not None:
            return self._discount_plan.discount_pct_for_line(item)
        discount_amount = self._line_discount_amount(item)
        discount_pct = 0.0
        if quantity and price and discount_amount:
            line_total = quantity * price
            if line_total:
                discount_pct = (discount_amount / line_total) * 100.0
                # Guard: never exceed 100%
                if discount_pct > 100.0:
                    discount_pct = 100.0
        return discount_pct

    def extract_discount_sources(self, payload):
        """
        Classify Shopify discount applications.
        Legacy path (Phase A off): coupon / automatic / unknown (historical behaviour).
        Phase A on: coupon / automatic / manual / script / unknown (manual no longer
        collapsed into automatic).
        """
        if phase_a_enabled(self.env):
            plan = self._ensure_discount_plan(payload)
            return plan.source_string()

        sources = set()
        apps = payload.get("discount_applications") or []
        for app in apps:
            app_type = (app.get("type") or "").lower()
            target = (app.get("target_type") or "").lower()
            code = app.get("code")
            if app_type == "discount_code" or code:
                sources.add("coupon")
            elif app_type in ("automatic", "script") or target:
                sources.add("automatic")
            else:
                sources.add("unknown")
        # Fallbacks when applications are missing but discounts exist
        if not sources:
            has_line_disc = any(
                self._line_discount_amount(item) > 0.0
                for item in (payload.get("line_items") or [])
            )
            try:
                total_discounts = float(payload.get("total_discounts") or 0.0)
            except Exception:
                total_discounts = 0.0
            if has_line_disc or total_discounts > 0.0:
                sources.add("unknown")
        return ",".join(sorted(sources)) if sources else False

    def _persist_discount_metadata(self, order, payload):
        """Upsert discount applications/allocations when metadata flag is on."""
        if not (order and phase_a_enabled(self.env)):
            return
        plan = self._ensure_discount_plan(payload)
        # Always refresh header money/code fields under Phase A; metadata rows
        # only when metadata.enabled.
        DiscountMetadataService(self.env).upsert_from_plan(
            order, plan, money_fields=True
        )
        if not metadata_enabled(self.env):
            # Still enforce anti-double-discount when Phase A runs
            DiscountMetadataService(self.env).assert_no_loyalty_reward_lines(order)

    def _shopify_line_variant_vals(self, item):
        """Sales-identity fields from the Shopify line payload (not Odoo attributes)."""
        vals = {}
        variant_id = item.get("variant_id")
        if variant_id not in (False, None, ""):
            vals["shopify_variant_id"] = str(variant_id)
        title = item.get("variant_title")
        if title not in (False, None, ""):
            vals["shopify_variant_title"] = str(title).strip() or False
        return vals

    def _build_order_line_vals(self, order, item, store, product):
        quantity = float(item.get("quantity") or 0.0)
        price = float(item.get("price") or 0.0)
        name = item.get("name") or _("Shopify Item")

        discount_pct = self._compute_discount_pct(item, quantity, price)
        discount_amount = self._line_discount_amount(item)

        taxes = self.env["account.tax"]
        if self.import_service and store:
            taxes = self.import_service.get_taxes_for_line(store, item)

        vals = {
            "order_id": order.id,
            "product_id": product.id,
            "name": name,
            "product_uom_qty": quantity,
            "price_unit": float_round(price, 2),
            "discount": discount_pct,
            "shopify_line_item_id": str(item.get("id") or "") or False,
            "shopify_original_price": float_round(price, 2),
            "shopify_line_discount_amount": float_round(discount_amount, 2),
        }
        vals.update(self._shopify_line_variant_vals(item))
        sale_line_model = self.env["sale.order.line"]
        if "tax_ids" in sale_line_model._fields:
            vals["tax_ids"] = [(6, 0, taxes.ids)]
        elif "tax_id" in sale_line_model._fields:
            vals["tax_id"] = [(6, 0, taxes.ids)]
        return vals

    def _build_missing_variant_map_vals(self, item, store, product, variant_map_by_id):
        VariantMap = self.env["shopify.variant.map"]

        variant_id = item.get("variant_id")
        shopify_product_id = item.get("product_id")
        if (
            not store
            or not product
            or not variant_id
            or not shopify_product_id
            or str(variant_id) in variant_map_by_id
        ):
            return None

        sku = (item.get("sku") or "").strip()
        if sku:
            candidates = self._sku_product_candidates(sku)
            explicit_variant = str(product.shopify_variant_id or "") == str(variant_id)
            if len(candidates) > 1 and not explicit_variant:
                _logger.warning(
                    "Skipping Shopify variant map create for ambiguous SKU "
                    "store_id=%s shopify_variant_id=%s sku=%s candidate_product_ids=%s",
                    store.id,
                    variant_id,
                    sku,
                    candidates.ids,
                )
                return None

        vals_map = {
            "store_id": store.id,
            "product_id": product.id,
            "shopify_product_id": shopify_product_id,
            "shopify_variant_id": str(variant_id),
            "stock_sync_enabled": False,
        }
        inventory_item_id = item.get("inventory_item_id")
        if inventory_item_id not in (False, None, ""):
            vals_map["shopify_inventory_item_id"] = str(inventory_item_id)
        # mark as seen to prevent duplicate create vals
        variant_map_by_id[str(variant_id)] = True
        return vals_map

    def _shipping_line_price(self, ship):
        """Net shipping price (original price minus shipping discount)."""
        return shipping_amounts(ship)[2]

    def _shipping_tax_vals(self, taxes):
        sale_line_model = self.env["sale.order.line"]
        if "tax_ids" in sale_line_model._fields:
            return {"tax_ids": [(6, 0, taxes.ids)]}
        if "tax_id" in sale_line_model._fields:
            return {"tax_id": [(6, 0, taxes.ids)]}
        return {}

    def _shipping_discount_name(self, title):
        return _("Shipping discount: %s") % (title or _("Shipping"))

    def _create_shipping_lines(self, order, store, payload):
        if not (store and store.delivery_product_id):
            return
        shipping_lines = payload.get("shipping_lines") or []
        if not shipping_lines:
            return
        # Idempotency: do not duplicate delivery product lines for this order
        existing_ship_lines = order.order_line.filtered(
            lambda l: l.product_id.id == store.delivery_product_id.id
        )
        if existing_ship_lines:
            return
        taxes_included = bool(payload.get("taxes_included"))
        shipping_line_vals = []
        for ship in shipping_lines:
            # Skip shipping lines removed via Shopify order edit.
            if ship.get("is_removed"):
                continue
            gross, discount, _net = shipping_amounts(ship)
            # P7: map shipping tax explicitly from Shopify shipping tax_lines.
            # Always set tax_ids (even empty) so the delivery product's default
            # customer tax cannot silently re-tax shipping.
            taxes = self.env["account.tax"]
            if self.import_service:
                taxes = self.import_service.get_taxes_for_line(
                    store, ship, taxes_included=taxes_included
                )
            vals = {
                "order_id": order.id,
                "product_id": store.delivery_product_id.id,
                "name": ship.get("title") or _("Shipping"),
                "product_uom_qty": 1.0,
                "price_unit": gross,
            }
            vals.update(self._shipping_tax_vals(taxes))
            shipping_line_vals.append(vals)
            if discount > 0:
                # Keep the shipping discount as its own line: gross shipping and
                # discount stay visible separately; the sum equals Shopify net.
                disc_vals = {
                    "order_id": order.id,
                    "product_id": store.delivery_product_id.id,
                    "name": self._shipping_discount_name(ship.get("title")),
                    "product_uom_qty": 1.0,
                    "price_unit": -discount,
                }
                disc_vals.update(self._shipping_tax_vals(taxes))
                shipping_line_vals.append(disc_vals)
        if shipping_line_vals:
            self.env["sale.order.line"].create(shipping_line_vals)

    def sync_shipping_lines_on_update(self, order, store, payload):
        """WP-J: reconcile the sale order's delivery line with Shopify
        ``shipping_lines`` on an order edit. Adjusts price/name in place (or
        creates/zeroes the line) instead of blindly re-creating shipping
        lines; callers are responsible for gating this to accounting-safe
        edit strategies."""
        if not (store and store.delivery_product_id):
            return
        shipping_lines = payload.get("shipping_lines")
        if shipping_lines is None:
            return

        existing = order.order_line.filtered(
            lambda l: l.product_id.id == store.delivery_product_id.id and not l.display_type
        )
        active_lines = [ship for ship in shipping_lines if not ship.get("is_removed")]
        if not active_lines:
            if existing:
                existing.write({"product_uom_qty": 0.0})
            return

        taxes_included = bool(payload.get("taxes_included"))
        total_price = 0.0
        total_discount = 0.0
        title = None
        taxes = self.env["account.tax"]
        for ship in active_lines:
            gross, discount, _net = shipping_amounts(ship)
            total_price += gross
            total_discount += discount
            title = title or ship.get("title")
            if self.import_service:
                taxes |= self.import_service.get_taxes_for_line(
                    store, ship, taxes_included=taxes_included
                )
        total_price = float_round(total_price, 2)
        total_discount = float_round(total_discount, 2)
        discount_lines = existing.filtered(lambda l: l.price_unit < 0)
        existing = existing - discount_lines
        self._sync_shipping_discount_line(order, store, discount_lines, total_discount, title, taxes)

        if existing:
            line = existing[0]
            vals = {}
            if line.product_uom_qty != 1.0:
                vals["product_uom_qty"] = 1.0
            if float_round(line.price_unit, 2) != total_price:
                vals["price_unit"] = total_price
            if title and line.name != title:
                vals["name"] = title
            vals.update(self._shipping_tax_vals(taxes))
            if vals:
                line.write(vals)
            extra = existing[1:]
            if extra:
                extra.write({"product_uom_qty": 0.0})
        else:
            vals = {
                "order_id": order.id,
                "product_id": store.delivery_product_id.id,
                "name": title or _("Shipping"),
                "product_uom_qty": 1.0,
                "price_unit": total_price,
            }
            vals.update(self._shipping_tax_vals(taxes))
            self.env["sale.order.line"].create(vals)

    def _sync_shipping_discount_line(self, order, store, discount_lines, total_discount, title, taxes):
        """Keep one negative delivery line equal to the Shopify shipping discount."""
        if total_discount <= 0:
            if discount_lines:
                discount_lines.write({"product_uom_qty": 0.0})
            return
        vals = {"product_uom_qty": 1.0, "price_unit": -total_discount}
        vals.update(self._shipping_tax_vals(taxes))
        if discount_lines:
            discount_lines[0].write(vals)
            if discount_lines[1:]:
                discount_lines[1:].write({"product_uom_qty": 0.0})
        else:
            vals.update(
                {
                    "order_id": order.id,
                    "product_id": store.delivery_product_id.id,
                    "name": self._shipping_discount_name(title),
                }
            )
            self.env["sale.order.line"].create(vals)

    def _address_display_name(self, address, fallback=""):
        """Build a contact name from a Shopify address or customer payload."""
        if not address:
            return fallback
        name = (address.get("name") or "").strip()
        if name:
            return name
        first = (address.get("first_name") or "").strip()
        last = (address.get("last_name") or "").strip()
        combined = ("%s %s" % (first, last)).strip()
        return combined or fallback

    def sync_customer_and_addresses(self, order, payload, store=None):
        """Re-sync customer name/phone plus billing & shipping contacts.

        Safe on confirmed / invoiced / paid orders: only touches res.partner
        delivery metadata and SO partner_* links — never accounting documents.
        """
        if not order or not order.partner_id:
            return

        customer = payload.get("customer") or {}
        billing = payload.get("billing_address") or {}
        shipping = payload.get("shipping_address") or {}
        parent = order.partner_id.commercial_partner_id or order.partner_id

        cust_name = self._address_display_name(
            customer,
            fallback=self._address_display_name(billing, fallback=parent.name or ""),
        )
        parent_vals = {}
        if cust_name and parent.name != cust_name:
            parent_vals["name"] = cust_name
        email = (
            (customer.get("email") or payload.get("email") or payload.get("contact_email") or "")
            .strip()
        )
        if email and (parent.email or "") != email:
            parent_vals["email"] = email
        phone = (
            (customer.get("phone") or payload.get("phone") or billing.get("phone") or "")
            .strip()
        )
        if phone and (parent.phone or "") != phone:
            parent_vals["phone"] = phone
        if billing:
            if billing.get("address1") and parent.street != billing.get("address1"):
                parent_vals["street"] = billing.get("address1")
            if billing.get("address2") is not None and (parent.street2 or "") != (
                billing.get("address2") or ""
            ):
                parent_vals["street2"] = billing.get("address2") or False
            if billing.get("city") and parent.city != billing.get("city"):
                parent_vals["city"] = billing.get("city")
            if billing.get("zip") is not None and (parent.zip or "") != (billing.get("zip") or ""):
                parent_vals["zip"] = billing.get("zip") or False
            country_id = self._get_country_id(billing.get("country_code"))
            if country_id and parent.country_id.id != country_id:
                parent_vals["country_id"] = country_id
            state_id = self._get_state_id(
                billing.get("province_code"), billing.get("country_code")
            )
            if state_id and parent.state_id.id != state_id:
                parent_vals["state_id"] = state_id
        if parent_vals:
            parent.write(parent_vals)

        if billing:
            bill_name = self._address_display_name(
                billing, fallback=cust_name or parent.name or _("Invoice Address")
            )
            partner_invoice = self._get_or_create_child_contact(
                parent, billing, "invoice", bill_name
            )
            if order.partner_invoice_id != partner_invoice:
                order.write({"partner_invoice_id": partner_invoice.id})

        self.sync_shipping_address(order, payload, store=store)

    def sync_shipping_address(self, order, payload, store=None):
        """WP-D: create/update the delivery child contact from a Shopify
        ``shipping_address`` payload and point the sale order (and any open
        outgoing pickings) at it. Done pickings are left untouched."""
        shipping = payload.get("shipping_address") or {}
        if not shipping or not order.partner_id:
            return order.partner_shipping_id

        parent = order.partner_id.commercial_partner_id or order.partner_id
        default_name = self._address_display_name(
            shipping, fallback=parent.name or _("Shipping Address")
        )
        partner_shipping = self._get_or_create_child_contact(
            parent, shipping, "delivery", default_name
        )
        if order.partner_shipping_id != partner_shipping:
            order.write({"partner_shipping_id": partner_shipping.id})

        open_pickings = order.picking_ids.filtered(
            lambda p: p.picking_type_code == "outgoing" and p.state not in ("done", "cancel")
        )
        if open_pickings:
            open_pickings.write({"partner_id": partner_shipping.id})

        return partner_shipping

    def create_order_from_payload(self, payload, store=None):
        SaleOrder = self.env["sale.order"]
        Partner = self.env["res.partner"]
        ProductProduct = self.env["product.product"]
        VariantMap = self.env["shopify.variant.map"]

        self.reset_discount_plan()

        shopify_order_id = payload.get("id")
        self._lock_shopify_order(store, shopify_order_id)
        existing = self._find_existing_order(payload, store)
        if existing:
            shopify_user_id = self._resolve_shopify_user_id(store)
            if shopify_user_id and existing.user_id.id != shopify_user_id:
                existing.write({"user_id": shopify_user_id})
            if store and (store.order_edit_sync_mode or "draft_sent") != "ignore":
                from .order_update_service import OrderUpdateService

                OrderUpdateService(self.env, import_service=self.import_service).update_order_from_payload(
                    existing, payload, store
                )
            return existing

        customer = payload.get("customer") or {}
        billing = payload.get("billing_address") or {}
        shipping = payload.get("shipping_address") or {}

        partner, partner_invoice, partner_shipping = self._get_or_create_partner(
            payload, customer, billing, shipping, store
        )

        order_vals = self._build_order_vals(payload, store, partner)
        order, created = self._create_order_record(order_vals, payload, store)
        if not created:
            return order

        # WP-G: currency_id is a computed/stored field (depends on company_id,
        # among others); setting it inside the create() vals gets clobbered by
        # that same-call recompute, so it must be applied in a separate write.
        currency_id = self._get_currency_id(payload.get("currency"))
        if currency_id and order.currency_id.id != currency_id:
            order.currency_id = currency_id

        self._ensure_order_mapping(store, shopify_order_id, order)

        line_items = self.prepare_line_items_with_discounts(payload)
        variant_map_by_id, product_by_variant_id, product_by_sku = self._prepare_line_product_lookups(
            store, line_items
        )

        missing_variant_map_vals = []
        order_line_vals = []
        for item in line_items:
            quantity = float(item.get("quantity") or 0.0)
            price = float(item.get("price") or 0.0)
            product = self._resolve_line_product(
                item, store, variant_map_by_id, product_by_variant_id, product_by_sku
            )
            vals_map = self._build_missing_variant_map_vals(item, store, product, variant_map_by_id)
            if vals_map:
                missing_variant_map_vals.append(vals_map)

            order_line_vals.append(self._build_order_line_vals(order, item, store, product))

        if missing_variant_map_vals:
            VariantMap.create(missing_variant_map_vals)
        if order_line_vals:
            self.env["sale.order.line"].create(order_line_vals)

        self._create_shipping_lines(order, store, payload)
        self._persist_discount_metadata(order, payload)
        return order

    def _match_partner_by_phone(self, phone, name):
        """Phone helps only together with the same name; never merge on phone alone.

        Egyptian formats (+20 / 0020 / 0, spaces, dashes) are normalized first.
        Several same-name partners on one number -> review (ambiguous_partner_phone).
        """
        Partner = self.env["res.partner"]
        target = normalize_eg_phone(phone)
        if not target:
            return Partner.browse()
        tail = target[-7:]
        pattern = "%" + "%".join(tail)  # tolerate separators between digits
        pool = Partner.search([("phone", "=ilike", pattern), ("parent_id", "=", False)], limit=200)
        matches = pool.filtered(lambda p: normalize_eg_phone(p.phone) == target)
        action, partner_id = phone_match_decision([(p.id, p.name) for p in matches], name)
        if action == "review":
            raise ValidationError(
                _("ambiguous_partner_phone phone=%(phone)s name=%(name)s candidate_partner_ids=%(ids)s")
                % {"phone": target, "name": name, "ids": matches.ids}
            )
        return Partner.browse(partner_id) if partner_id else Partner.browse()

    def _get_or_create_partner(self, payload, customer, billing, shipping, store):
        Partner = self.env["res.partner"]

        # Fallback to default POS customer when there is no customer on a POS order
        if not customer and store and payload.get("source_name") == "pos":
            if store.default_pos_customer_id:
                partner = store.default_pos_customer_id
                return partner, partner, partner

        customer = customer or {}
        shopify_customer_id = str(customer.get("id") or "")
        email = (customer.get("email") or payload.get("email") or payload.get("contact_email") or "").strip()
        phone = (customer.get("phone") or payload.get("phone") or "").strip()
        first_name = customer.get("first_name") or ""
        last_name = customer.get("last_name") or ""
        name = (first_name + " " + last_name).strip() or email or _("Shopify Customer")

        partner = False
        if shopify_customer_id:
            partner = Partner.search(
                [("shopify_customer_id", "=", shopify_customer_id), ("parent_id", "=", False)],
                limit=1,
            )
        if not partner and email:
            partner = Partner.search(
                [("email", "=ilike", email_match_value(email)), ("parent_id", "=", False)], limit=1
            )
        if not partner and phone:
            partner = self._match_partner_by_phone(phone, name)
        if partner and partner.parent_id:
            partner = partner.commercial_partner_id

        vals = {
            "name": name,
            "shopify_customer_id": shopify_customer_id or False,
        }
        if email:
            vals["email"] = email
        if phone:
            vals["phone"] = phone

        if billing:
            if billing.get("address1"):
                vals["street"] = billing.get("address1")
            if billing.get("address2"):
                vals["street2"] = billing.get("address2")
            if billing.get("city"):
                vals["city"] = billing.get("city")
            if billing.get("zip"):
                vals["zip"] = billing.get("zip")
            country_id = self._get_country_id(billing.get("country_code"))
            if country_id:
                vals["country_id"] = country_id
            state_id = self._get_state_id(
                billing.get("province_code"),
                billing.get("country_code"),
            )
            if state_id:
                vals["state_id"] = state_id

        if partner:
            partner.write(vals)
        else:
            partner = Partner.create(vals)

        # Create / update child contacts for invoice and delivery addresses
        partner_invoice = partner
        partner_shipping = partner

        if billing:
            partner_invoice = self._get_or_create_child_contact(
                partner, billing, "invoice", name or _("Invoice Address")
            )
        if shipping:
            same_shipping = (
                (shipping.get("address1") or "") == (billing.get("address1") or "")
                and (shipping.get("address2") or "") == (billing.get("address2") or "")
                and (shipping.get("city") or "") == (billing.get("city") or "")
                and (shipping.get("zip") or "") == (billing.get("zip") or "")
                and (shipping.get("country_code") or "") == (billing.get("country_code") or "")
                and (shipping.get("province_code") or "") == (billing.get("province_code") or "")
            )
            if same_shipping:
                partner_shipping = partner
            else:
                partner_shipping = self._get_or_create_child_contact(
                    partner, shipping, "delivery", name or _("Shipping Address")
                )

        return partner, partner_invoice, partner_shipping

    def _get_country_id(self, country_code):
        if not country_code:
            return False
        country = self.env["res.country"].search(
            [("code", "=", country_code)], limit=1
        )
        return country.id or False

    def _get_state_id(self, state_code, country_code):
        if not state_code or not country_code:
            return False
        country = self.env["res.country"].search(
            [("code", "=", country_code)], limit=1
        )
        if not country:
            return False
        state = self.env["res.country.state"].search(
            [("code", "=", state_code), ("country_id", "=", country.id)],
            limit=1,
        )
        return state.id or False

    def _get_or_create_child_contact(self, parent, address, contact_type, default_name):
        Partner = self.env["res.partner"]
        display_name = self._address_display_name(address, fallback=default_name) or default_name
        phone = (address.get("phone") or "").strip() or False
        vals = {
            "parent_id": parent.id,
            "type": contact_type,
            "name": display_name,
            "street": address.get("address1"),
            "street2": address.get("address2"),
            "city": address.get("city"),
            "zip": address.get("zip"),
            "phone": phone,
            "country_id": self._get_country_id(address.get("country_code")),
            "state_id": self._get_state_id(
                address.get("province_code"), address.get("country_code")
            ),
        }
        exact_domain = [
            ("parent_id", "=", parent.id),
            ("type", "=", contact_type),
            ("street", "=", vals.get("street") or False),
            ("street2", "=", vals.get("street2") or False),
            ("city", "=", vals.get("city") or False),
            ("zip", "=", vals.get("zip") or False),
            ("country_id", "=", vals.get("country_id") or False),
            ("state_id", "=", vals.get("state_id") or False),
        ]
        existing = Partner.search(exact_domain, limit=1)
        if not existing:
            existing = Partner.search(
                [
                    ("parent_id", "=", parent.id),
                    ("type", "=", contact_type),
                ],
                limit=1,
            )
        if existing:
            existing.write(vals)
            return existing
        return Partner.create(vals)

