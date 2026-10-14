# -*- coding: utf-8 -*-
"""Pure-python tests for the survivor selection of migration 19.0.1.9.2.

Run: python3 -m unittest discover -s tests/pure
"""
import importlib.util
import os
import unittest

_PATH = os.path.join(
    os.path.dirname(__file__), "..", "..", "migrations", "19.0.1.9.2", "post-migrate.py"
)
_spec = importlib.util.spec_from_file_location("mig_1_9_2", os.path.abspath(_PATH))
mig = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(mig)


class TestPlanOpenDuplicateResolution(unittest.TestCase):
    def test_no_duplicates(self):
        rows = [(1, 2, "p1", "pending"), (2, 2, "p2", "processing"), (3, 3, "p1", "pending")]
        self.assertEqual(mig.plan_open_duplicate_resolution(rows), [])

    def test_highest_id_survives_among_same_state(self):
        rows = [(10, 2, "p1", "processing"), (30, 2, "p1", "processing"), (20, 2, "p1", "processing")]
        self.assertEqual(mig.plan_open_duplicate_resolution(rows), [(10, 30), (20, 30)])

    def test_processing_beats_newer_pending(self):
        rows = [(5, 2, "p1", "processing"), (9, 2, "p1", "pending"), (7, 2, "p1", "pending")]
        self.assertEqual(mig.plan_open_duplicate_resolution(rows), [(7, 5), (9, 5)])

    def test_keys_are_store_and_product(self):
        rows = [(1, 2, "p1", "pending"), (2, 3, "p1", "pending"), (3, 2, "p1", "pending"), (4, 3, "p2", "pending")]
        self.assertEqual(mig.plan_open_duplicate_resolution(rows), [(1, 3)])

    def test_non_open_and_null_keys_ignored(self):
        rows = [
            (1, 2, "p1", "done"),
            (2, 2, "p1", "failed"),
            (3, 2, "p1", "pending"),
            (4, None, "p1", "pending"),
            (5, None, "p1", "pending"),
            (6, 2, None, "pending"),
            (7, 2, "", "pending"),
        ]
        self.assertEqual(mig.plan_open_duplicate_resolution(rows), [])

    def test_deterministic_regardless_of_input_order(self):
        rows = [(i, 2, "p%s" % (i % 3), "processing" if i % 4 == 0 else "pending") for i in range(1, 40)]
        expected = mig.plan_open_duplicate_resolution(rows)
        self.assertEqual(mig.plan_open_duplicate_resolution(list(reversed(rows))), expected)
        losers = [l for l, _s in expected]
        survivors = {s for _l, s in expected}
        self.assertFalse(set(losers) & survivors)
        self.assertEqual(len(losers), len(set(losers)))
        # exactly one survivor per key
        self.assertEqual(len(survivors), 3)

    def test_uat_shape(self):
        # 86 groups of sizes 2..7 (335 rows) -> 249 closed lines, one survivor per group.
        sizes = [2] * 28 + [3] * 6 + [4] * 17 + [5] * 18 + [6] * 16 + [7] * 1
        rows, next_id = [], 1
        for key, size in enumerate(sizes):
            for _ in range(size):
                rows.append((next_id, 2, "prod%s" % key, "processing"))
                next_id += 1
        self.assertEqual(len(rows), 335)
        plan = mig.plan_open_duplicate_resolution(rows)
        self.assertEqual(len(plan), 249)
        self.assertEqual(len({s for _l, s in plan}), 86)


if __name__ == "__main__":
    unittest.main()
