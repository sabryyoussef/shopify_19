# -*- coding: utf-8 -*-
"""Plain-Python tests for services/izone_finance_core.py (no Odoo, no DB).

Run from the addon root:
    python3 -m unittest discover -s tests/pure -v
This directory is intentionally NOT imported by tests/__init__.py.
"""
import importlib.util
import os
import unittest
from datetime import date

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, "..", "..", "services", "izone_finance_core.py")
_spec = importlib.util.spec_from_file_location("izone_finance_core", _CORE)
core = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(core)


class TestAmountsAndKeys(unittest.TestCase):
    def test_amount_match(self):
        r = core.amount_reconciliation(1000, "1000.004")
        self.assertEqual(r["status"], core.RECON_MATCH)
        self.assertEqual(r["difference"], 0.0)

    def test_amount_short(self):
        r = core.amount_reconciliation("1,388.80", 1250)
        self.assertEqual(r["status"], core.RECON_SHORT)
        self.assertAlmostEqual(r["difference"], 138.80)

    def test_amount_over(self):
        r = core.amount_reconciliation(100, 110.5)
        self.assertEqual(r["status"], core.RECON_OVER)
        self.assertAlmostEqual(r["difference"], -10.5)

    def test_resolve_gross_fee_net_from_paymob_accept(self):
        # Paymob Accept amount is GROSS; net = gross - fee
        am = core.resolve_paymob_amounts(amount=1000, fee_amount=25)
        self.assertAlmostEqual(am["gross"], 1000.0)
        self.assertAlmostEqual(am["fee"], 25.0)
        self.assertAlmostEqual(am["net"], 975.0)
        recon = core.amount_reconciliation(1000, am["gross"])
        self.assertEqual(recon["status"], core.RECON_MATCH)

    def test_resolve_when_only_net_and_fee_supplied(self):
        # Settlement view: net 975 + fee 25 => gross 1000 (fully paid)
        am = core.resolve_paymob_amounts(net_amount=975, fee_amount=25)
        self.assertAlmostEqual(am["gross"], 1000.0)
        self.assertAlmostEqual(am["net"], 975.0)
        self.assertEqual(core.amount_reconciliation(1000, am["gross"])["status"], core.RECON_MATCH)
        adj = core.select_adjustments(original=1000, collected=am["gross"], commission=am["fee"])
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj[0]["category"], core.CAT_PAYMOB_COMMISSION)
        self.assertEqual(adj[0]["direction"], "expense")

    def test_net_mistaken_as_collected_must_not_create_discount(self):
        # Guard: comparing net (975) directly would wrongly look like a shortfall.
        wrong = core.amount_reconciliation(1000, 975)
        self.assertEqual(wrong["status"], core.RECON_SHORT)
        am = core.resolve_paymob_amounts(amount=975, fee_amount=25, amount_is_net=True)
        self.assertAlmostEqual(am["gross"], 1000.0)
        self.assertEqual(core.amount_reconciliation(1000, am["gross"])["status"], core.RECON_MATCH)

    def test_round_half_up(self):
        self.assertEqual(core.round_money(0.125), 0.13)
        self.assertEqual(core.round_money("2.675"), 2.68)

    def test_idempotency_key_stable_and_strict(self):
        self.assertEqual(core.make_idempotency_key("Paymob", "TXN", 123), "paymob:txn:123")
        self.assertEqual(
            core.make_idempotency_key("paymob", "txn", "123"),
            core.make_idempotency_key("PAYMOB", "Txn", 123),
        )
        with self.assertRaises(ValueError):
            core.make_idempotency_key("paymob", None)
        with self.assertRaises(ValueError):
            core.make_idempotency_key("paymob", "  ")
        long_key = core.make_idempotency_key("x" * 300)
        self.assertLessEqual(len(long_key), 180)
        self.assertEqual(long_key, core.make_idempotency_key("x" * 300))

    def test_to_float(self):
        self.assertEqual(core.to_float(None), 0.0)
        self.assertEqual(core.to_float("abc", default=None), None)
        self.assertEqual(core.to_float(True), 0.0)
        self.assertEqual(core.to_float(float("nan")), 0.0)


