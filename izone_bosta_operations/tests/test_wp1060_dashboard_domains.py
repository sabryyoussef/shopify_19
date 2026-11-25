# -*- coding: utf-8 -*-
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "wp1060_phase2d")
class TestWp1060DashboardDomains(TransactionCase):
    def test_carrier_and_posta_domains_match_counters(self):
        Dashboard = self.env["izone.bosta.operations.dashboard"]
        Ship = self.env["shopify.shipping.cost.line"].sudo()
        company = self.env.company
        rec = Dashboard.create({"company_id": company.id})
        carrier_domain = Dashboard._domain_carrier_costs_pending(company.id)
        posta_domain = Dashboard._domain_posta_fees_open(company.id)
        self.assertEqual(rec.count_carrier_cost_pending, Ship.search_count(carrier_domain))
        self.assertEqual(rec.count_posta_fees_open, Ship.search_count(posta_domain))