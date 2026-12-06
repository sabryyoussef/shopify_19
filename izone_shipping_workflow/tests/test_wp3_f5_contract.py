# -*- coding: utf-8 -*-
"""Independent Bosta dropOffAddress contract fixtures (docs.bosta.co)."""

import json
import os
import sys
import unittest

MODULE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from services import bosta_address, bosta_outbound_contract  # noqa: E402

FIXTURES_PATH = os.path.join(os.path.dirname(__file__), "fixtures", "bosta_dropoff_contract_fixtures.json")


class _Partner:
    def __init__(self, **kwargs):
        for key, value in kwargs.items():
            setattr(self, key, value)


class TestBostaDropOffContractFixtures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURES_PATH, encoding="utf-8") as handle:
            cls._fixtures = json.load(handle)

    def test_fixture_variants_match_contract(self):
        for variant in self._fixtures["variants"]:
            if variant.get("expect_error"):
                partner = _Partner(**variant["partner"])
                with self.assertRaises(bosta_outbound_contract.BostaPayloadValidationError):
                    bosta_address.build_drop_off_address(partner)
                continue
            partner = _Partner(**variant["partner"])
            address = bosta_address.build_drop_off_address(partner)
            self.assertEqual(address, variant["expected_drop_off"])

    def test_first_line_min_exclusive_from_fixture_meta(self):
        minimum = self._fixtures["first_line_min_exclusive"]
        partner = _Partner(
            street="x" * minimum,
            bosta_city="Cairo",
            bosta_district_id="d-1",
        )
        with self.assertRaises(bosta_outbound_contract.BostaPayloadValidationError):
            bosta_address.build_drop_off_address(partner)

    def test_city_code_pattern_rejected_independently(self):
        partner = _Partner(
            street="Valid Street 1",
            bosta_city="EG-02",
            bosta_district_id="d-1",
        )
        with self.assertRaises(bosta_outbound_contract.BostaPayloadValidationError):
            bosta_address.build_drop_off_address(partner)


if __name__ == "__main__":
    unittest.main(verbosity=2)