class TestOrderMatching(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(core.normalize_order_ref("#1001"), "1001")
        self.assertEqual(core.normalize_order_ref("  SO-77 "), "so-77")
        self.assertEqual(core.normalize_order_ref(None), "")
        self.assertEqual(core.normalize_order_ref("False"), "")

    def test_candidates_from_mirror_row(self):
        refs = core.paymob_candidate_refs({"merchant_order_id": "#1001", "paymob_order_id": 555})
        self.assertEqual(refs, ["1001", "555"])

    def test_parse_merchant_from_nested_order(self):
        payload = {"order": {"merchant_order_id": "rABCDEFGHIJKLMNOPQRSTUVWXYZ"}}
        self.assertEqual(
            core.parse_paymob_merchant_order_id(payload),
            "rABCDEFGHIJKLMNOPQRSTUVWXYZ",
        )
        self.assertEqual(
            core.paymob_merchant_matching_refs(None, payload),
            ["rabcdefghijklmnopqrstuvwxyz"],
        )
        self.assertNotIn(
            "555",
            core.paymob_merchant_matching_refs(None, {"paymob_order_id": 555}),
        )

    def test_exact_match_only(self):
        index = {"1001": [7], "1002": [8, 9]}
        self.assertEqual(core.match_order_candidates(["1001"], index), (7, "matched:1001"))
        self.assertEqual(core.match_order_candidates(["1002"], index), (None, "ambiguous:1002"))
        self.assertEqual(core.match_order_candidates(["100"], index), (None, "unmatched"))
        # first candidate unmatched, second matches
        self.assertEqual(core.match_order_candidates(["x", "1001"], index)[0], 7)


class TestAdjustmentSelection(unittest.TestCase):
    def test_paymob_discount_category_a(self):
        adj = core.select_adjustments(original=1000, collected=950)
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj[0]["category"], core.CAT_PAYMOB_DISCOUNT)
        self.assertEqual(adj[0]["direction"], "clearing")
        self.assertAlmostEqual(adj[0]["amount"], 50.0)

    def test_over_collection_is_review_only(self):
        adj = core.select_adjustments(original=1000, collected=1010)
        self.assertEqual(adj[0]["direction"], "review")

    def test_exact_amount_no_adjustment(self):
        self.assertEqual(core.select_adjustments(original=1000, collected=1000), [])

    def test_gross_match_with_fee_is_commission_only(self):
        adj = core.select_adjustments(original=1000, collected=1000, commission=25)
        self.assertEqual(len(adj), 1)
        self.assertEqual(adj[0]["category"], core.CAT_PAYMOB_COMMISSION)
        self.assertEqual(adj[0]["direction"], "expense")
        self.assertAlmostEqual(adj[0]["amount"], 25.0)

    def test_commission_category_b(self):
        adj = core.select_adjustments(commission=-27.5)
        self.assertEqual(adj[0]["category"], core.CAT_PAYMOB_COMMISSION)
        self.assertEqual(adj[0]["direction"], "expense")
        self.assertAlmostEqual(adj[0]["amount"], 27.5)

    def test_commission_already_modeled_is_skipped(self):
        adj = core.select_adjustments(commission=27.5, fee_already_modeled=True)
        self.assertEqual(adj[0]["direction"], "skip_already_modeled")

    def test_explicit_paymob_discount_is_not_the_fee(self):
        """543590577 shape: discount 49.50 once, fee 21.04 as expense, not net."""
        payload = {
            "discount_details": [
                {
                    "discount_amount_cents": 4950,
                    "original_amount_cents": 99000,
                    "after_discount_amount_cents": 94050,
                    "discount": 669,
                }
            ]
        }
        parsed = core.parse_paymob_discount_details(payload)
        self.assertTrue(parsed["explicit"])
        self.assertAlmostEqual(parsed["order_amount"], 990.0)
        self.assertAlmostEqual(parsed["discount"], 49.50)
        self.assertAlmostEqual(parsed["amount_paid"], 940.50)
        adj = core.select_adjustments(
            original=990,
            collected=940.50,
            commission=21.04,
            paymob_discount=parsed["discount"],
            discount_already_on_order=False,
        )
        cats = [item["category"] for item in adj]
        self.assertEqual(cats, [core.CAT_PAYMOB_DISCOUNT, core.CAT_PAYMOB_COMMISSION])
        self.assertAlmostEqual(adj[0]["amount"], 49.50)
        self.assertEqual(adj[0]["direction"], "clearing")
        self.assertAlmostEqual(adj[1]["amount"], 21.04)
        self.assertEqual(adj[1]["direction"], "expense")
        self.assertNotAlmostEqual(adj[0]["amount"], 21.04)

    def test_no_paymob_discount_creates_no_credit_when_amounts_match(self):
        self.assertFalse(core.parse_paymob_discount_details({})["explicit"])
        self.assertEqual(
            core.select_adjustments(original=1000, collected=1000, commission=21.04, paymob_discount=0.0),
            core.select_adjustments(original=1000, collected=1000, commission=21.04),
        )
        adj = core.select_adjustments(original=1000, collected=1000, commission=21.04, paymob_discount=0.0)
        self.assertEqual([item["category"] for item in adj], [core.CAT_PAYMOB_COMMISSION])

    def test_discount_already_on_order_is_not_credited_again(self):
        self.assertTrue(core.paymob_discount_already_on_order(940.50, 940.50, 49.50))
        adj = core.select_adjustments(
            original=940.50,
            collected=940.50,
            commission=21.04,
            paymob_discount=49.50,
            discount_already_on_order=True,
        )
        self.assertEqual([item["category"] for item in adj], [core.CAT_PAYMOB_COMMISSION])

    def test_explicit_zero_discount_does_not_invent_a_gap_credit(self):
        adj = core.select_adjustments(
            original=1000, collected=950, commission=10, paymob_discount=0.0
        )
        self.assertEqual([item["category"] for item in adj], [core.CAT_PAYMOB_COMMISSION])

    def test_generic_gap_remains_when_discount_is_absent(self):
        adj = core.select_adjustments(original=1000, collected=950, commission=10)
        self.assertEqual(adj[0]["category"], core.CAT_PAYMOB_DISCOUNT)
        self.assertAlmostEqual(adj[0]["amount"], 50.0)
        self.assertEqual(adj[1]["direction"], "expense")

    def test_full_refund_ceiling_is_amount_paid_not_order_or_net(self):
        refund = core.customer_refund_amount(
            990,
            order_amount=990,
            amount_paid=940.50,
            paymob_discount=49.50,
            paymob_fee=21.04,
        )
        self.assertAlmostEqual(refund, 940.50)
        self.assertNotAlmostEqual(refund, 990.0)
        self.assertNotAlmostEqual(refund, 919.46)

    def test_partial_refund_uses_paid_basis_not_net(self):
        refund = core.customer_refund_amount(
            198,
            order_amount=990,
            amount_paid=940.50,
            paymob_discount=49.50,
            paymob_fee=21.04,
        )
        self.assertAlmostEqual(refund, 188.10)
        self.assertNotAlmostEqual(refund, 198 - 21.04)

    def test_shopify_discount_refund_is_unchanged(self):
        self.assertAlmostEqual(
            core.customer_refund_amount(80, order_amount=100, amount_paid=100, paymob_discount=0, paymob_fee=5),
            80.0,
        )
        self.assertAlmostEqual(core.customer_refund_amount(80), 80.0)

    def test_shipping_diff_category_c(self):
        adj = core.select_adjustments(expected_shipping=70, actual_shipping=85)
        self.assertEqual(adj[0]["category"], core.CAT_SHIPPING_DIFF)
        self.assertEqual(adj[0]["direction"], "cost_increase")
        self.assertAlmostEqual(adj[0]["amount"], 15.0)
        adj = core.select_adjustments(expected_shipping=70, actual_shipping=60)
        self.assertEqual(adj[0]["direction"], "cost_decrease")
        self.assertEqual(core.select_adjustments(expected_shipping=70, actual_shipping=70), [])


