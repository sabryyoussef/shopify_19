from odoo import fields
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "shopify_phase8d_stock_skip")
class TestPhase8DStockSkip(TransactionCase):
    def test_skip_when_last_movement_date_empty_and_qty_matches(self):
        Queue = self.env["shopify.stock.queue"]
        Mapping = self.env["shopify.variant.map"]
        mapping = Mapping.new(
            {
                "last_synced_qty": 0,
                "last_synced_at": fields.Datetime.from_string("2026-08-31 08:00:00"),
            }
        )
        self.assertTrue(Queue._should_skip_unchanged_export(mapping, 0, False))
        self.assertTrue(Queue._should_skip_unchanged_export(mapping, 0, None))

    def test_no_skip_when_qty_differs(self):
        Queue = self.env["shopify.stock.queue"]
        Mapping = self.env["shopify.variant.map"]
        mapping = Mapping.new(
            {
                "last_synced_qty": 5,
                "last_synced_at": fields.Datetime.from_string("2026-08-31 08:00:00"),
            }
        )
        self.assertFalse(Queue._should_skip_unchanged_export(mapping, 0, False))

    def test_no_skip_when_movement_after_sync(self):
        Queue = self.env["shopify.stock.queue"]
        Mapping = self.env["shopify.variant.map"]
        mapping = Mapping.new(
            {
                "last_synced_qty": 3,
                "last_synced_at": fields.Datetime.from_string("2026-08-31 08:00:00"),
            }
        )
        self.assertFalse(
            Queue._should_skip_unchanged_export(
                mapping,
                3,
                fields.Datetime.from_string("2026-08-31 09:00:00"),
            )
        )

    def test_skip_when_movement_before_or_equal_sync(self):
        Queue = self.env["shopify.stock.queue"]
        Mapping = self.env["shopify.variant.map"]
        mapping = Mapping.new(
            {
                "last_synced_qty": 3,
                "last_synced_at": fields.Datetime.from_string("2026-08-31 08:00:00"),
            }
        )
        self.assertTrue(
            Queue._should_skip_unchanged_export(
                mapping,
                3,
                fields.Datetime.from_string("2026-08-31 07:00:00"),
            )
        )
