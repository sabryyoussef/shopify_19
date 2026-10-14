# -*- coding: utf-8 -*-
"""Plain-Python tests for payout membership classification."""
import importlib.util
import os
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, "..", "..", "services", "paymob_payout_membership.py")
_spec = importlib.util.spec_from_file_location("paymob_payout_membership", _CORE)
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


def _member(txn, **extra):
    values = {
        "paymob_transaction_id": txn,
        "sale_order_id": False,
        "is_refund": False,
        "is_chargeback": False,
        "resolution": "",
        "resolution_reason": "",
        "settlement_base": 10.0,
        "fee_amount": 1.0,
    }
    values.update(extra)
    return values


class TestPayoutMembership(unittest.TestCase):
    def test_partial_match_does_not_clear_the_payout(self):
        members = [
            _member(1, sale_order_id=11, settlement_base=1054.0),
            _member(2, settlement_base=10.0),
            _member(3, sale_order_id=33, settlement_base=940.5),
            _member(4, settlement_base=49200.0),
        ]
        before = [dict(row) for row in members]
        classified = core.classified_members(members)
        self.assertEqual([row["paymob_transaction_id"] for row in classified], [1, 3])
        self.assertEqual(members, before)
        self.assertIn("unresolved members: 2, 4", core.posting_block_reason(members, 4))

    def test_only_matched_members_are_classified(self):
        sale = _member(1, sale_order_id=11)
        refund = _member(2, sale_order_id=22, is_refund=True)
        chargeback = _member(3, sale_order_id=33, is_chargeback=True)
        unknown = _member(4)
        self.assertEqual(core.classify_member(sale), "matched_sale")
        self.assertEqual(core.classify_member(refund), "matched_refund")
        self.assertEqual(core.classify_member(chargeback), "matched_chargeback")
        self.assertEqual(core.classify_member(unknown), "unresolved")
        ready = core.classified_members([sale, refund, chargeback, unknown])
        self.assertEqual(len(ready), 3)
        self.assertEqual(unknown["settlement_base"], 10.0)

    def test_unknown_member_blocks_posting(self):
        members = [_member(1, sale_order_id=1), _member(2)]
        self.assertTrue(core.posting_block_reason(members, 2))
        self.assertEqual(core.classify_member(_member(2, is_refund=True)), "unresolved")
        self.assertEqual(core.classify_member(_member(3, is_chargeback=True)), "unresolved")

    def test_documented_exclusion_and_adjustment_are_classified(self):
        excluded = _member(9, resolution="excluded", resolution_reason="duplicate capture")
        bare = _member(9, resolution="excluded")
        adjustment = _member(
            8,
            resolution="non_order_adjustment",
            resolution_reason="Paymob subscription is not an order",
        )
        self.assertEqual(core.classify_member(excluded), "excluded")
        self.assertEqual(core.classify_member(bare), "unresolved")
        self.assertEqual(core.classify_member(adjustment), "non_order_adjustment")
        self.assertEqual(core.posting_block_reason([excluded], 1), "")

    def test_deposit_is_not_part_of_paymob_net(self):
        net = core.calculated_payout_net({
            "gross": 5730.55,
            "fees": 161.73,
            "transfer_fee": 3.00,
            "deposit": 7.50,
        })
        self.assertAlmostEqual(net, 5565.82, places=2)

    def test_count_mismatch_blocks_posting(self):
        reason = core.posting_block_reason([_member(1, sale_order_id=1)], 4)
        self.assertIn("membership count", reason)

    def _pos(self, **extra):
        payload = {
            "success": True,
            "pending": False,
            "is_refund": False,
            "is_void": False,
            "is_voided": False,
            "api_source": "MPOS",
            "integration_type": "in_store",
            "terminal_id": 954813,
            "order": {"api_source": "MPOS", "merchant_order_id": None, "items": []},
        }
        payload.update(extra)
        return payload

    def test_in_store_card_sale_needs_no_shopify_or_pos_order(self):
        self.assertTrue(core.is_proven_in_store_card_sale(self._pos()))
        self.assertEqual(
            core.classify_member(_member(543465847, in_store_card_sale=True)),
            "in_store_card_sale",
        )
        self.assertEqual(core.posting_block_reason([_member(1, in_store_card_sale=True)], 1), "")

    def test_shopify_payload_is_not_direct_card_revenue(self):
        shopify = self._pos(api_source="OTHER", integration_type="online", terminal_id=None)
        shopify["order"] = {"api_source": "SHOPIFY", "merchant_order_id": "pay-1"}
        self.assertFalse(core.is_proven_in_store_card_sale(shopify))
        self.assertEqual(core.classify_member(_member(1, sale_order_id=11)), "matched_sale")

    def test_null_merchant_order_alone_is_not_a_card_sale(self):
        self.assertFalse(core.is_proven_in_store_card_sale(self._pos(api_source="OTHER", terminal_id=None)))

    def test_failed_pending_refund_and_void_create_no_card_revenue(self):
        self.assertFalse(core.is_proven_in_store_card_sale(self._pos(success=False)))
        self.assertFalse(core.is_proven_in_store_card_sale(self._pos(pending=True)))
        self.assertFalse(core.is_proven_in_store_card_sale(self._pos(is_refund=True)))
        self.assertFalse(core.is_proven_in_store_card_sale(self._pos(is_void=True)))
        self.assertFalse(core.is_proven_in_store_card_sale(self._pos(is_voided=True)))