class TestShipmentOutcome(unittest.TestCase):
    def test_normalize(self):
        self.assertEqual(core.normalize_shipment_outcome("Delivered"), core.OUTCOME_DELIVERED)
        self.assertEqual(core.normalize_shipment_outcome("RTS"), core.OUTCOME_RETURNED)
        self.assertEqual(core.normalize_shipment_outcome("attempted-delivery"), core.OUTCOME_FAILED)
        self.assertEqual(core.normalize_shipment_outcome(None, ""), core.OUTCOME_UNKNOWN)
        # most final wins
        self.assertEqual(core.normalize_shipment_outcome("in_transit", "returned"), core.OUTCOME_RETURNED)
        self.assertEqual(core.normalize_shipment_outcome("failed", "delivered"), core.OUTCOME_DELIVERED)

    def test_delivered_never_credits_shipping(self):
        r = core.undelivered_shipping_treatment(core.OUTCOME_DELIVERED, 70, True)
        self.assertEqual(r["action"], "none")

    def test_failed_attempt_is_not_terminal(self):
        r = core.undelivered_shipping_treatment(core.OUTCOME_FAILED, 70, True, policy=core.POLICY_DRAFT_CREDIT_NOTE)
        self.assertEqual(r["action"], "none")

    def test_returned_flag_only_default(self):
        r = core.undelivered_shipping_treatment(core.OUTCOME_RETURNED, 70, True)
        self.assertEqual((r["action"], r["amount"]), ("flag", 70.0))

    def test_returned_draft_credit_note_policy(self):
        r = core.undelivered_shipping_treatment(
            core.OUTCOME_REJECTED, 70, True, policy=core.POLICY_DRAFT_CREDIT_NOTE
        )
        self.assertEqual((r["action"], r["amount"]), ("draft_credit_note", 70.0))

    def test_cancelled_without_invoice(self):
        r = core.undelivered_shipping_treatment(core.OUTCOME_CANCELLED, 70, False)
        self.assertEqual(r["action"], "none")

    def test_already_credited_shipping_not_duplicated(self):
        r = core.undelivered_shipping_treatment(
            core.OUTCOME_RETURNED, 70, True, existing_shipping_credit=70, policy=core.POLICY_DRAFT_CREDIT_NOTE
        )
        self.assertEqual(r["action"], "none")
        r = core.undelivered_shipping_treatment(
            core.OUTCOME_RETURNED, 70, True, existing_shipping_credit=20, policy=core.POLICY_DRAFT_CREDIT_NOTE
        )
        self.assertAlmostEqual(r["amount"], 50.0)

    def test_collected_cash_goes_to_review(self):
        r = core.undelivered_shipping_treatment(
            core.OUTCOME_RETURNED, 70, True, collected=True, policy=core.POLICY_DRAFT_CREDIT_NOTE
        )
        self.assertEqual(r["action"], "flag")

    def test_unknown_policy(self):
        with self.assertRaises(ValueError):
            core.undelivered_shipping_treatment(core.OUTCOME_RETURNED, 70, True, policy="post_it")


