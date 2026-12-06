# -*- coding: utf-8 -*-
"""Test helper: simulate the authenticated Bosta webhook trust boundary (HIGH-2).

Only server-side Python can enter these contextvars; RPC/ORM/context cannot.
"""
from odoo.addons.izone_shipping_workflow.models import izone_shipment_event as ev_mod


def trusted_bosta_ingest(shipment, key, raw="handed_to_courier", state="handed_to_courier", process=True):
    env = shipment.env
    Outbound = env["izone.bosta.outbound.shipment"]
    outbound = Outbound.search([("shipment_id", "=", shipment.id)], limit=1) or Outbound.create_for_shipment(shipment)
    prov = {"outbound_id": outbound.id, "shipment_id": shipment.id, "physical": state == "handed_to_courier"}
    with ev_mod.authenticated_bosta_webhook(shipment.company_id.id), ev_mod.bosta_provenance(prov):
        return env["izone.shipment"].ingest_event(
            key, "bosta", raw, state, order=shipment.sale_order_id, shipment=shipment, process=process,
        )
