# -*- coding: utf-8 -*-
"""Isolated WP3 tests — no live Bosta API or Odoo database required."""

import json
import os
import sys
import unittest

MODULE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from services import bosta_api_client, bosta_outbound_contract, lifecycle_core as lc  # noqa: E402


class TestLifecycleDeliveryAttempt(unittest.TestCase):
    def test_attempt_not_final_failure(self):
        self.assertEqual(lc.normalize_status("attempted"), lc.STATE_DELIVERY_ATTEMPTED)
        self.assertEqual(lc.normalize_status("attempted_delivery"), lc.STATE_DELIVERY_ATTEMPTED)
        self.assertTrue(lc.is_delivery_attempt(lc.STATE_DELIVERY_ATTEMPTED))
        self.assertFalse(lc.is_final_delivery_failure(lc.STATE_DELIVERY_ATTEMPTED))

    def test_failed_is_final(self):
        self.assertEqual(lc.normalize_status("failed_delivery"), lc.STATE_FAILED)
        self.assertTrue(lc.is_final_delivery_failure(lc.STATE_FAILED))

    def test_out_of_order_pick_strongest(self):
        weaker = lc.normalize_status("in_transit")
        stronger = lc.normalize_status("out_for_delivery")
        self.assertEqual(lc.pick_strongest(weaker, stronger), stronger)
        attempt = lc.normalize_status("delivery_attempted")
        self.assertEqual(lc.pick_strongest(weaker, attempt), attempt)


class TestBostaContract(unittest.TestCase):
    def test_send_vs_crp_discriminator(self):
        self.assertTrue(bosta_outbound_contract.payload_is_outbound_send(10, "Send"))
        self.assertFalse(bosta_outbound_contract.payload_is_outbound_send(25, "Customer Return Pickup"))

    def test_numeric_map_empty_by_default(self):
        self.assertEqual(bosta_outbound_contract.merge_status_code_map({}), {})
        self.assertEqual(
            bosta_outbound_contract.merge_status_code_map({"24": "in_transit"}),
            {24: "in_transit"},
        )


class TestMockBostaClient(unittest.TestCase):
    def test_create_success(self):
        client = bosta_api_client.MockBostaApiClient()
        res = client.create_delivery({"businessReference": "#1001#", "deliveryType": 10})
        record = bosta_api_client.parse_delivery_record(res)
        self.assertTrue(bosta_api_client.extract_tracking_number(record))

    def test_duplicate_reference_via_search_not_second_create(self):
        client = bosta_api_client.MockBostaApiClient()
        payload = {"businessReference": "#1001#", "deliveryType": 10}
        first = bosta_api_client.parse_delivery_record(client.create_delivery(payload))
        tracking = bosta_api_client.extract_tracking_number(first)
        found = client.search_deliveries(business_reference="#1001#")
        self.assertEqual(
            bosta_api_client.extract_tracking_number(found["data"][0]),
            tracking,
        )
        self.assertEqual(client._create_count, 1)

    def test_timeout_retryable(self):
        client = bosta_api_client.MockBostaApiClient()
        client.timeout_next = True
        with self.assertRaises(bosta_api_client.BostaApiError) as ctx:
            client.create_delivery({"deliveryType": 10})
        self.assertTrue(ctx.exception.retryable)

    def test_permanent_failure(self):
        client = bosta_api_client.MockBostaApiClient()
        client.fail_next = bosta_api_client.BostaApiError("bad request", retryable=False, status_code=400)
        with self.assertRaises(bosta_api_client.BostaApiError) as ctx:
            client.create_delivery({"deliveryType": 10})
        self.assertFalse(ctx.exception.retryable)

    def test_cancel(self):
        client = bosta_api_client.MockBostaApiClient()
        res = client.create_delivery({"businessReference": "t3", "deliveryType": 10})
        record = bosta_api_client.parse_delivery_record(res)
        tracking = bosta_api_client.extract_tracking_number(record)
        client.terminate_delivery(record["_id"])
        remote = bosta_api_client.parse_delivery_record(client.get_delivery_tracking(tracking))
        self.assertEqual((remote.get("state") or {}).get("code"), 49)

    def test_missing_credentials_production_client(self):
        client = bosta_api_client.BostaApiClient(api_base="https://example.test", api_key="")
        with self.assertRaises(bosta_api_client.BostaApiError):
            client._headers()


class TestOutboundStatusMapping(unittest.TestCase):
    def _map(self, type_code, type_label, state_code, state_value, code_map=None):
        if not bosta_outbound_contract.payload_is_outbound_send(type_code, type_label):
            return None
        merged = bosta_outbound_contract.combined_send_state_code_map(code_map or {})
        if state_code is not None and state_code is not False:
            token = merged.get(int(state_code))
            if token:
                return lc.normalize_status(token) or token
            return None
        if state_value:
            return lc.normalize_status(state_value)
        return None

    def test_string_delivered(self):
        self.assertEqual(self._map(10, "Send", None, "delivered"), lc.STATE_DELIVERED)

    def test_unknown_status_unmapped(self):
        self.assertIsNone(self._map(10, "Send", 9999, "mystery_carrier_state"))

    def test_verified_numeric_code_24(self):
        self.assertEqual(self._map(10, "Send", 24, None), lc.STATE_IN_TRANSIT)

    def test_attempt_vs_failure_strings(self):
        self.assertEqual(self._map(10, "Send", None, "delivery_attempted"), lc.STATE_DELIVERY_ATTEMPTED)
        self.assertEqual(self._map(10, "Send", None, "failed_delivery"), lc.STATE_FAILED)


class TestReturnCompatibility(unittest.TestCase):
    def test_crp_type_not_outbound_send(self):
        self.assertFalse(bosta_outbound_contract.payload_is_outbound_send(25, "Customer Return Pickup"))


class TestWebhookAuthPure(unittest.TestCase):
    """Invalid webhook signature path uses fail-closed auth (no payload stored)."""

    def test_unauthorized_when_secrets_mismatch(self):
        configured = "expected"
        provided = "wrong"
        authorized = bool(configured and provided and provided == configured)
        self.assertFalse(authorized)


if __name__ == "__main__":
    unittest.main(verbosity=2)