class TestGiftBox(unittest.TestCase):
    COMPONENTS = [("choc", 2), ("card", 1), ("ribbon", 0.5)]

    def test_one_box(self):
        req = core.component_requirements(1, self.COMPONENTS)
        self.assertEqual(dict(req), {"choc": 2.0, "card": 1.0, "ribbon": 0.5})

    def test_multiple_boxes_multiply(self):
        req = core.component_requirements(3, self.COMPONENTS)
        self.assertEqual(dict(req), {"choc": 6.0, "card": 3.0, "ribbon": 1.5})

    def test_duplicate_component_lines_sum(self):
        req = core.component_requirements(2, [("choc", 1), ("choc", 2)])
        self.assertEqual(dict(req), {"choc": 6.0})

    def test_invalid_quantities(self):
        with self.assertRaises(ValueError):
            core.component_requirements(-1, self.COMPONENTS)
        with self.assertRaises(ValueError):
            core.component_requirements(1, [("choc", 0)])

    def test_insufficient_stock(self):
        req = core.component_requirements(3, self.COMPONENTS)
        shortages = core.check_component_availability(req, {"choc": 5, "card": 10, "ribbon": 2})
        self.assertEqual(shortages, [("choc", 6.0, 5.0, 1.0)])
        self.assertEqual(core.check_component_availability(req, {"choc": 6, "card": 3, "ribbon": 1.5}), [])

    def test_kit_available_qty(self):
        self.assertEqual(core.kit_available_qty(self.COMPONENTS, {"choc": 7, "card": 10, "ribbon": 1}), 2.0)
        self.assertEqual(core.kit_available_qty(self.COMPONENTS, {"choc": -3, "card": 10, "ribbon": 1}), 0.0)
        self.assertEqual(core.kit_available_qty([], {}), 0.0)


