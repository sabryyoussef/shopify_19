# -*- coding: utf-8 -*-
import importlib.util
import os
import sys
import types
import unittest

_HERE = os.path.dirname(os.path.abspath(__file__))
_CORE = os.path.join(_HERE, "..", "..", "services", "izone_finance_core.py")
_core_spec = importlib.util.spec_from_file_location("izone_finance_core", _CORE)
core = importlib.util.module_from_spec(_core_spec)
_core_spec.loader.exec_module(core)
services_pkg = types.ModuleType("services")
services_pkg.izone_finance_core = core
sys.modules["services"] = services_pkg
sys.modules["services.izone_finance_core"] = core
_PATH = os.path.join(_HERE, "..", "..", "services", "posta_shipping_fee_batch_core.py")
_spec = importlib.util.spec_from_file_location("services.posta_shipping_fee_batch_core", _PATH)
batch = importlib.util.module_from_spec(_spec)
batch.__package__ = "services"
sys.modules["services.posta_shipping_fee_batch_core"] = batch
_spec.loader.exec_module(batch)


class TestPostaBatchCore(unittest.TestCase):
    def test_explicit_allocation(self):
        res = batch.allocate_settlement_fees(
            total_fees=80,
            allocation_mode=batch.ALLOC_EXPLICIT,
            shipments=[
                {"shipment_ref": "A", "allocated_fee": 50},
                {"shipment_ref": "B", "allocated_fee": 30},
            ],
        )
        self.assertEqual(res["status"], batch.STATUS_OK)
        self.assertEqual(len(res["rows"]), 2)

    def test_explicit_mismatch_review(self):
        res = batch.allocate_settlement_fees(
            total_fees=100,
            allocation_mode=batch.ALLOC_EXPLICIT,
            shipments=[
                {"shipment_ref": "A", "allocated_fee": 40},
                {"shipment_ref": "B", "allocated_fee": 40},
            ],
        )
        self.assertEqual(res["status"], batch.STATUS_REVIEW)

    def test_equal_split(self):
        res = batch.allocate_settlement_fees(
            total_fees=100,
            allocation_mode=batch.ALLOC_EQUAL,
            shipments=[{"shipment_ref": "A"}, {"shipment_ref": "B"}],
        )
        self.assertEqual(res["status"], batch.STATUS_OK)
        self.assertEqual([r["allocated_fee"] for r in res["rows"]], [50.0, 50.0])

    def test_weighted_split(self):
        res = batch.allocate_settlement_fees(
            total_fees=90,
            allocation_mode=batch.ALLOC_WEIGHTED,
            shipments=[
                {"shipment_ref": "A", "invoice_total": 100},
                {"shipment_ref": "B", "invoice_total": 200},
            ],
        )
        self.assertEqual(res["status"], batch.STATUS_OK)
        fees = {r["shipment_ref"]: r["allocated_fee"] for r in res["rows"]}
        self.assertAlmostEqual(fees["A"], 30.0)
        self.assertAlmostEqual(fees["B"], 60.0)


if __name__ == "__main__":
    unittest.main()