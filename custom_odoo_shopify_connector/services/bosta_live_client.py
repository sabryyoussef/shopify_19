# -*- coding: utf-8 -*-
"""Read-only Bosta REST client for WP1060 (credentials never logged)."""

import json
import logging
import os
import time
import urllib.error
import urllib.parse
import urllib.request

_logger = logging.getLogger(__name__)

DEFAULT_BASE_URL = "https://app.bosta.co/api/v2"
DEFAULT_KEY_PATH = "/root/izone_secrets/bosta_api_key"
KEY_PATH_PARAM = "izone.bosta.api_key_path"
LIVE_READS_PARAM = "izone.bosta.live_reads_enabled"

RETRY_STATUS = {429, 500, 502, 503, 504}
MAX_ATTEMPTS = 4
BACKOFF_SEC = (0.5, 1.0, 2.0, 4.0)


class BostaApiError(Exception):
    def __init__(self, status, message="", path=""):
        self.status = status
        self.path = path
        super().__init__(message or ("Bosta HTTP %s" % status))


class BostaLiveClient:
    """Minimal production Bosta client (GET + read-only POST search)."""

    def __init__(self, api_key, base_url=None, timeout=60):
        if not (api_key or "").strip():
            raise ValueError("Bosta API key missing")
        self._api_key = api_key.strip()
        self.base_url = (base_url or DEFAULT_BASE_URL).rstrip("/")
        self.timeout = timeout

    @classmethod
    def from_env(cls, key_path=None, base_url=None):
        path = key_path or os.environ.get("IZONE_BOSTA_API_KEY_FILE") or DEFAULT_KEY_PATH
        if not os.path.isfile(path):
            raise FileNotFoundError("Bosta API key file not found")
        with open(path, encoding="utf-8") as handle:
            key = handle.read().strip()
        return cls(key, base_url=base_url)

    @classmethod
    def from_odoo_env(cls, env):
        ICP = env["ir.config_parameter"].sudo()
        if ICP.get_param(LIVE_READS_PARAM, "False").lower() not in ("1", "true", "yes"):
            raise BostaApiError(403, "Live Bosta reads disabled", "")
        path = ICP.get_param(KEY_PATH_PARAM) or os.environ.get("IZONE_BOSTA_API_KEY_FILE") or DEFAULT_KEY_PATH
        return cls.from_env(key_path=path, base_url=ICP.get_param("izone.bosta.api_base_url") or None)

    def _request(self, method, path, *, params=None, body=None):
        url = "%s%s" % (self.base_url, path)
        if params:
            url += "?" + urllib.parse.urlencode(params)
        payload = json.dumps(body).encode("utf-8") if body is not None else None
        headers = {
            "Authorization": self._api_key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }
        last_status = None
        for attempt in range(MAX_ATTEMPTS):
            req = urllib.request.Request(url, data=payload, headers=headers, method=method)
            try:
                with urllib.request.urlopen(req, timeout=self.timeout) as resp:
                    raw = resp.read().decode("utf-8", "replace")
                    return resp.status, json.loads(raw) if raw else {}
            except urllib.error.HTTPError as err:
                last_status = err.code
                detail = err.read().decode("utf-8", "replace")[:500]
                if err.code in RETRY_STATUS and attempt < MAX_ATTEMPTS - 1:
                    time.sleep(BACKOFF_SEC[min(attempt, len(BACKOFF_SEC) - 1)])
                    continue
                _logger.warning(
                    "Bosta API error method=%s path=%s status=%s", method, path, err.code
                )
                raise BostaApiError(err.code, detail, path) from err
            except urllib.error.URLError as err:
                if attempt < MAX_ATTEMPTS - 1:
                    time.sleep(BACKOFF_SEC[min(attempt, len(BACKOFF_SEC) - 1)])
                    continue
                raise BostaApiError(None, str(err), path) from err
        raise BostaApiError(last_status, "retries_exhausted", path)

    def get_account(self):
        status, data = self._request("GET", "/users/fullData")
        return data if status == 200 else {}

    def get_cash_cycles(self, start_date, end_date):
        status, data = self._request(
            "GET",
            "/analytics/cash-cycles",
            params={"start_date": start_date, "end_date": end_date},
        )
        return data if status == 200 else {}

    def get_pricing_info(self):
        status, data = self._request("GET", "/pricing/info")
        return data if status == 200 else {}

    def get_business_transactions(self, business_id):
        status, data = self._request("GET", "/businesses/%s/transactions" % business_id)
        return data if status == 200 else {}

    def search_deliveries(self, *, page=1, limit=50, extra=None):
        body = {"page": int(page), "limit": int(limit)}
        if extra:
            body.update(extra)
        status, data = self._request("POST", "/deliveries/search", body=body)
        return data if status == 200 else {}

    def paginate_deliveries(self, *, limit=50, max_pages=20, extra=None):
        """Yield delivery dicts across pages (read-only)."""
        for page in range(1, max_pages + 1):
            payload = self.search_deliveries(page=page, limit=limit, extra=extra)
            rows = ((payload.get("data") or {}).get("deliveries")) or []
            if not rows:
                break
            for row in rows:
                yield row
            if len(rows) < limit:
                break

    def verify_authentication(self):
        data = self.get_account()
        inner = data.get("data") if isinstance(data.get("data"), dict) else data
        ok = bool(data.get("success")) or bool(inner)
        business = (inner or {}).get("business") if isinstance(inner, dict) else {}
        has_business = bool(business) or bool((inner or {}).get("businessId"))
        return {"ok": ok, "has_business": has_business}