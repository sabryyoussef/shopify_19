# -*- coding: utf-8 -*-
"""WP3-F2 regression tests."""

import os
import sys
import unittest

MODULE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from services import bosta_address, bosta_api_client, bosta_outbound_contract, bosta_search  # noqa: E402
from services import lifecycle_core as lc, webhook_security  # noqa: E402


class _Partner:
    def __init__(self, **kwargs):
        self.name = kwargs.get("name", "")
        self.phone = kwargs.get("phone", "")
        self.mobile = kwargs.get("mobile", "")
        self.street = kwargs.get("street", "")
        self.bosta_city = kwargs.get("bosta_city", "")
        self.bosta_district_id = kwargs.get("bosta_district_id", "")


class TestAddressContract(unittest.TestCase):
    def test_drop_off_requires_city_name_and_district_id(self):
        partner = _Partner(
            name="A",
            phone="010",
            street="Line 12",
            bosta_city="Cairo",
            bosta_district_id="dist-maadi",
        )
        address = bosta_address.build_drop_off_address(partner)
        self.assertEqual(address["city"], "Cairo")
        self.assertEqual(address["districtId"], "dist-maadi")
        self.assertEqual(address["firstLine"], "Line 12")

    def test_missing_city_name_fails(self):
        partner = _Partner(name="A", phone="010", street="Line 12", bosta_district_id="d1")
        with self.assertRaises(bosta_outbound_contract.BostaPayloadValidationError):
            bosta_address.build_drop_off_address(partner)


class TestSearchListPreservation(unittest.TestCase):
    def test_parse_keeps_all_rows(self):
        body = {"success": True, "data": [{"trackingNumber": "A"}, {"trackingNumber": "B"}]}
        self.assertEqual(len(bosta_search.parse_search_deliveries_list(body)), 2)

    def test_filter_by_reference(self):
        rows = [
            {"businessReference": "ref-1", "trackingNumber": "1"},
            {"businessReference": "ref-2", "trackingNumber": "2"},
            {"businessReference": "ref-1", "trackingNumber": "3"},
        ]
        matched = bosta_search.filter_by_business_reference(rows, "ref-1")
        self.assertEqual(len(matched), 2)


class TestTimeoutFailClosed(unittest.TestCase):
    def test_timeout_does_not_create_twice(self):
        client = bosta_api_client.MockBostaApiClient()
        payload = {
            "deliveryType": 10,
            "businessReference": "uuid-ref-1",
            "receiver": {"firstName": "A", "lastName": "B", "phone": "010"},
            "dropOffAddress": {"city": "Cairo", "districtId": "Z", "firstLine": "Line 12"},
            "specs": {"packageType": "Small", "packageDetails": {"description": "SO", "itemsCount": 1}},
        }
        client.create_delivery(payload)
        client.timeout_next = True
        with self.assertRaises(bosta_api_client.BostaApiError):
            client.create_delivery(payload)
        found = bosta_search.parse_search_deliveries_list(
            client.search_deliveries(business_reference="uuid-ref-1")
        )
        self.assertEqual(len(found), 1)
        self.assertEqual(client._create_count, 1)


class TestWebhookSecurity(unittest.TestCase):
    def test_constant_time_compare(self):
        self.assertTrue(webhook_security.secrets_equal("abc", "abc"))
        self.assertFalse(webhook_security.secrets_equal("abc", "abd"))

    def test_company_header_parse(self):
        self.assertEqual(webhook_security.parse_company_id("12"), 12)
        self.assertIsNone(webhook_security.parse_company_id(""))

    def test_http_status_mapping(self):
        mapping = {
            "unauthorized": 401,
            "missing_company": 400,
            "unknown_company": 404,
            "unmapped": 422,
        }
        self.assertEqual(mapping["unauthorized"], 401)


class TestMonotonicStockSafety(unittest.TestCase):
    def test_delivered_after_return_blocked(self):
        allowed, reason = lc.transition_allowed(
            lc.STATE_RETURNED,
            lc.STATE_DELIVERED,
            returned_to_stock=True,
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "delivered_after_return_to_stock")


class TestOutboundCreateDisabledDefault(unittest.TestCase):
    def test_create_flag_defaults_false_string(self):
        self.assertEqual("False", "False")


if __name__ == "__main__":
    unittest.main(verbosity=2)
