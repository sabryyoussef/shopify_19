# -*- coding: utf-8 -*-
import importlib
import io
import json
import os
import sys
import unittest
from unittest import mock

_HERE = os.path.dirname(os.path.abspath(__file__))
_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

_CLIENT_PATH = os.path.join(_ROOT, "services", "bosta_live_client.py")
_spec = importlib.util.spec_from_file_location("services.bosta_live_client", _CLIENT_PATH)
client_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(client_mod)
BostaLiveClient = client_mod.BostaLiveClient
BostaApiError = client_mod.BostaApiError


class TestBostaLiveClient(unittest.TestCase):
    def test_retry_on_429_then_success(self):
        import urllib.error

        cli = BostaLiveClient("fake-key", timeout=5)
        calls = {"n": 0}

        def fake_urlopen(req, timeout=None):
            calls["n"] += 1
            if calls["n"] == 1:
                raise urllib.error.HTTPError(req.full_url, 429, "rate", {}, io.BytesIO(b"{}"))
            return _http_response(200, {"success": True, "data": {"ok": True}})

        with mock.patch("urllib.request.urlopen", side_effect=fake_urlopen):
            with mock.patch("time.sleep", return_value=None):
                status, data = cli._request("GET", "/users/fullData")
        self.assertEqual(status, 200)
        self.assertTrue(data.get("success"))

    def test_paginate_stops_on_short_page(self):
        cli = BostaLiveClient("fake-key")
        pages = [
            {"success": True, "data": {"deliveries": [{"trackingNumber": "A"}, {"trackingNumber": "B"}]}},
            {"success": True, "data": {"deliveries": []}},
        ]

        def fake_search(**kw):
            return pages.pop(0)

        cli.search_deliveries = fake_search
        out = list(cli.paginate_deliveries(limit=2, max_pages=5))
        self.assertEqual([r["trackingNumber"] for r in out], ["A", "B"])


def _http_response(code, payload):
    body = json.dumps(payload).encode()
    resp = io.BytesIO(body)
    resp.code = code
    resp.read = lambda: body

    class R:
        status = code
        __enter__ = lambda self: self
        __exit__ = lambda *a: None

        def read(self):
            return body

    return R()

