# -*- coding: utf-8 -*-
"""Pure-python tests for services/queue_line_guard.py.

Run: python3 -m unittest discover -s tests/pure
"""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "queue_line_guard.py")
_spec = importlib.util.spec_from_file_location("queue_line_guard", os.path.abspath(_PATH))
guard = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(guard)


class _Diag:
    def __init__(self, name):
        self.constraint_name = name


class _PgError(Exception):
    def __init__(self, pgcode, constraint):
        super().__init__("err")
        self.pgcode = pgcode
        self.diag = _Diag(constraint)


class TestIsOpenLineConflict(unittest.TestCase):
    def test_open_index_violation(self):
        self.assertTrue(guard.is_open_line_conflict(_PgError("23505", guard.OPEN_LINE_UNIQUE_INDEX)))

    def test_other_unique_constraint_is_not_swallowed(self):
        self.assertFalse(guard.is_open_line_conflict(_PgError("23505", "shopify_product_map_uniq")))

    def test_other_error_codes_are_not_swallowed(self):
        self.assertFalse(guard.is_open_line_conflict(_PgError("23503", guard.OPEN_LINE_UNIQUE_INDEX)))
        self.assertFalse(guard.is_open_line_conflict(ValueError("boom")))


class TestPlanReopen(unittest.TestCase):
    def test_no_conflicts_reopens_everything(self):
        cands = [(1, 7, "P1", "failed"), (2, 7, "P2", "failed")]
        self.assertEqual(guard.plan_reopen(cands, {}), ([1, 2], []))

    def test_outside_open_line_wins(self):
        cands = [(5, 7, "P1", "failed"), (6, 7, "P2", "failed")]
        self.assertEqual(guard.plan_reopen(cands, {(7, "P1"): 99}), ([6], [(5, "failed", 99)]))

    def test_highest_id_wins_inside_batch(self):
        cands = [(3, 7, "P1", "done"), (9, 7, "P1", "failed"), (4, 7, "P1", "failed")]
        self.assertEqual(
            guard.plan_reopen(cands, {}), ([9], [(3, "done", 9), (4, "failed", 9)])
        )

    def test_open_candidate_beats_newer_closed_one(self):
        cands = [(2, 7, "P1", "processing"), (8, 7, "P1", "failed")]
        self.assertEqual(guard.plan_reopen(cands, {}), ([2], [(8, "failed", 2)]))

    def test_same_product_other_store_is_independent(self):
        cands = [(1, 7, "P1", "failed"), (2, 8, "P1", "failed")]
        self.assertEqual(guard.plan_reopen(cands, {(7, "P1"): 50}), ([2], [(1, "failed", 50)]))

    def test_missing_store_or_product_never_blocked(self):
        cands = [(1, False, "P1", "failed"), (2, False, "P1", "failed"), (3, 7, "", "failed")]
        self.assertEqual(guard.plan_reopen(cands, {}), ([1, 2, 3], []))

    def test_deterministic_regardless_of_input_order(self):
        a = [(1, 7, "P1", "failed"), (2, 7, "P1", "failed"), (3, 7, "P2", "done")]
        self.assertEqual(guard.plan_reopen(a, {}), guard.plan_reopen(list(reversed(a)), {}))


if __name__ == "__main__":
    unittest.main()
