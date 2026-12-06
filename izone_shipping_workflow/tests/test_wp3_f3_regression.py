# -*- coding: utf-8 -*-
"""WP3-F3 regression — mock idempotency, webhook param naming."""

import os
import sys
import unittest

MODULE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from services import bosta_address, bosta_api_client, bosta_outbound_contract, webhook_security  # noqa: E402


class _Partner:
    def __init__(self, **kwargs):
        self.street = kwargs.get("street", "")
        self.bosta_city = kwargs.get("bosta_city", "")
        self.bosta_district_id = kwargs.get("bosta_district_id", "")


class TestFirstLineValidation(unittest.TestCase):
    def test_first_line_length_validation(self):
        partner = _Partner(street="short", bosta_city="Cairo", bosta_district_id="d-1")
        with self.assertRaises(bosta_outbound_contract.BostaPayloadValidationError):
            bosta_address.build_drop_off_address(partner)


class TestMockDuplicateCreateBlocked(unittest.TestCase):
    def test_second_create_for_same_reference_raises(self):
        client = bosta_api_client.MockBostaApiClient()
        payload = {
            "deliveryType": 10,
            "businessReference": "uuid-ref-1",
            "receiver": {"firstName": "A", "lastName": "B", "phone": "010"},
            "dropOffAddress": {"city": "Cairo", "districtId": "z1", "firstLine": "Line 12"},
            "specs": {"packageType": "Small", "packageDetails": {"description": "SO", "itemsCount": 1}},
        }
        client.create_delivery(payload)
        with self.assertRaises(bosta_api_client.BostaApiError):
            client.create_delivery(payload)
        self.assertEqual(client._create_count, 1)


class TestWebhookCompanyParam(unittest.TestCase):
    def test_per_company_secret_param(self):
        self.assertEqual(
            webhook_security.outbound_webhook_secret_param(7),
            "izone_shipping_workflow.bosta_outbound_webhook_secret.company_7",
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
