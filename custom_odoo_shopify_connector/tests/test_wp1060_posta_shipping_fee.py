# -*- coding: utf-8 -*-
"""WP1060 Posta shipping fee — odoo_test only."""
from odoo.tests import tagged

from .test_izone_finance import IzoneFinanceCommon


@tagged("post_install", "-at_install", "izone_finance", "wp1060_posta")
class TestWp1060PostaShippingFee(IzoneFinanceCommon):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if not cls.config.shipping_expense_account_id:
            cls.acc_ship_exp = cls.env["account.account"].create(
                {"code": "IZ6104B", "name": "Shipping expense WP1060", "account_type": "expense"}
            )
        if not cls.config.shipping_payable_account_id:
            cls.acc_ship_pay = cls.env["account.account"].create(
                {"code": "IZ2105B", "name": "Carrier payable WP1060", "account_type": "liability_current"}
            )
        cls.acc_cod = cls.env["account.account"].create(
            {"code": "IZCOD01", "name": "COD clearing test", "account_type": "asset_current"}
        )
        cls.acc_prepaid = cls.env["account.account"].create(
            {"code": "IZPRE01", "name": "Prepaid clearing test", "account_type": "asset_current"}
        )
        cls.journal_cod = cls.env["account.journal"].create(
            {
                "name": "COD Test",
                "code": "IZCOD",
                "type": "bank",
                "default_account_id": cls.acc_cod.id,
            }
        )
        cls.config.write(
            {
                "cod_collection_account_id": cls.acc_cod.id,
                "shopify_prepaid_collection_account_id": cls.acc_prepaid.id,
                "shipping_expense_account_id": cls.config.shipping_expense_account_id.id
                or cls.acc_ship_exp.id,
                "shipping_payable_account_id": cls.config.shipping_payable_account_id.id
                or cls.acc_ship_pay.id,
                "adjustment_journal_id": cls.config.adjustment_journal_id.id or cls.journal_misc.id,
                "auto_post_posta_shipping_fees": False,
            }
        )
        cls.gateway_cod = cls.env["shopify.payment.gateway"].create(
            {
                "name": "COD",
                "payment_code": "cash_on_delivery",
                "gateway_type": "cod",
                "instance_id": cls.store.id,
                "odoo_journal_id": cls.journal_cod.id,
            }
        )
        cls.gateway_paymob = cls.env["shopify.payment.gateway"].create(
            {
                "name": "Paymob",
                "payment_code": "paymob",
                "gateway_type": "online",
                "instance_id": cls.store.id,
            }
        )

    def test_cod_fee_50_idempotent_draft_entry(self):
        order = self._order(
            "WP1060-COD",
            price=950.0,
            shipping=0.0,
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-TRK-1",
        )
        inv_total_before = order.invoice_ids[0].amount_total
        Ship = self.env["shopify.shipping.cost.line"]
        line = Ship.record_posta_shipping_fee(
            {"shipment_ref": "WP1060-TRK-1", "actual_fee": 50.0, "gross_collected": 1000.0}
        )
        self.assertEqual(line.sale_order_id, order)
        adj = line.posta_fee_adjustment_id
        self.assertEqual(adj.category, "posta_shipping_fee")
        self.assertEqual(adj.direction, "posta_fee_expense")
        self.assertFalse(adj.move_id)
        dup = Ship.record_posta_shipping_fee(
            {"shipment_ref": "WP1060-TRK-1", "actual_fee": 50.0}
        )
        self.assertEqual(dup, line)
        self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 0)
        adj.action_generate_document()
        move = adj.move_id
        self.assertTrue(move)
        self.assertEqual(move.state, "draft")
        self.assertEqual(order.invoice_ids[0].amount_total, inv_total_before)
        self.assertEqual(
            move.line_ids.filtered(lambda l: l.debit).account_id,
            self.config.shipping_expense_account_id,
        )
        self.assertEqual(
            move.line_ids.filtered(lambda l: l.credit).account_id,
            self.acc_cod,
        )

    def test_scenario_c_skipped(self):
        order = self._order(
            "WP1060-C",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-TRK-C",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {
                "shipment_ref": "WP1060-TRK-C",
                "actual_fee": 50.0,
                "fee_already_settled": True,
            }
        )
        adj = line.posta_fee_adjustment_id
        self.assertEqual(adj.state, "skipped")
        adj.action_generate_document()
        self.assertFalse(adj.move_id)

    def test_prepaid_clearing_account(self):
        order = self._order(
            "WP1060-PRE",
            shopify_payment_gateway="paymob",
            posta_tracking_ref="WP1060-TRK-P",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "WP1060-TRK-P", "actual_fee": 50.0}
        )
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        move = adj.move_id
        self.assertTrue(move)
        credit = move.line_ids.filtered(lambda l: l.credit).account_id
        self.assertEqual(credit, self.config.paymob_clearing_account_id)

    def test_shipping_diff_unchanged(self):
        order = self._order(
            "WP1060-DIFF",
            shipping=50.0,
            posta_tracking_ref="WP1060-TRK-D",
        )
        line = self.env["shopify.shipping.cost.line"].record_actual_shipping_cost(
            {"shipment_ref": "WP1060-TRK-D", "actual_fee": 65.0}
        )
        self.assertEqual(line.adjustment_id.category, "shipping_diff")
        self.assertFalse(line.posta_fee_adjustment_id)

    def test_scenario_b_accrued_payable(self):
        self._order(
            "WP1060-ACC",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-TRK-ACC",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {
                "shipment_ref": "WP1060-TRK-ACC",
                "actual_fee": 45.0,
                "expense_accrued": True,
            }
        )
        adj = line.posta_fee_adjustment_id
        self.assertEqual(adj.direction, "posta_fee_accrual")
        adj.action_generate_document()
        move = adj.move_id
        self.assertEqual(
            move.line_ids.filtered(lambda l: l.debit).account_id,
            self.config.shipping_payable_account_id,
        )

    def test_negative_fee_correction_review(self):
        self._order(
            "WP1060-NEG",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-TRK-NEG",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {"shipment_ref": "WP1060-TRK-NEG", "actual_fee": -25.0}
        )
        adj = line.posta_fee_adjustment_id
        self.assertEqual(adj.state, "review")
        adj.action_generate_document()
        self.assertFalse(adj.move_id)

    def test_concurrent_duplicate_does_not_double_move(self):
        self._order(
            "WP1060-CONC",
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-TRK-CONC",
        )
        Ship = self.env["shopify.shipping.cost.line"]
        line = Ship.record_posta_shipping_fee(
            {"shipment_ref": "WP1060-TRK-CONC", "actual_fee": 50.0}
        )
        adj = line.posta_fee_adjustment_id
        adj.action_generate_document()
        move1 = adj.move_id
        Ship.record_posta_shipping_fee(
            {"shipment_ref": "WP1060-TRK-CONC", "actual_fee": 50.0}
        )
        adj.action_generate_document()
        self.assertEqual(adj.move_id, move1)
        self.assertEqual(len(self._moves_for_key(adj.idempotency_key)), 1)

    def test_mock_settlement_batch_two_shipments(self):
        self._order(
            "MOCK-BATCH-ORD-A",
            price=950.0,
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="MOCK-BATCH-A",
        )
        self._order(
            "MOCK-BATCH-ORD-B",
            price=470.0,
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="MOCK-BATCH-B",
        )
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        batch = Batch.ingest_mock_batch("mock_settlement_week_20261125")
        batch.action_process_allocations()
        adjs = batch.line_ids.mapped("shipping_cost_id").mapped("posta_fee_adjustment_id").filtered(
            lambda a: a and a.state in ("draft", "error", "pending_config")
        )
        adjs.action_generate_document()
        adjs.mapped("move_id").filtered(lambda m: m and m.state == "draft").action_post()
        batch.invalidate_recordset()
        self.assertIn(batch.state, ("done", "allocated"))
        lines = self.env["shopify.shipping.cost.line"].search(
            [("shipment_ref", "in", ["MOCK-BATCH-A", "MOCK-BATCH-B"])]
        )
        self.assertEqual(len(lines), 2)
        self.assertTrue(all(l.posta_fee_adjustment_id for l in lines))

    def test_settlement_rounding_mismatch_review(self):
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        batch = Batch.ingest_mock_batch("mock_settlement_rounding_review")
        self.assertEqual(batch.state, "review")

    def test_cod_net_vs_gross_on_line(self):
        self._order(
            "WP1060-NET",
            price=950.0,
            shopify_payment_gateway="cash_on_delivery",
            posta_tracking_ref="WP1060-TRK-NET",
        )
        line = self.env["shopify.shipping.cost.line"].record_posta_shipping_fee(
            {
                "shipment_ref": "WP1060-TRK-NET",
                "actual_fee": 50.0,
                "gross_collected": 1000.0,
                "net_collected": 950.0,
            }
        )
        self.assertAlmostEqual(line.posta_gross_collected, 1000.0)
        self.assertAlmostEqual(line.posta_net_collected, 950.0)