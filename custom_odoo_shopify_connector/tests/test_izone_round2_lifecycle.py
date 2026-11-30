# -*- coding: utf-8 -*-
"""Round 2 — legacy cases; discovery requires @tagged (see test_izone_round3_acceptance)."""
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged("post_install", "-at_install", "izone_round2")
class IzoneRound2Lifecycle(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.use_transit", "True"
        )
        cls.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.legacy_stock_delivery_sync", "True"
        )
        journal = cls.env["account.journal"].search([("type", "=", "sale")], limit=1)
        cls.workflow_cod = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "R2 COD Test",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": False,
                "invoice_timing": "on_delivery",
                "sales_journal_id": journal.id,
            }
        )
        cod_gw = cls.env["shopify.payment.gateway"].search(
            [("payment_code", "ilike", "cod")], limit=1
        )
        if not cod_gw:
            cod_gw = cls.env["shopify.payment.gateway"].create(
                {"name": "COD R2", "payment_code": "cash_on_delivery"}
            )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Round2 Test Store",
                "shop_url": "https://round2-test.myshopify.com",
                "sale_auto_workflow_id": cls.workflow_cod.id,
            }
        )
        cls.env["shopify.financial.status"].create(
            {
                "instance_id": cls.store.id,
                "payment_gateway_id": cod_gw.id,
                "shopify_financial_status": "pending",
                "workflow_id": cls.workflow_cod.id,
            }
        )
        cls.product = cls.env["product.product"].create(
            {"name": "R2 Product", "type": "consu", "is_storable": True}
        )
        cls.partner = cls.env["res.partner"].create({"name": "Round2 Customer"})
        cls.warehouse = cls.env["stock.warehouse"].search([], limit=1)
    def _sale_order(self, name="R2-COD-001"):
        return self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "shopify_order_id": "990001",
                "shopify_instance_id": self.store.id,
                "shopify_payment_gateway": "cash_on_delivery",
                "order_line": [
                    (
                        0,
                        0,
                        {
                            "product_id": self.product.id,
                            "product_uom_qty": 1.0,
                            "price_unit": 100.0,
                        },
                    )
                ],
            }
        )

    def test_A01_cod_dispatch_alone_does_not_invoice(self):
        """A01 — transit dispatch without customer leg does not invoice."""
        order = self._sale_order("R2-A01")
        order.action_confirm()
        self.env["izone.shipment"].on_shopify_marked_fulfilled_ready_for_bosta(order)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment)
        self.assertFalse(shipment.customer_delivered)
        self.assertFalse(order.invoice_ids)

    def test_A02_stock_evidence_records_delivery_and_invoices(self):
        """A02/A03 — proven customer stock triggers invoice."""
        order = self._sale_order("R2-A02")
        order.action_confirm()
        picking = order.picking_ids[:1]
        picking.move_ids.write({"quantity": 1.0, "picked": True})
        picking.with_context(skip_sms=True).button_validate()
        self.env["izone.shipment"].sync_recorded_customer_delivery_from_stock(
            order, source="test"
        )
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment.customer_delivered)
        from odoo.addons.custom_odoo_shopify_connector.services.order_import_service import (
            OrderImportService,
        )

        svc = OrderImportService(self.env)
        self.assertTrue(svc.trigger_invoice_on_delivery(order, self.store))
        inv = order.invoice_ids.filtered(lambda m: m.move_type == "out_invoice" and m.state == "posted")
        self.assertTrue(inv)

    def test_A05_repeated_sync_idempotent(self):
        """A05 — repeated delivery sync does not duplicate."""
        order = self._sale_order("R2-A05")
        order.action_confirm()
        picking = order.picking_ids[:1]
        picking.move_ids.write({"quantity": 1.0, "picked": True})
        picking.with_context(skip_sms=True).button_validate()
        Shipment = self.env["izone.shipment"]
        Shipment.sync_recorded_customer_delivery_from_stock(order)
        Shipment.sync_recorded_customer_delivery_from_stock(order)
        self.assertEqual(
            Shipment.search_count([("sale_order_id", "=", order.id)]), 1
        )
        from odoo.addons.custom_odoo_shopify_connector.services.order_import_service import (
            OrderImportService,
        )

        OrderImportService(self.env).trigger_invoice_on_delivery(order, self.store)
        OrderImportService(self.env).trigger_invoice_on_delivery(order, self.store)
        self.assertEqual(
            len(order.invoice_ids.filtered(lambda m: m.move_type == "out_invoice" and m.state != "cancel")),
            1,
        )

    def test_R02_return_pending_before_receipt(self):
        """R02 — post-delivery return stays requested until receipt event."""
        order = self._sale_order("R2-R02")
        order.action_confirm()
        picking = order.picking_ids[:1]
        picking.move_ids.write({"quantity": 1.0, "picked": True})
        picking.with_context(skip_sms=True).button_validate()
        self.env["izone.shipment"].sync_recorded_customer_delivery_from_stock(order)
        refund = {
            "id": "9001",
            "refund_line_items": [
                {"line_item_id": order.order_line[0].shopify_line_item_id or str(order.order_line[0].id), "quantity": 1, "subtotal": 100}
            ],
        }
        ret = self.env["izone.return.order"].create_from_shopify_refund(order, refund)
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.picking_ids.filtered(lambda p: p.state == "done"))

    def test_R03_confirmed_receipt_validates_picking(self):
        """R03 — receipt event validates return stock leg."""
        order = self._sale_order("R2-R03")
        order.action_confirm()
        picking = order.picking_ids[:1]
        picking.move_ids.write({"quantity": 1.0, "picked": True})
        picking.with_context(skip_sms=True).button_validate()
        self.env["izone.shipment"].sync_recorded_customer_delivery_from_stock(order)
        line = order.order_line.filtered(lambda l: not l.display_type)[0]
        line.shopify_line_item_id = "li-r3"
        refund = {
            "id": "9002",
            "refund_line_items": [{"line_item_id": "li-r3", "quantity": 1, "subtotal": 100}],
        }
        ret = self.env["izone.return.order"].create_from_shopify_refund(order, refund)
        self.env["izone.return.order"].apply_return_event(ret, "return_pickup", "r3-pick")
        self.env["izone.return.order"].apply_return_event(
            ret, "return_received", "r3-recv", {ret.line_ids.id: 1}
        )
        self.assertTrue(ret.picking_ids.filtered(lambda p: p.state == "done"))
        self.assertIn(ret.state, ("partially_received", "warehouse_received", "completed"))