"""Regression tests for Phase A complete-order payload selection."""

from odoo.tests.common import TransactionCase

from ..services.discount_order_payload import (
    PAYLOAD_COMPLETE_ORDER,
    PAYLOAD_FULFILLMENT,
    PAYLOAD_REFUND,
    PAYLOAD_TRANSACTION,
    classify_payload_shape,
    select_complete_order_payload,
)


def _order_payload(**kwargs):
    base = {
        "id": 7114504372420,
        "name": "#21870",
        "currency": "EGP",
        "total_discounts": "522.00",
        "total_price": "448.00",
        "subtotal_price": "448.00",
        "updated_at": "2025-01-10T12:00:00Z",
        "line_items": [
            {
                "id": 1,
                "price": "900.00",
                "quantity": 1,
                "total_discount": "360.00",
                "discount_allocations": [
                    {"amount": "360.00", "discount_application_index": 0},
                    {"amount": "162.00", "discount_application_index": 1},
                ],
            }
        ],
        "discount_applications": [
            {"type": "automatic", "value": "40.0", "value_type": "percentage"},
            {"type": "discount_code", "code": "X", "value": "162.0", "value_type": "fixed_amount"},
        ],
    }
    base.update(kwargs)
    return base


def _fulfillment_payload(order_id=7114504372420):
    return {
        "id": 999001,
        "order_id": order_id,
        "status": "success",
        "tracking_number": "T1",
        "line_items": [{"id": 1, "quantity": 1}],
        "created_at": "2025-01-11T12:00:00Z",
        "updated_at": "2025-01-11T12:00:00Z",
    }


