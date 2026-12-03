"""IZONE-POSTDEPLOY-001: duplicate SKU / shared Shopify inventory regression."""
from odoo.exceptions import ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from ..services.product_service import ProductService


@tagged("post_install", "-at_install", "izone_postdeploy", "shopify_sku_shared")
class TestIzonePostdeploySkuShared(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Postdeploy SKU Store",
                "shop_url": "https://postdeploy-sku.myshopify.com",
                "access_token": "dummy",
                "active": True,
            }
        )
        cls.svc = ProductService(cls.env)

    def test_second_shopify_product_matches_template_via_shared_sku(self):
        product = self.env["product.product"].create(
            {"name": "Shared SKU Widget", "type": "consu", "default_code": "POSTDEP-SHARED-1"}
        )
        template = product.product_tmpl_id
        self.env["shopify.product.map"].create(
            {
                "store_id": self.store.id,
                "shopify_product_id": "8000001",
                "product_tmpl_id": template.id,
                "is_canonical": True,
            }
        )
        found = self.svc._find_template_by_sku(
            "POSTDEP-SHARED-1",
            store=self.store,
            shopify_product_id="8000002",
        )
        self.assertEqual(found, template)

    def test_import_creates_non_canonical_map_for_shared_sku(self):
        product = self.env["product.product"].create(
            {"name": "Mapped Shared", "type": "consu", "default_code": "POSTDEP-SHARED-2"}
        )
        template = product.product_tmpl_id
        self.env["shopify.product.map"].create(
            {
                "store_id": self.store.id,
                "shopify_product_id": "8000010",
                "product_tmpl_id": template.id,
                "is_canonical": True,
            }
        )
        payload = {
            "id": 8000011,
            "title": "Twin Listing",
            "variants": [{"id": 9000011, "sku": "POSTDEP-SHARED-2", "price": "50.00"}],
        }
        result = self.svc.import_shopify_product(payload, self.store)
        self.assertEqual(result["product_template_id"], template.id)
        twin = self.env["shopify.product.map"].search(
            [
                ("store_id", "=", self.store.id),
                ("shopify_product_id", "=", "8000011"),
            ]
        )
        self.assertEqual(len(twin), 1)
        self.assertFalse(twin.is_canonical)
        self.assertEqual(twin.product_tmpl_id, template)

    def test_ambiguous_sku_resolved_when_variant_map_exists(self):
        good = self.env["product.product"].create(
            {"name": "Good Dup", "type": "consu", "default_code": "POSTDEP-DUP-SKU"}
        )
        self.env["product.product"].create(
            {"name": "Stale Dup", "type": "consu", "default_code": "POSTDEP-DUP-SKU"}
        )
        self.env["shopify.variant.map"].create(
            {
                "store_id": self.store.id,
                "product_id": good.id,
                "shopify_product_id": "8000020",
                "shopify_variant_id": "9000020",
            }
        )
        found = self.svc._find_template_by_sku(
            "POSTDEP-DUP-SKU",
            store=self.store,
            shopify_product_id="8000020",
        )
        self.assertEqual(found, good.product_tmpl_id)

    def test_ambiguous_sku_still_fail_closed_without_map(self):
        self.env["product.product"].create(
            {"name": "Ambig A", "type": "consu", "default_code": "POSTDEP-AMBIG"}
        )
        self.env["product.product"].create(
            {"name": "Ambig B", "type": "consu", "default_code": "POSTDEP-AMBIG"}
        )
        with self.assertRaises(ValidationError):
            self.svc._find_template_by_sku(
                "POSTDEP-AMBIG",
                store=self.store,
                shopify_product_id="8000099",
            )