# -*- coding: utf-8 -*-
"""Pure tests for services/sku_matching.py. Run: python3 -m unittest discover -s tests/pure"""
import importlib.util
import os
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "sku_matching.py")
_spec = importlib.util.spec_from_file_location("sku_matching", os.path.abspath(_PATH))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


class TestNormalizeSku(unittest.TestCase):
    def test_strips_whitespace(self):
        self.assertEqual(m.normalize_sku("  ABC-1 \t"), "ABC-1")

    def test_blank_is_false(self):
        for v in (None, False, "", "   "):
            self.assertIs(m.normalize_sku(v), False)

    def test_case_preserved(self):
        self.assertEqual(m.normalize_sku("abc"), "abc")


class TestUniqueTemplateId(unittest.TestCase):
    def test_single_template(self):
        self.assertEqual(m.unique_template_id([7, 7]), 7)

    def test_duplicate_sku_across_templates_is_ambiguous(self):
        self.assertIs(m.unique_template_id([7, 9]), False)

    def test_no_candidates(self):
        self.assertIs(m.unique_template_id([]), False)
        self.assertIs(m.unique_template_id(None), False)


class TestIsAmbiguous(unittest.TestCase):
    def test_multiple_templates_ambiguous(self):
        self.assertTrue(m.is_ambiguous([3, 4]))

    def test_same_template_or_none_not_ambiguous(self):
        self.assertFalse(m.is_ambiguous([3, 3]))
        self.assertFalse(m.is_ambiguous([]))
        self.assertFalse(m.is_ambiguous([False, 5]))


class TestOnlyArchived(unittest.TestCase):
    def test_flags(self):
        self.assertTrue(m.only_archived([False, False]))
        self.assertFalse(m.only_archived([False, True]))
        self.assertFalse(m.only_archived([]))


if __name__ == "__main__":
    unittest.main()
