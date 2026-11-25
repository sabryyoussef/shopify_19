# -*- coding: utf-8 -*-
"""MOCK ONLY — synthetic Posta/Bosta fee payloads for TEST (WP1060).

These shapes are **not** verified production API contracts. Use until live Bosta
credentials and response samples are validated.
"""

import json
import os

_MOCK_FIXTURES = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "tests",
    "fixtures",
    "wp1060_posta_mock_fixtures.json",
)

MOCK_ADAPTER_LABEL = "WP1060_MOCK_POSTA_BOSTA_NOT_PRODUCTION_API"


def _load():
    with open(_MOCK_FIXTURES, encoding="utf-8") as handle:
        return json.load(handle)


def list_scenarios():
    data = _load()
    return sorted(data.get("scenarios", {}).keys())


def get_scenario(name):
    data = _load()
    scenario = data.get("scenarios", {}).get(name)
    if not scenario:
        raise KeyError("Unknown mock scenario %s" % name)
    scenario = dict(scenario)
    scenario["adapter"] = MOCK_ADAPTER_LABEL
    scenario["verified_production_contract"] = False
    return scenario


def list_settlement_batches():
    data = _load()
    return sorted(data.get("settlement_batches", {}).keys())


def get_settlement_batch(name):
    data = _load()
    batch = data.get("settlement_batches", {}).get(name)
    if not batch:
        raise KeyError("Unknown mock settlement batch %s" % name)
    batch = dict(batch)
    batch["adapter"] = MOCK_ADAPTER_LABEL
    batch["disclaimer"] = data.get("disclaimer")
    batch["verified_production_contract"] = False
    return batch


def iter_all_fee_events():
    """Yield normalized fee-ingest dicts for connector jobs (mock only)."""
    for name in list_scenarios():
        row = get_scenario(name)
        yield {
            "scenario": name,
            "shipment_ref": row["shipment_ref"],
            "actual_fee": row["actual_shipping_fee"],
            "carrier": row.get("carrier", "bosta"),
            "order_ref": row.get("order_ref"),
            "gross_collected": row.get("cod_gross_collected"),
            "scenario_hint": row.get("accounting_scenario"),
            "fee_already_settled": row.get("fee_already_settled", False),
            "expense_accrued": row.get("expense_accrued", False),
            "raw": row,
        }