class TestDiscountOrderPayloadSelection(TransactionCase):
    def test_01_latest_fulfillment_older_complete_order_wins(self):
        order = _order_payload(updated_at="2025-01-10T12:00:00Z")
        ful = _fulfillment_payload()
        result = select_complete_order_payload(
            [
                {"queue_id": 100, "job_type": "fulfillment", "payload": ful},
                {"queue_id": 90, "job_type": "update", "payload": order},
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.queue_id, 90)
        self.assertEqual(result.payload["total_discounts"], "522.00")
        rejected = {c.queue_id: c.rejection_reason for c in result.candidates if c.rejection_reason}
        self.assertIn(100, rejected)

    def test_02_latest_refund_rejected(self):
        order = _order_payload()
        refund = {
            "id": 55,
            "order_id": 7114504372420,
            "refund_line_items": [{"id": 1}],
            "transactions": [],
        }
        result = select_complete_order_payload(
            [
                {"queue_id": 200, "job_type": "refund", "payload": refund},
                {"queue_id": 150, "job_type": "order", "payload": order},
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.queue_id, 150)
        self.assertEqual(
            classify_payload_shape(refund, job_type="refund"), PAYLOAD_REFUND
        )

    def test_03_latest_transaction_payment_rejected(self):
        order = _order_payload()
        txn = {
            "id": 77,
            "order_id": 7114504372420,
            "kind": "sale",
            "gateway": "cod",
            "amount": "448.00",
        }
        result = select_complete_order_payload(
            [
                {"queue_id": 300, "job_type": "payment", "payload": txn},
                {"queue_id": 250, "job_type": "create", "payload": order},
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.queue_id, 250)
        self.assertEqual(
            classify_payload_shape(txn, job_type="payment"), PAYLOAD_TRANSACTION
        )

    def test_04_newest_shopify_updated_at_wins_among_complete(self):
        older = _order_payload(updated_at="2025-01-01T00:00:00Z", total_discounts="100.00")
        newer = _order_payload(updated_at="2025-02-01T00:00:00Z", total_discounts="522.00")
        result = select_complete_order_payload(
            [
                {"queue_id": 10, "job_type": "update", "payload": newer},
                {"queue_id": 99, "job_type": "update", "payload": older},  # higher queue id, older ts
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.queue_id, 10)
        self.assertEqual(result.payload["total_discounts"], "522.00")

    def test_05_queue_id_tiebreak_when_updated_at_equal(self):
        a = _order_payload(updated_at="2025-02-01T00:00:00Z")
        b = _order_payload(updated_at="2025-02-01T00:00:00Z")
        result = select_complete_order_payload(
            [
                {"queue_id": 11, "job_type": "update", "payload": a},
                {"queue_id": 22, "job_type": "update", "payload": b},
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.queue_id, 22)

    def test_06_missing_total_discounts_not_treated_as_zero(self):
        incomplete = _order_payload()
        del incomplete["total_discounts"]
        result = select_complete_order_payload(
            [{"queue_id": 1, "job_type": "order", "payload": incomplete}],
            expected_shopify_order_id="7114504372420",
        )
        self.assertFalse(result.ok)
        self.assertEqual(result.reason, "no_complete_order_payload")
        self.assertIn("missing_total_discounts", result.candidates[0].rejection_reason)

    def test_07_missing_or_malformed_line_items(self):
        missing = _order_payload()
        del missing["line_items"]
        bad = _order_payload(line_items="not-a-list")
        empty = _order_payload(line_items=[])
        for payload, needle in (
            (missing, "missing_line_items"),
            (bad, "line_items_not_list"),
            (empty, "line_items_empty"),
        ):
            result = select_complete_order_payload(
                [{"queue_id": 1, "job_type": "order", "payload": payload}],
                expected_shopify_order_id="7114504372420",
            )
            self.assertFalse(result.ok)
            self.assertTrue(
                any(needle in (c.rejection_reason or "") for c in result.candidates),
                msg="%s not in %s" % (needle, [c.rejection_reason for c in result.candidates]),
            )

    def test_08_payload_order_id_mismatch(self):
        payload = _order_payload(id=111)
        result = select_complete_order_payload(
            [{"queue_id": 1, "job_type": "order", "payload": payload}],
            expected_shopify_order_id="7114504372420",
        )
        self.assertFalse(result.ok)
        self.assertIn("order_id_mismatch", result.candidates[0].rejection_reason)

    def test_09_ambiguous_same_updated_at_conflicting_money_fails_closed(self):
        a = _order_payload(updated_at="2025-03-01T00:00:00Z", total_discounts="100.00")
        b = _order_payload(updated_at="2025-03-01T00:00:00Z", total_discounts="200.00")
        result = select_complete_order_payload(
            [
                {"queue_id": 1, "job_type": "update", "payload": a},
                {"queue_id": 2, "job_type": "update", "payload": b},
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertFalse(result.ok)
        self.assertIn("ambiguous_complete_payloads", result.reason)

    def test_10_zero_discount_complete_order_valid(self):
        payload = _order_payload(total_discounts="0.00", discount_applications=[], line_items=[
            {"id": 1, "price": "100.00", "quantity": 1, "total_discount": "0.00"}
        ])
        result = select_complete_order_payload(
            [{"queue_id": 5, "job_type": "order", "payload": payload}],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.payload["total_discounts"], "0.00")

    def test_11_so1979_sanitized_pattern_selects_complete_order(self):
        """Sanitized reproduction of the fulfillment-over-order queue pattern."""
        complete = _order_payload(
            id=7114504372420,
            total_discounts="522.00",
            updated_at="2025-06-01T10:00:00Z",
        )
        fulfillment = _fulfillment_payload(7114504372420)
        # Highest queue id is fulfillment (the historical bug)
        result = select_complete_order_payload(
            [
                {"queue_id": 5964, "job_type": "fulfillment", "payload": fulfillment},
                {"queue_id": 5963, "job_type": "update", "payload": complete},
                {"queue_id": 5907, "job_type": "fulfillment", "payload": fulfillment},
            ],
            expected_shopify_order_id="7114504372420",
        )
        self.assertTrue(result.ok)
        self.assertEqual(result.queue_id, 5963)
        self.assertEqual(result.payload["total_discounts"], "522.00")
        self.assertEqual(result.classification, PAYLOAD_COMPLETE_ORDER)
        self.assertEqual(
            classify_payload_shape(fulfillment, job_type="fulfillment"),
            PAYLOAD_FULFILLMENT,
        )
