# -*- coding: utf-8 -*-
"""Payout membership checks. Rolled back. Uses synthetic payouts only."""
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "paymob_payout_membership")
class TestPaymobPayoutMembership(TransactionCase):
    def _order(self, name):
        partner = self.env["res.partner"].create({"name": "Membership %s" % name})
        return self.env["sale.order"].create({
            "partner_id": partner.id,
            "name": name,
        })

    def _payout(self, orders):
        payout = self.env["shopify.paymob.payout"].create({
            "paymob_transfer_id": 990151256,
            "status": "Successful",
            "transaction_count": 4,
            "amount_gross": 100.0,
            "amount_fees": 0.0,
            "amount_refund": 0.0,
            "amount_chargeback": 0.0,
            "transfer_fee": 0.0,
            "amount_subscription": 0.0,
            "amount_net": 100.0,
        })
        amounts = (1054.0, 10.0, 940.5, 49200.0)
        for index, amount in enumerate(amounts, start=1):
            self.env["shopify.paymob.payout.line"].create({
                "payout_id": payout.id,
                "paymob_transaction_id": 880000000 + index,
                "sale_order_id": orders[index - 1].id if orders[index - 1] else False,
                "settlement_base": amount,
                "fee_amount": index,
                "discount_amount": 0.0,
            })
        return payout

    def test_two_of_four_matches_do_not_clear_amounts_or_post(self):
        first = self._order("MBR-1")
        third = self._order("MBR-3")
        payout = self._payout([first, False, third, False])
        before = [
            (line.paymob_transaction_id, line.settlement_base, line.fee_amount, line.sale_order_id.id)
            for line in payout.line_ids.sorted("paymob_transaction_id")
        ]
        classes = payout.line_ids.sorted("paymob_transaction_id").mapped("membership_class")
        self.assertEqual(classes, ["matched_sale", "unresolved", "matched_sale", "unresolved"])
        with self.assertRaises(UserError):
            payout.action_post_batch_settlement()
        after = [
            (line.paymob_transaction_id, line.settlement_base, line.fee_amount, line.sale_order_id.id)
            for line in payout.line_ids.sorted("paymob_transaction_id")
        ]
        self.assertEqual(after, before)
        self.assertFalse(payout.account_move_id)
        unresolved = payout.line_ids.filtered(lambda line: line.membership_class == "unresolved")
        self.assertEqual(len(unresolved), 2)
        self.assertTrue(all(line.settlement_base for line in unresolved))

    def test_linker_is_idempotent_and_later_exact_match_does_not_duplicate(self):
        held = self._order("MBR-HELD")
        later = self._order("MBR-LATER")
        payout = self._payout([held, False, False, False])
        payout.transaction_count = 4
        open_line = payout.line_ids.filtered(lambda line: line.paymob_transaction_id == 880000002)
        self.assertFalse(open_line.sale_order_id)
        account = self.env["paymob.sync.account"].create({
            "name": "Membership mirror",
            "use_mock_api": True,
        })
        self.env["paymob.sync.transaction"].create({
            "account_id": account.id,
            "paymob_id": open_line.paymob_transaction_id,
            "merchant_order_id": "exact-payment-mbr-later",
            "transaction_date": "2026-10-01 00:00:00",
            "amount": 10.0,
        })
        self.env["shopify.external.payment"].create({
            "sale_order_id": later.id,
            "external_payment_id": "exact-payment-mbr-later",
            "kind": "sale",
            "status": "success",
        })
        held_before = held.write_date
        payout._link_known_orders()
        payout._link_known_orders()
        open_line.invalidate_recordset()
        self.assertEqual(open_line.sale_order_id, later)
        self.assertEqual(len(payout.line_ids), 4)
        self.assertEqual(
            len(payout.line_ids.filtered(lambda line: line.sale_order_id == later)),
            1,
        )
        held_line = payout.line_ids.filtered(lambda line: line.sale_order_id == held)
        self.assertEqual(len(held_line), 1)
        self.assertEqual(held.write_date, held_before)
        self.assertEqual(open_line.settlement_base, 10.0)

    def test_pending_and_denied_block_even_when_members_match(self):
        orders = [self._order("MBR-P%s" % index) for index in range(4)]
        payout = self._payout(orders)
        payout.transaction_count = 4
        payout.status = "Pending"
        with self.assertRaises(UserError):
            payout.action_post_batch_settlement()
        self.assertFalse(payout.account_move_id)
        payout.status = "Denied by Bank"
        with self.assertRaises(UserError):
            payout.action_post_batch_settlement()
        self.assertFalse(payout.account_move_id)
