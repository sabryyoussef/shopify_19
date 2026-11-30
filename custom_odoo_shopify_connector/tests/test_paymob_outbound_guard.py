# -*- coding: utf-8 -*-
"""Training inbound-only guard for Paymob payout outbound HTTP."""

from unittest.mock import MagicMock, patch

from odoo.tests.common import TransactionCase, tagged

from odoo.addons.custom_odoo_shopify_connector.services.paymob_outbound_guard import (
    PaymobOutboundBlocked,
    assert_paymob_outbound_allowed,
)

_REQ = "odoo.addons.custom_odoo_shopify_connector.models.shopify_paymob_payout.requests"
_GUARD_ENV_DB = (
    "odoo.addons.custom_odoo_shopify_connector.services.paymob_outbound_guard.resolve_outbound_policy"
)


def _env_stub(dbname, policy=None):
    class _Cr:
        pass

    _Cr.dbname = dbname

    class _ICP:
        def sudo(self):
            return self

        def get_param(self, key, default=None):
            return policy if policy is not None else default

    class _Env:
        cr = _Cr()

        def __getitem__(self, name):
            if name == "ir.config_parameter":
                return _ICP()
            raise KeyError(name)

    return _Env()


@tagged("post_install", "-at_install", "shopify_inbound_only", "paymob_outbound_guard")
class TestPaymobOutboundGuard(TransactionCase):
    def test_training_db_blocked(self):
        with self.assertRaises(PaymobOutboundBlocked):
            assert_paymob_outbound_allowed(_env_stub("odoo_test"), "x")

    def test_training_db_blocked_even_with_full_config(self):
        with self.assertRaises(PaymobOutboundBlocked):
            assert_paymob_outbound_allowed(_env_stub("odoo_test", "full"), "x")

    def test_unknown_db_full_config_blocked(self):
        with self.assertRaises(PaymobOutboundBlocked):
            assert_paymob_outbound_allowed(_env_stub("some_other_db", "full"), "x")

    def test_missing_env_blocked(self):
        with self.assertRaises(PaymobOutboundBlocked):
            assert_paymob_outbound_allowed(None, "x")

    def test_production_db_allowed(self):
        assert_paymob_outbound_allowed(_env_stub("izone_fresh"), "x")

    def test_production_db_allowed_even_with_inbound_config(self):
        assert_paymob_outbound_allowed(_env_stub("izone_fresh", "inbound_only"), "x")

    def test_sync_transfers_no_http_on_disposable_db(self):
        Payout = self.env["shopify.paymob.payout"]
        with patch(_REQ) as req:
            with self.assertRaises(PaymobOutboundBlocked):
                Payout.sync_transfers_from_paymob(api_key="dummy-not-a-secret")
            req.post.assert_not_called()
            req.get.assert_not_called()

    def test_sync_transfers_training_policy_no_http(self):
        Payout = self.env["shopify.paymob.payout"]
        with patch(_GUARD_ENV_DB, return_value="inbound_only"), patch(_REQ) as req:
            with self.assertRaises(PaymobOutboundBlocked):
                Payout.sync_transfers_from_paymob(api_key="dummy-not-a-secret")
            req.post.assert_not_called()
            req.get.assert_not_called()

    def test_sync_transfers_production_policy_reaches_http(self):
        Payout = self.env["shopify.paymob.payout"]
        auth = MagicMock(status_code=200)
        auth.json.return_value = {"token": "t"}
        listing = MagicMock(status_code=200)
        listing.json.return_value = {"results": [], "count": 0}
        with patch(_GUARD_ENV_DB, return_value="full"), patch(_REQ) as req:
            req.post.return_value = auth
            req.get.return_value = listing
            result = Payout.sync_transfers_from_paymob(api_key="dummy-not-a-secret")
        req.post.assert_called_once()
        self.assertEqual(result["fetched"], 0)
