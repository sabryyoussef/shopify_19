# -*- coding: utf-8 -*-
"""WP3-F1 regression tests (no live Bosta API)."""

import os
import sys
import unittest

MODULE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from services import bosta_api_client, bosta_outbound_contract, bosta_search, lifecycle_core as lc  # noqa: E402


class TestMonotonicLifecycle(unittest.TestCase):
    def test_delivered_blocked_after_return_to_stock(self):
        allowed, reason = lc.transition_allowed(
            lc.STATE_RETURNED,
            lc.STATE_DELIVERED,
            returned_to_stock=True,
        )
        self.assertFalse(allowed)
        self.assertEqual(reason, "delivered_after_return_to_stock")

    def test_late_in_transit_blocked_after_return(self):
        allowed, _reason = lc.transition_allowed(
            lc.STATE_RETURNED,
            lc.STATE_IN_TRANSIT,
            returned_to_stock=True,
        )
        self.assertFalse(allowed)

    def test_out_of_order_weaker_state_rejected(self):
        allowed, reason = lc.transition_allowed(lc.STATE_OUT_FOR_DELIVERY, lc.STATE_IN_TRANSIT)
        self.assertFalse(allowed)
        self.assertEqual(reason, "monotonic_regress")


class TestVerifiedNumericMapping(unittest.TestCase):
    def test_delivered_code_45(self):
        token = bosta_outbound_contract.VERIFIED_SEND_STATE_CODE_MAP.get(45)
        self.assertEqual(lc.normalize_status(token), lc.STATE_DELIVERED)

    def test_unknown_numeric_fail_closed(self):
        code_map = bosta_outbound_contract.combined_send_state_code_map({})
        self.assertIsNone(code_map.get(999))

    def test_crp_code_46_not_in_send_map(self):
        self.assertNotIn(46, bosta_outbound_contract.VERIFIED_SEND_STATE_CODE_MAP)


class TestReconciliationAfterTimeout(unittest.TestCase):
    def test_timeout_then_search_avoids_duplicate_create(self):
        client = bosta_api_client.MockBostaApiClient()
        payload = {
            "deliveryType": 10,
            "businessReference": "SO-9001",
            "receiver": {"firstName": "A", "lastName": "B", "phone": "0100"},
            "dropOffAddress": {"city": "Cairo", "districtId": "Z", "firstLine": "Line 12"},
            "specs": {"packageType": "Small", "packageDetails": {"description": "x", "itemsCount": 1}},
        }
        first = client.create_delivery(payload)
        tracking = bosta_api_client.extract_tracking_number(bosta_api_client.parse_delivery_record(first))
        client.timeout_next = True
        with self.assertRaises(bosta_api_client.BostaApiError):
            client.create_delivery(payload)
        records = bosta_search.parse_search_deliveries_list(
            client.search_deliveries(business_reference="SO-9001")
        )
        self.assertEqual(len(records), 1)
        self.assertEqual(bosta_api_client.extract_tracking_number(records[0]), tracking)
        self.assertEqual(client._create_count, 1)


class TestApiContract(unittest.TestCase):
    def test_create_endpoint_has_api_version(self):
        self.assertIn("apiVersion=1", bosta_outbound_contract.ENDPOINT_CREATE_DELIVERY)

    def test_parse_success_envelope(self):
        body = {"success": True, "data": {"trackingNumber": "T1", "_id": "D1"}}
        record = bosta_api_client.parse_delivery_record(body)
        self.assertEqual(record["trackingNumber"], "T1")


class TestRequirement10(unittest.TestCase):
    def test_requirement_10_unverified(self):
        self.assertEqual(bosta_outbound_contract.REQUIREMENT_10_STATUS, "UNVERIFIED")


if __name__ == "__main__":
    unittest.main(verbosity=2)