class TestHistoricalImport(unittest.TestCase):
    SALES = (
        "source_ref,date,amount,order_name\n"
        "S-1,2026-08-31,100,#1\n"
        "S-2,2026-09-01,200,#2\n"
        "S-3,30/09/2026,300,#3\n"
        "S-4,2026-10-01,400,#4\n"
        "S-1,2026-08-01,999,#dup\n"
        ",2026-08-01,5,#noref\n"
        "S-5,not-a-date,5,#bad\n"
        "S-6,2026-01-15,abc,#badamount\n"
    )

    def test_period_split(self):
        self.assertEqual(core.period_for_date("2026-08-31"), core.PERIOD_HISTORICAL)
        self.assertEqual(core.period_for_date("2025-01-01"), core.PERIOD_HISTORICAL)
        self.assertEqual(core.period_for_date("2026-09-01"), core.PERIOD_SEPTEMBER)
        self.assertEqual(core.period_for_date("2026-09-30T23:59:59"), core.PERIOD_SEPTEMBER)
        self.assertEqual(core.period_for_date("2026-10-01"), core.PERIOD_OUT_OF_SCOPE)
        self.assertIsNone(core.period_for_date("09/30/2026"))  # ambiguous US format rejected

    def test_parse_validates_and_dedupes_in_file(self):
        parsed = core.parse_import_csv(self.SALES, core.IMPORT_KIND_SALE, "legacy")
        self.assertEqual([r["source_ref"] for r in parsed["rows"]], ["S-1", "S-2", "S-3", "S-4"])
        errors = sorted(e["error"] for e in parsed["errors"])
        self.assertEqual(
            errors,
            ["duplicate source_ref in file", "invalid amount", "invalid date", "missing source_ref"],
        )

    def test_missing_columns(self):
        parsed = core.parse_import_csv("ref,date\n1,2026-01-01\n", core.IMPORT_KIND_EXPENSE, "x")
        self.assertEqual(parsed["missing_columns"], ["source_ref", "amount", "expense_account_code"])

    def test_plan_rerun_is_safe(self):
        parsed = core.parse_import_csv(self.SALES, core.IMPORT_KIND_SALE, "legacy")
        first = core.plan_import(parsed["rows"], existing_keys=[])
        self.assertEqual(len(first["create"]), 3)
        self.assertEqual(len(first["out_of_period"]), 1)  # October row
        # simulate rerun after creating the first batch
        second = core.plan_import(parsed["rows"], existing_keys=[r["key"] for r in first["create"]])
        self.assertEqual(len(second["create"]), 0)
        self.assertEqual(len(second["duplicate"]), 3)

    def test_period_filter_and_summary(self):
        parsed = core.parse_import_csv(self.SALES, core.IMPORT_KIND_SALE, "legacy")
        sept = core.plan_import(parsed["rows"], [], period_filter=core.PERIOD_SEPTEMBER)
        self.assertEqual([r["source_ref"] for r in sept["create"]], ["S-2", "S-3"])
        summary = core.summarize_import(sept, parsed["errors"])
        self.assertEqual(summary["by_period"][core.PERIOD_SEPTEMBER], {"count": 2, "amount": 500.0})
        self.assertEqual(summary["errors"], 4)

    def test_key_includes_kind_and_source(self):
        self.assertNotEqual(
            core.import_row_key("sale", "legacy", "1"), core.import_row_key("expense", "legacy", "1")
        )
        self.assertNotEqual(
            core.import_row_key("sale", "legacy", "1"), core.import_row_key("sale", "other", "1")
        )
        with self.assertRaises(ValueError):
            core.import_row_key("refund", "legacy", "1")

    def test_expense_requires_account(self):
        text = "source_ref,date,amount,expense_account_code\nE-1,2026-08-02,50,\nE-2,2026-08-02,60,6100\n"
        parsed = core.parse_import_csv(text, core.IMPORT_KIND_EXPENSE, "legacy")
        self.assertEqual([r["source_ref"] for r in parsed["rows"]], ["E-2"])
        self.assertEqual(parsed["errors"][0]["error"], "missing expense_account_code")


