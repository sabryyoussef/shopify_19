# -*- coding: utf-8 -*-
"""Carrier adapter boundary (Posta in connector; Bosta outbound + CRP routing)."""

import logging

from odoo import _, models
from odoo.exceptions import UserError

from ..services import bosta_api_client

_logger = logging.getLogger(__name__)


class IzoneCarrierAdapter(models.AbstractModel):
    _name = "izone.carrier.adapter"
    _description = "Carrier Shipment Adapter (boundary)"

    def map_status_to_lifecycle(self, carrier, raw_status):
        return self.env["izone.shipment"].map_carrier_status(raw_status)

    def ingest_bosta_event(self, payload):
        """Route Bosta payloads: CRP → return workflow; Send → outbound lifecycle.

        Does not call the Bosta HTTP API. Outbound creation uses
        ``create_bosta_outbound_shipment`` with a mockable client.
        """
        payload = payload or {}
        ReturnOrder = self.env["izone.return.order"]
        if ReturnOrder._payload_is_customer_return_pickup(payload):
            event = ReturnOrder.ingest_bosta_crp(payload)
            return bool(event)
        from ..services import bosta_outbound_contract as bosta_contract

        Outbound = self.env["izone.bosta.outbound.shipment"]
        type_code, type_label = ReturnOrder._bosta_type_parts(payload)
        if not bosta_contract.payload_is_outbound_send(type_code, type_label):
            _logger.info("Bosta payload is not outbound Send; ignored by adapter.")
            return False
        ok, _message = Outbound.ingest_outbound_webhook(payload)
        return ok

    def create_bosta_outbound_shipment(self, shipment, picking=None):
        """Disabled unless ``bosta_outbound_create_enabled`` is explicitly True."""
        Outbound = self.env["izone.bosta.outbound.shipment"]
        if not Outbound._outbound_create_enabled():
            raise UserError(
                _(
                    "Direct Bosta shipment creation is disabled. "
                    "Shopify creates Bosta deliveries; Odoo ingests status only."
                )
            )
        record = Outbound.create_for_shipment(shipment, picking=picking)
        if record.tracking_number and record.api_state == "submitted":
            return record
        if record.api_state == "reconcile_pending":
            record._reconcile_from_carrier()
            return record
        record.action_create_on_carrier(picking=picking)
        return record

    def sync_bosta_outbound_status(self, outbound_mapping):
        """Poll carrier for latest status (disabled unless mock/live client configured)."""
        outbound_mapping.ensure_one()
        if not outbound_mapping.tracking_number:
            raise UserError(_("No Bosta tracking number on this mapping."))
        client = outbound_mapping._api_client()
        try:
            response = client.get_delivery_tracking(outbound_mapping.tracking_number)
        except Exception as exc:
            _logger.exception("Bosta status sync failed for %s", outbound_mapping.tracking_number)
            outbound_mapping.write({"last_error": str(exc)[:2000]})
            raise UserError(_("Bosta status sync failed: %s") % exc) from exc
        record = bosta_api_client.parse_delivery_record(response)
        state = record.get("state") or {}
        if isinstance(state, int):
            state = {"code": state}
        payload = {
            "type": {"code": 10, "value": "Send"},
            "trackingNumber": outbound_mapping.tracking_number,
            "state": state,
        }
        return self.ingest_bosta_event(payload)
