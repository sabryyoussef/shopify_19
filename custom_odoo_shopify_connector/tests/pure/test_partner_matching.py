# -*- coding: utf-8 -*-
"""Pure tests for services/partner_matching.py."""
import importlib.util
import os
import re
import unittest

_PATH = os.path.join(os.path.dirname(__file__), "..", "..", "services", "partner_matching.py")
_spec = importlib.util.spec_from_file_location("partner_matching", os.path.abspath(_PATH))
m = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(m)


def _ilike(pattern, value):
    """Minimal emulation of PostgreSQL ILIKE with backslash escape."""
    rx, i = "", 0
    while i < len(pattern):
        c = pattern[i]
        if c == "\\" and i + 1 < len(pattern):
            rx += re.escape(pattern[i + 1]); i += 2; continue
        rx += ".*" if c == "%" else "." if c == "_" else re.escape(c)
        i += 1
    return re.fullmatch(rx, value, re.I) is not None


class TestEmailMatchValue(unittest.TestCase):
    def test_blank(self):
        for v in (None, "", "  "):
            self.assertIs(m.email_match_value(v), False)

    def test_case_insensitive_match(self):
        self.assertTrue(_ilike(m.email_match_value(" John.Doe@Example.COM "), "john.doe@example.com"))

    def test_wildcards_are_literal(self):
        p = m.email_match_value("a_b%c@x.com")
        self.assertTrue(_ilike(p, "A_B%C@x.com"))
        self.assertFalse(_ilike(p, "axbzzc@x.com"))


class TestEgPhone(unittest.TestCase):
    def test_variants_normalize_equal(self):
        forms = ["+20 100 123 4567", "0020-100-123-4567", "01001234567", "201001234567", "(010) 0123-4567"]
        self.assertEqual({m.normalize_eg_phone(f) for f in forms}, {"+201001234567"})

    def test_landline_and_foreign(self):
        self.assertEqual(m.normalize_eg_phone("02 2345 6789"), "+20223456789")
        self.assertEqual(m.normalize_eg_phone("+971 50 123 4567"), "+971501234567")
        self.assertEqual(m.normalize_eg_phone("123"), "")
        self.assertEqual(m.normalize_eg_phone(None), "")

    def test_phone_alone_never_merges(self):
        self.assertEqual(m.phone_match_decision([(1, "Other Person")], "Ali Hassan"), ("create", None))
        self.assertEqual(m.phone_match_decision([(1, "ali  HASSAN")], "Ali Hassan"), ("match", 1))
        self.assertEqual(m.phone_match_decision([(1, "Ali Hassan"), (2, "Ali Hassan")], "Ali Hassan"), ("review", None))
        self.assertEqual(m.phone_match_decision([(1, "X")], ""), ("create", None))


if __name__ == "__main__":
    unittest.main()
