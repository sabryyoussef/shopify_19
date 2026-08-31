# -*- coding: utf-8 -*-
"""UI regression for shopify.store form field registry.

Catches OwlError:
  "shopify.store"."last_product_sync_at" field is undefined
"""
from lxml import etree

from odoo.tests import TransactionCase, tagged


PRODUCT_SYNC_FIELDS = (
    "last_product_sync_at",
    "product_sync_overlap_minutes",
    "product_claim_ttl_minutes",
    "product_max_retries",
)


@tagged("post_install", "-at_install", "shopify_ui")
class TestShopifyStoreFormUI(TransactionCase):
    """Assert form arch fields are present in get_views (web client contract)."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.form_view = cls.env.ref(
            "custom_odoo_shopify_connector.view_shopify_store_form"
        )
        cls.store = cls.env["shopify.store"].sudo().create(
            {
                "name": "UI Test Store",
                "shop_url": "https://ui-test-store.myshopify.com",
                "access_token": "dummy-token",
                "active": True,
            }
        )

    def _arch_field_names(self):
        arch = self.env["shopify.store"].get_view(self.form_view.id, "form")["arch"]
        root = etree.fromstring(arch)
        return {
            node.get("name")
            for node in root.xpath("//field[@name]")
            if node.get("name")
        }

    def test_product_sync_fields_on_model(self):
        for name in PRODUCT_SYNC_FIELDS:
            self.assertIn(name, self.env["shopify.store"]._fields)

    def test_form_arch_product_sync_group(self):
        arch = self.form_view.arch_db or ""
        self.assertIn("Product Sync", arch)
        for name in PRODUCT_SYNC_FIELDS:
            self.assertIn(name, arch)
        self.assertLess(arch.find('string="Products"'), arch.find("last_product_sync_at"))
        self.assertLess(arch.find("last_product_sync_at"), arch.find('string="Orders"'))

    def test_get_views_defines_every_form_field(self):
        """Same contract Owl uses: every <field/> in arch must be in get_views."""
        result = self.env["shopify.store"].get_views([[self.form_view.id, "form"]])
        fields = (
            (result.get("models") or {}).get("shopify.store", {}).get("fields") or {}
        )
        missing = sorted(self._arch_field_names() - set(fields))
        self.assertFalse(
            missing,
            "Form references fields undefined for Owl/web client: %s" % missing,
        )
        for name in PRODUCT_SYNC_FIELDS:
            self.assertIn(name, fields)

    def test_web_read_product_sync_fields(self):
        rows = self.store.web_read(
            {
                "name": {},
                "last_product_sync_at": {},
                "product_sync_overlap_minutes": {},
                "product_claim_ttl_minutes": {},
                "product_max_retries": {},
            }
        )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["id"], self.store.id)
        self.assertIn("last_product_sync_at", rows[0])
