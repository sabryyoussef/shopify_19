# -*- coding: utf-8 -*-
"""Bosta HTTP client boundary — mockable, no credentials in code."""

import json
import logging
import urllib.error
import urllib.request

from . import bosta_outbound_contract as contract

_logger = logging.getLogger(__name__)


class BostaApiError(Exception):
    def __init__(self, message, *, retryable=False, status_code=None, response_body=None):
        super().__init__(message)
        self.retryable = retryable
        self.status_code = status_code
        self.response_body = response_body


def parse_delivery_record(body):
    """Normalize create/search/tracking payloads to a delivery dict."""
    record = contract.parse_api_envelope(body)
    if record:
        return record
    return body if isinstance(body, dict) else {}


def extract_tracking_number(record):
    record = record or {}
    return (
        record.get("trackingNumber")
        or record.get("tracking_number")
        or record.get("trackingNo")
        or (record.get("trackingNumbers") or [None])[0]
    )


def extract_delivery_id(record):
    record = record or {}
    return record.get("_id") or record.get("id") or record.get("deliveryId")


class BostaApiClient:
    """Production-shaped client. Disabled unless explicitly configured."""

    def __init__(self, api_base, api_key, timeout=30):
        self.api_base = (api_base or contract.BOSTA_API_BASE_DEFAULT).rstrip("/")
        self.api_key = (api_key or "").strip()
        self.timeout = timeout

    def _headers(self):
        if not self.api_key:
            raise BostaApiError("Bosta API key is not configured.", retryable=False)
        return {
            "Authorization": self.api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method, path, payload=None):
        url = "%s%s" % (self.api_base, path)
        data = None
        if payload is not None:
            data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                body = resp.read().decode("utf-8")
                return json.loads(body) if body else {}
        except urllib.error.HTTPError as exc:
            body = exc.read().decode("utf-8", errors="replace")
            retryable = exc.code in (408, 429, 500, 502, 503, 504)
            raise BostaApiError(
                "Bosta HTTP %s for %s" % (exc.code, path),
                retryable=retryable,
                status_code=exc.code,
                response_body=body,
            ) from exc
        except urllib.error.URLError as exc:
            raise BostaApiError("Bosta network error: %s" % exc.reason, retryable=True) from exc

    def create_delivery(self, payload):
        return self._request("POST", contract.ENDPOINT_CREATE_DELIVERY, payload)

    def search_deliveries(self, business_reference=None, tracking_number=None):
        body = {}
        if tracking_number:
            body["trackingNumbers"] = str(tracking_number)
        if business_reference:
            body["businessReference"] = business_reference
        return self._request("POST", contract.ENDPOINT_SEARCH_DELIVERIES, body)

    def get_delivery_tracking(self, tracking_number):
        path = contract.ENDPOINT_GET_DELIVERY_TRACKING.format(tracking=tracking_number)
        return self._request("GET", path)

    def terminate_delivery(self, delivery_id):
        path = contract.ENDPOINT_TERMINATE_DELIVERY.format(delivery_id=delivery_id)
        return self._request("DELETE", path)


class MockBostaApiClient(BostaApiClient):
    """In-memory mock for isolated tests (no network)."""

    def __init__(self):
        super().__init__(api_base="https://mock.bosta.test/api/v2", api_key="mock-key")
        self._deliveries_by_tracking = {}
        self._deliveries_by_reference = {}
        self._all_deliveries = []
        self.fail_next = None
        self.timeout_next = False
        self.drop_response_next = False
        self._search_hide_refs = {}
        self._create_count = 0

    def hide_search_for_reference(self, business_reference, empty_responses=1):
        self._search_hide_refs[business_reference] = int(empty_responses)

    def create_delivery(self, payload):
        payload = payload or {}
        dtype = payload.get("deliveryType") or payload.get("type")
        if dtype in (25, "25"):
            if not payload.get("pickupAddress"):
                raise BostaApiError(
                    "CRP orders require pickupAddress (customer address).",
                    retryable=False,
                )
        if self.timeout_next:
            self.timeout_next = False
            raise BostaApiError("timeout", retryable=True)
        if self.fail_next:
            err = self.fail_next
            self.fail_next = None
            raise err
        reference = (payload or {}).get("businessReference")
        if reference and self._deliveries_by_reference.get(reference):
            raise BostaApiError(
                "duplicate create blocked for businessReference",
                retryable=False,
            )
        self._create_count += 1
        tracking = "MOCK-%s" % self._create_count
        record = {
            "_id": "mock-id-%s" % self._create_count,
            "trackingNumber": tracking,
            "businessReference": reference,
            "state": {"code": 10, "value": "Pickup requested"},
        }
        self._deliveries_by_tracking[tracking] = record
        self._all_deliveries.append(record)
        if reference:
            self._deliveries_by_reference.setdefault(reference, []).append(record)
        if self.drop_response_next:
            self.drop_response_next = False
            raise BostaApiError("timeout after create", retryable=True)
        return {"success": True, "data": record}

    def search_deliveries(self, business_reference=None, tracking_number=None):
        if business_reference and business_reference in self._search_hide_refs:
            remaining = self._search_hide_refs[business_reference]
            if remaining > 0:
                self._search_hide_refs[business_reference] = remaining - 1
                return {"success": True, "data": []}
        if tracking_number and tracking_number in self._deliveries_by_tracking:
            return {"success": True, "data": [self._deliveries_by_tracking[tracking_number]]}
        if business_reference and business_reference in self._deliveries_by_reference:
            return {"success": True, "data": list(self._deliveries_by_reference[business_reference])}
        return {"success": True, "data": []}

    def get_delivery_tracking(self, tracking_number):
        record = self._deliveries_by_tracking.get(tracking_number)
        if not record:
            raise BostaApiError("not found", retryable=False, status_code=404)
        return {"success": True, "data": record}

    def terminate_delivery(self, delivery_id):
        for record in self._deliveries_by_tracking.values():
            if record.get("_id") == delivery_id:
                record["state"] = {"code": 49, "value": "Canceled"}
        return {"success": True, "data": {"_id": delivery_id, "state": {"code": 49}}}

    def set_delivery_state(self, tracking_number, state_code, state_value=None):
        record = self._deliveries_by_tracking.get(tracking_number)
        if not record:
            return
        record["state"] = {"code": state_code, "value": state_value or str(state_code)}


_MOCK_SINGLETON = None


def shared_mock_client():
    """One in-memory mock per worker — matches repeated _api_client() calls."""
    global _MOCK_SINGLETON
    if _MOCK_SINGLETON is None:
        _MOCK_SINGLETON = MockBostaApiClient()
    return _MOCK_SINGLETON


def reset_shared_mock_client():
    global _MOCK_SINGLETON
    _MOCK_SINGLETON = None
