# -*- coding: utf-8 -*-
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "bosta_operations")
class TestBostaOperationsDashboard(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.user = cls.env.ref("base.user_admin")
        cls.user.write(
            {
                "group_ids": [
                    (4, cls.env.ref("izone_bosta_operations.group_bosta_operations_user").id)
                ]
            }
        )

    def test_dashboard_metrics_and_shipment_action(self):
        dash = self.env["izone.bosta.operations.dashboard"].with_user(self.user).create({})
        self.assertGreaterEqual(dash.count_shipments_in_progress, 0)
        action = dash.action_open_shipments_in_progress()
        self.assertEqual(action["res_model"], "sale.order")
        self.assertIn("izone_shipment_outcome", str(action["domain"]))

    def test_deliveries_action_resolves_connector(self):
        dash = self.env["izone.bosta.operations.dashboard"].with_user(self.user).create({})
        action = dash.action_open_deliveries()
        self.assertEqual(action["res_model"], "stock.picking")