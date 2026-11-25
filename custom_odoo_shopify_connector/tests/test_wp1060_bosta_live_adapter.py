# -*- coding: utf-8 -*-
import json
import os
from unittest import mock

from odoo.tests import tagged

from .test_wp1060_posta_shipping_fee import TestWp1060PostaShippingFee
from ..services.posta_shipping_fee_bosta_live_adapter import (
    LIVE_ADAPTER_LABEL,
    build_settlement_batch_payload,
    settlement_ref_from_cycle_label,
)

_FIXTURE = os.path.join(
    os.path.dirname(__file__), "fixtures", "bosta_live_cash_cycle_sample.json"
)


@tagged("post_install", "-at_install", "wp1060_bosta_live", "wp1060_posta")
class TestWp1060BostaLiveAdapter(TestWp1060PostaShippingFee):
    def test_settlement_ref_slug_stable(self):
        self.assertEqual(
            settlement_ref_from_cycle_label("Sep 20 - Oct 01"),
            "bosta-cash-cycle:sep-20-oct-01",
        )

    def test_build_payload_weighted_allocation(self):
        with open(_FIXTURE, encoding="utf-8") as handle:
            fx = json.load(handle)
        payload = build_settlement_batch_payload(
            fx["cashCycles"][0], fx["deliveries"], membership_verified=True
        )
        self.assertEqual(payload["adapter"], LIVE_ADAPTER_LABEL)
        self.assertEqual(len(payload["shipments"]), 2)
        batch = self.env["shopify.posta.shipping.fee.batch"]._ingest_settlement_payload(
            payload, adapter_label=LIVE_ADAPTER_LABEL
        )
        self.assertTrue(batch.idempotency_key.startswith("posta:settlement:"))
        self.assertEqual(sum(batch.line_ids.mapped("allocated_fee")), batch.total_fees)

    @mock.patch(
        "odoo.addons.custom_odoo_shopify_connector.services.bosta_live_client.BostaLiveClient.from_odoo_env"
    )
    def test_ingest_live_dry_run_no_batch(self, mock_client):
        with open(_FIXTURE, encoding="utf-8") as handle:
            fx = json.load(handle)

        inst = mock.Mock()
        inst.get_cash_cycles.return_value = {"data": {"cashCycles": fx["cashCycles"]}}
        inst.paginate_deliveries.return_value = iter(fx["deliveries"])
        mock_client.return_value = inst

        self.env["ir.config_parameter"].sudo().set_param("izone.bosta.live_reads_enabled", "True")
        preview = self.env["shopify.posta.shipping.fee.batch"].ingest_live_cash_cycle(
            "Sep 20 - Oct 01", dry_run=True
        )
        self.assertTrue(preview.get("dry_run"))
        self.assertEqual(preview.get("shipment_count"), 0)
        self.assertFalse(preview.get("membership_verified"))
        count_after = self.env["shopify.posta.shipping.fee.batch"].search_count(
            [("settlement_ref", "=", settlement_ref_from_cycle_label("Sep 20 - Oct 01"))]
        )
        self.assertEqual(count_after, 0)

    @mock.patch(
        "odoo.addons.custom_odoo_shopify_connector.services.bosta_live_client.BostaLiveClient.from_odoo_env"
    )
    def test_ingest_live_idempotent(self, mock_client):
        with open(_FIXTURE, encoding="utf-8") as handle:
            fx = json.load(handle)
        inst = mock.Mock()
        inst.get_cash_cycles.return_value = {"data": {"cashCycles": fx["cashCycles"]}}
        inst.paginate_deliveries.return_value = iter(fx["deliveries"])
        mock_client.return_value = inst

        ICP = self.env["ir.config_parameter"].sudo()
        ICP.set_param("izone.bosta.live_reads_enabled", "True")
        ICP.set_param("izone.posta_shipping_fee.use_mock_adapter", "False")
        Batch = self.env["shopify.posta.shipping.fee.batch"]
        first = Batch.ingest_live_cash_cycle("Sep 20 - Oct 01", dry_run=False, max_delivery_pages=0)
        first.state = "done"
        second = Batch.ingest_live_cash_cycle("Sep 20 - Oct 01", dry_run=False, max_delivery_pages=0)
        self.assertEqual(first.id, second.id)