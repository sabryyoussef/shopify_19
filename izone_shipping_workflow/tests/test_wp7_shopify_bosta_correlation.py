# -*- coding: utf-8 -*-
"""WP7 — deterministic Shopify/Bosta correlation (no Odoo DB, no stock)."""

import os
import sys
import unittest

MODULE_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if MODULE_ROOT not in sys.path:
    sys.path.insert(0, MODULE_ROOT)

from services import shopify_bosta_correlation as corr  # noqa: E402


def _candidate(**kwargs):
    defaults = {
        "company_id": 1,
        "shipment_id": 100,
        "sale_order_id": 10,
    }
    defaults.update(kwargs)
    return corr.ShipmentCorrelationCandidate(**defaults)


class TestWp7Correlation(unittest.TestCase):
    def test_exact_tracking_match(self):
        event = corr.CarrierEventIdentity(company_id=1, bosta_tracking_number="TRK-1")
        result = corr.correlate_carrier_event(
            event,
            [_candidate(shipment_id=100, bosta_tracking_number="TRK-1")],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_MATCHED)
        self.assertEqual(result.reason, corr.REASON_EXACT_TRACKING)
        self.assertEqual(result.shipment_id, 100)

    def test_business_reference_match(self):
        event = corr.CarrierEventIdentity(company_id=1, business_reference="store:#SO9001#")
        result = corr.correlate_carrier_event(
            event,
            [_candidate(shipment_id=101, client_order_ref="#SO9001#")],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_MATCHED)
        self.assertEqual(result.reason, corr.REASON_EXACT_BUSINESS_REFERENCE)

    def test_missing_tracking_and_identifiers(self):
        event = corr.CarrierEventIdentity(company_id=1)
        result = corr.correlate_carrier_event(event, [_candidate()])
        self.assertEqual(result.outcome, corr.OUTCOME_NEEDS_REVIEW)
        self.assertEqual(result.reason, corr.REASON_MISSING_IDENTIFIERS)

    def test_conflicting_identifiers(self):
        event = corr.CarrierEventIdentity(
            company_id=1,
            bosta_tracking_number="TRK-A",
            odoo_sale_order_id=20,
        )
        result = corr.correlate_carrier_event(
            event,
            [
                _candidate(shipment_id=100, bosta_tracking_number="TRK-A", sale_order_id=10),
                _candidate(shipment_id=200, bosta_tracking_number="TRK-B", sale_order_id=20),
            ],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_NEEDS_REVIEW)
        self.assertEqual(result.reason, corr.REASON_CONFLICTING_IDENTIFIERS)

    def test_multiple_candidates_same_tracking(self):
        event = corr.CarrierEventIdentity(company_id=1, bosta_tracking_number="TRK-DUP")
        result = corr.correlate_carrier_event(
            event,
            [
                _candidate(shipment_id=100, bosta_tracking_number="TRK-DUP"),
                _candidate(shipment_id=101, bosta_tracking_number="TRK-DUP"),
            ],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_NEEDS_REVIEW)
        self.assertEqual(result.reason, corr.REASON_MULTIPLE_CANDIDATES)

    def test_cross_company_collision(self):
        event = corr.CarrierEventIdentity(company_id=1, bosta_tracking_number="TRK-X")
        result = corr.correlate_carrier_event(
            event,
            [_candidate(company_id=2, shipment_id=200, bosta_tracking_number="TRK-X")],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_NEEDS_REVIEW)
        self.assertEqual(result.reason, corr.REASON_CROSS_COMPANY_COLLISION)

    def test_duplicate_bosta_event(self):
        event = corr.CarrierEventIdentity(
            company_id=1,
            event_key="bosta:1:TRK:45",
            bosta_tracking_number="TRK-1",
        )
        seen = {event.event_key}
        result = corr.correlate_carrier_event(
            event,
            [_candidate(bosta_tracking_number="TRK-1")],
            processed_event_keys=seen,
        )
        self.assertEqual(result.reason, corr.REASON_DUPLICATE_EVENT)

    def test_out_of_order_event_still_correlates(self):
        event = corr.CarrierEventIdentity(company_id=1, bosta_tracking_number="TRK-OOO")
        first = corr.correlate_carrier_event(
            event,
            [_candidate(shipment_id=100, bosta_tracking_number="TRK-OOO")],
        )
        second = corr.correlate_carrier_event(
            event,
            [_candidate(shipment_id=100, bosta_tracking_number="TRK-OOO")],
        )
        self.assertEqual(first.shipment_id, second.shipment_id)

    def test_unmatched_then_retry_after_candidate_registered(self):
        event = corr.CarrierEventIdentity(company_id=1, bosta_tracking_number="TRK-NEW")
        first = corr.correlate_carrier_event(event, [])
        self.assertEqual(first.reason, corr.REASON_UNMATCHED)
        second = corr.correlate_carrier_event(
            event,
            [_candidate(shipment_id=150, bosta_tracking_number="TRK-NEW")],
        )
        self.assertEqual(second.outcome, corr.OUTCOME_MATCHED)
        self.assertEqual(second.shipment_id, 150)

    def test_global_reconciliation_ref_match(self):
        ref = "550e8400-e29b-41d4-a716-446655440000"
        event = corr.CarrierEventIdentity(
            company_id=1,
            global_reconciliation_ref=ref,
            business_reference=ref,
        )
        result = corr.correlate_carrier_event(
            event,
            [_candidate(shipment_id=99, global_reconciliation_ref=ref)],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_MATCHED)
        self.assertEqual(result.reason, corr.REASON_EXACT_GLOBAL_RECONCILIATION_REF)

    def test_shopify_fulfillment_pair_match(self):
        event = corr.CarrierEventIdentity(
            company_id=1,
            shopify_order_id="gid://shopify/Order/1",
            shopify_fulfillment_id="gid://shopify/Fulfillment/9",
        )
        result = corr.correlate_carrier_event(
            event,
            [
                _candidate(
                    shipment_id=77,
                    shopify_order_id="gid://shopify/Order/1",
                    shopify_fulfillment_id="gid://shopify/Fulfillment/9",
                )
            ],
        )
        self.assertEqual(result.outcome, corr.OUTCOME_MATCHED)
        self.assertEqual(result.reason, corr.REASON_EXACT_SHOPIFY_PAIR)


if __name__ == "__main__":
    unittest.main(verbosity=2)