class TestClosingInventory(unittest.TestCase):
    def test_normalize_sku(self):
        self.assertEqual(core.normalize_sku("  ab  12 "), "AB 12")
        self.assertEqual(core.normalize_sku(None), "")

    def test_duplicates(self):
        self.assertEqual(core.detect_duplicate_skus(["a", "A ", "b", None, ""]), ["A"])

    def test_sku_index_excludes_odoo_duplicates(self):
        index, dups = core.build_sku_index([(1, "A"), (2, "a"), (3, "B"), (4, "")])
        self.assertEqual(index, {"B": 3})
        self.assertEqual(dups, ["A"])

    def test_plan(self):
        index, dups = core.build_sku_index([(1, "A"), (2, "a"), (3, "B"), (5, "C")])
        rows = [
            {"line": 2, "sku": "b", "qty": "10"},
            {"line": 3, "sku": "C", "qty": "4"},
            {"line": 4, "sku": "Z", "qty": "1"},
            {"line": 5, "sku": "A", "qty": "1"},
            {"line": 6, "sku": "D", "qty": "1"},
            {"line": 7, "sku": "d", "qty": "2"},
            {"line": 8, "sku": "", "qty": "2"},
            {"line": 9, "sku": "B2", "qty": "-1"},
        ]
        plan = core.plan_inventory_adjustments(rows, index, {3: 7.0, 5: 4.0}, dups)
        self.assertEqual([(e["sku"], e["adjustment_qty"]) for e in plan["adjust"]], [("B", 3.0)])
        self.assertEqual([e["sku"] for e in plan["no_change"]], ["C"])
        self.assertEqual([e["sku"] for e in plan["unknown_sku"]], ["Z"])
        self.assertEqual([e["sku"] for e in plan["duplicate_in_odoo"]], ["A"])
        self.assertEqual([e["sku"] for e in plan["duplicate_in_report"]], ["D", "D"])
        self.assertEqual(len(plan["invalid"]), 2)

    def test_parse_inventory_csv(self):
        parsed = core.parse_inventory_csv("SKU,Qty,Name\nA,1,x\n")
        self.assertEqual(parsed["rows"][0]["sku"], "A")
        self.assertEqual(core.parse_inventory_csv("code,count\n")["missing_columns"], ["sku", "qty"])


if __name__ == "__main__":
    unittest.main()
