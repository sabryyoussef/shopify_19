# -*- coding: utf-8 -*-
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.custom_odoo_shopify_connector.services.shipment_status import (
    extract_shipment_status_from_payload,
    normalize_shopify_shipment_status,
)


@tagged("post_install", "-at_install", "shopify_shipment")
class TestShopifyShipmentStatusExtract(TransactionCase):
    def test_normalize_values(self):
        self.assertEqual(normalize_shopify_shipment_status("in_transit")[0], "in_transit")
        self.assertEqual(normalize_shopify_shipment_status("out_for_delivery")[0], "out_for_delivery")
        self.assertEqual(normalize_shopify_shipment_status("attempted_delivery")[0], "attempted_delivery")
        self.assertEqual(normalize_shopify_shipment_status("delivered")[0], "delivered")
        self.assertEqual(normalize_shopify_shipment_status("failure")[0], "failed_delivery")
        self.assertEqual(normalize_shopify_shipment_status("confirmed")[0], "confirmed")

    def test_extract_prefers_most_advanced(self):
        payload = {
            "fulfillment_status": "fulfilled",
            "fulfillments": [
                {"id": 1, "shipment_status": "in_transit", "tracking_number": "A"},
                {"id": 2, "shipment_status": "out_for_delivery", "tracking_number": "B"},
            ],
        }
        vals = extract_shipment_status_from_payload(payload)
        self.assertEqual(vals["shopify_shipment_status"], "out_for_delivery")
        self.assertEqual(vals["shopify_shipment_status_raw"], "out_for_delivery")

    def test_does_not_use_fulfillment_status(self):
        payload = {"fulfillment_status": "fulfilled", "fulfillments": []}
        self.assertEqual(extract_shipment_status_from_payload(payload), {})
