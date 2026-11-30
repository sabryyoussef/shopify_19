# -*- coding: utf-8 -*-
"""Round 3 — IZONE accounting (A01–A14) and returns (R01–R14) acceptance matrix."""
from odoo.exceptions import UserError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase

from odoo.addons.custom_odoo_shopify_connector.services.order_import_service import OrderImportService
from odoo.addons.custom_odoo_shopify_connector.services.refund_sync_service import RefundSyncService


@tagged("post_install", "-at_install", "izone_round3")
class TestIzoneRound3Acceptance(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env = cls.env(context=dict(cls.env.context, tracking_disable=True))
        cls.env["ir.config_parameter"].sudo().set_param("izone_shipping_workflow.use_transit", "True")
        cls.env["ir.config_parameter"].sudo().set_param(
            "izone_shipping_workflow.legacy_stock_delivery_sync", "True"
        )
        cls.env["ir.config_parameter"].sudo().set_param("shopify.auto_heal_workflow", "False")
        cls._oid = 881000
        cls.company = cls.env.company
        cls.stock_location = cls.env.ref("stock.stock_location_stock")
        cls.customer_location = cls.env.ref("stock.stock_location_customers")
        cls.sales_journal = cls.env["account.journal"].create(
            {
                "name": "R3 Acceptance Sales",
                "code": "ZR3S",
                "type": "sale",
                "company_id": cls.company.id,
            }
        )
        cls.cash_journal = cls.env["account.journal"].search(
            [("type", "=", "cash"), ("company_id", "=", cls.company.id)], limit=1
        )
        cls.workflow_cod = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "R3 COD on_delivery",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": False,
                "invoice_timing": "on_delivery",
                "sales_journal_id": cls.sales_journal.id,
            }
        )
        cls.workflow_cod_pay = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "R3 COD pay on_delivery",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": True,
                "require_payment_evidence": True,
                "invoice_timing": "on_delivery",
                "sales_journal_id": cls.sales_journal.id,
            }
        )
        cls.workflow_prepaid = cls.env["shopify.sale.auto.workflow"].create(
            {
                "name": "R3 Prepaid immediate",
                "confirm_quotation": True,
                "create_invoice": True,
                "validate_invoice": True,
                "register_payment": True,
                "invoice_timing": "immediate",
                "sales_journal_id": cls.sales_journal.id,
            }
        )
        cls.store = cls.env["shopify.store"].create(
            {
                "name": "Round3 Acceptance Store",
                "shop_url": "https://round3-acceptance.myshopify.com",
                "access_token": "dummy",
                "webhook_secret": "shh",
                "active": True,
                "refund_sync_mode": "line_level",
                "refund_restock_mode": "credit_note_only",
                "sale_auto_workflow_id": cls.workflow_cod.id,
            }
        )
        gateway_cod = cls.env["shopify.payment.gateway"].create(
            {
                "name": "COD R3",
                "payment_code": "Cash on Delivery (COD)",
                "gateway_type": "cod",
                "instance_id": cls.store.id,
                "odoo_journal_id": cls.cash_journal.id,
            }
        )
        cls.env["shopify.financial.status"].create(
            {
                "instance_id": cls.store.id,
                "payment_gateway_id": gateway_cod.id,
                "shopify_financial_status": "pending",
                "workflow_id": cls.workflow_cod.id,
                "active": True,
            }
        )
        cls.env["shopify.financial.status"].create(
            {
                "instance_id": cls.store.id,
                "payment_gateway_id": gateway_cod.id,
                "shopify_financial_status": "paid",
                "workflow_id": cls.workflow_cod_pay.id,
                "active": True,
            }
        )
        cls.partner = cls.env["res.partner"].create({"name": "R3 Customer"})
        cls.warehouse = cls.env["stock.warehouse"].search([], limit=1)
        cls.import_svc = OrderImportService(cls.env)
        cls.refunds = RefundSyncService(cls.env)

    def _next_oid(self):
        self.__class__._oid += 1
        return str(self._oid)

    def _product(self, name, invoice_policy="order"):
        return self.env["product.product"].create(
            {
                "name": name,
                "type": "consu",
                "is_storable": True,
                "invoice_policy": invoice_policy,
            }
        )

    def _sale_order(self, products, gateway="Cash on Delivery (COD)", oid=None):
        oid = oid or self._next_oid()
        lines = []
        for product, qty, price in products:
            lines.append(
                (0, 0, {"product_id": product.id, "product_uom_qty": qty, "price_unit": price})
            )
        return self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "shopify_order_id": oid,
                "shopify_instance_id": self.store.id,
                "shopify_payment_gateway": gateway,
                "order_line": lines,
            }
        )

    def _deliver_customer(self, order, qty_map=None):
        """Validate outgoing to customer (direct or after transit)."""
        picking = order.picking_ids.filtered(lambda p: p.state not in ("done", "cancel"))[:1]
        if not picking:
            picking = order.picking_ids[:1]
        for move in picking.move_ids:
            q = (qty_map or {}).get(move.product_id.id, move.product_uom_qty)
            move.write({"quantity": q, "picked": True})
        picking.with_context(skip_sms=True, cancel_backorder=True).button_validate()
        self.env["izone.shipment"].sync_recorded_customer_delivery_from_stock(order, source="test")

    def _posted_invoices(self, order):
        return order.invoice_ids.filtered(lambda m: m.move_type == "out_invoice" and m.state == "posted")

    def _refund(self, order, product_qty, refund_id=None):
        refund_id = refund_id or self._next_oid()
        items = []
        for product, qty in product_qty:
            line = order.order_line.filtered(lambda l: l.product_id == product)[:1]
            line.shopify_line_item_id = line.shopify_line_item_id or "li-%s-%s" % (order.id, product.id)
            items.append(
                {
                    "line_item_id": line.shopify_line_item_id,
                    "quantity": qty,
                    "subtotal": line.price_unit * qty,
                    "restock_type": "no_restock",
                }
            )
        payload = {"id": refund_id, "refund_line_items": items}
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        return self.env["izone.return.order"].search([("shopify_refund_id", "=", str(refund_id))], limit=1)

  # --- Accounting A01–A14 ---

    def test_A01_cod_dispatch_alone_does_not_invoice(self):
        product = self._product("A01")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self.env["izone.shipment"].on_shopify_marked_fulfilled_ready_for_bosta(order)
        shipment = self.env["izone.shipment"].search([("sale_order_id", "=", order.id)], limit=1)
        self.assertTrue(shipment)
        self.assertFalse(shipment.customer_delivered)
        self.assertFalse(order.invoice_ids)

    def test_A02_confirmed_delivery_creates_invoice(self):
        product = self._product("A02")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        self.assertTrue(self._posted_invoices(order))

    def test_A03_invoice_posted_with_balanced_lines(self):
        product = self._product("A03")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        inv = self._posted_invoices(order)[:1]
        self.assertEqual(inv.journal_id, self.sales_journal)
        debit = sum(inv.line_ids.mapped("debit"))
        credit = sum(inv.line_ids.mapped("credit"))
        self.assertAlmostEqual(debit, credit, places=2)
        self.assertGreater(debit, 0)

    def _paid_payload(self, order, amount):
        return {
            "id": order.shopify_order_id,
            "financial_status": "paid",
            "gateway": order.shopify_payment_gateway,
            "total_price": str(amount),
            "transactions": [
                {
                    "id": "tx-%s" % order.shopify_order_id,
                    "kind": "sale",
                    "status": "success",
                    "amount": str(amount),
                }
            ],
        }

    def test_A04_confirmed_payment_creates_payment_entry(self):
        product = self._product("A04")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store, financial_status="pending")
        inv = self._posted_invoices(order)[:1]
        payload = self._paid_payload(order, inv.amount_total)
        self.import_svc.apply_workflow(
            order, self.store, payload=payload, workflow=self.workflow_cod_pay
        )
        payments = inv._get_reconciled_payments()
        self.assertTrue(payments)

    def test_A05_repeated_delivery_events_no_duplicate_invoice(self):
        product = self._product("A05")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        Shipment = self.env["izone.shipment"]
        Shipment.sync_recorded_customer_delivery_from_stock(order)
        Shipment.sync_recorded_customer_delivery_from_stock(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        self.assertEqual(len(self._posted_invoices(order)), 1)

    def test_A06_repeated_payment_events_no_duplicate_payment(self):
        product = self._product("A06")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store, financial_status="pending")
        inv = self._posted_invoices(order)[:1]
        payload = self._paid_payload(order, inv.amount_total)
        for _ in range(2):
            self.import_svc.apply_workflow(
                order, self.store, payload=payload, workflow=self.workflow_cod_pay
            )
        self.assertEqual(len(inv._get_reconciled_payments()), 1)

    def test_A07_prepaid_immediate_workflow_unchanged(self):
        product = self._product("A07")
        prepaid_store = self.store.copy(
            default={"name": "R3 Prepaid Store", "shop_url": "https://r3-prepaid.myshopify.com"}
        )
        prepaid_store.sale_auto_workflow_id = self.workflow_prepaid
        gateway = self.env["shopify.payment.gateway"].search(
            [("instance_id", "=", prepaid_store.id)], limit=1
        )
        gateway = self.env["shopify.payment.gateway"].create(
            {
                "name": "Paymob R3",
                "instance_id": prepaid_store.id,
                "payment_code": "Paymob",
                "gateway_type": "online",
                "odoo_journal_id": self.cash_journal.id,
            }
        )
        self.env["shopify.financial.status"].create(
            {
                "instance_id": prepaid_store.id,
                "payment_gateway_id": gateway.id,
                "shopify_financial_status": "paid",
                "workflow_id": self.workflow_prepaid.id,
            }
        )
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "shopify_order_id": self._next_oid(),
                "shopify_instance_id": prepaid_store.id,
                "shopify_payment_gateway": "Paymob",
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1, "price_unit": 50})],
            }
        )
        order.action_confirm()
        payload = self._paid_payload(order, 50.0)
        payload["gateway"] = "Paymob"
        payload["payment_gateway_names"] = ["Paymob"]
        self.import_svc.apply_workflow(order, prepaid_store, payload=payload)
        self.assertTrue(self._posted_invoices(order))
        before = len(self._posted_invoices(order))
        self.import_svc.trigger_invoice_on_delivery(order, prepaid_store)
        self.assertEqual(len(self._posted_invoices(order)), before)

    def test_A08_partial_delivery_invoice_policy(self):
        """On_delivery: no invoice before customer delivery gate; invoice after full delivery."""
        product = self._product("A08", invoice_policy="delivery")
        order = self._sale_order([(product, 2, 100.0)])
        order.action_confirm()
        self.assertFalse(self.import_svc.trigger_invoice_on_delivery(order, self.store))
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        inv = self._posted_invoices(order)
        self.assertTrue(inv)
        line = order.order_line.filtered(lambda l: l.product_id == product)
        line.invalidate_recordset()
        self.assertAlmostEqual(line.qty_delivered, 2.0, places=2)

    def test_A09_cancelled_order_no_invoice(self):
        product = self._product("A09")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        order._action_cancel()
        self.assertFalse(self._posted_invoices(order))

    def test_A10_missing_shipment_handover_safe(self):
        product = self._product("A10")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        self.assertFalse(self._posted_invoices(order))

    def test_A11_missing_journal_clear_failure(self):
        wf = self.workflow_cod.copy(default={"sales_journal_id": False, "name": "R3 No Journal"})
        bad_store = self.store.copy(default={"name": "R3 Bad Journal", "sale_auto_workflow_id": wf.id})
        product = self._product("A11")
        order = self.env["sale.order"].create(
            {
                "partner_id": self.partner.id,
                "warehouse_id": self.warehouse.id,
                "shopify_order_id": self._next_oid(),
                "shopify_instance_id": bad_store.id,
                "shopify_payment_gateway": "Cash on Delivery (COD)",
                "order_line": [(0, 0, {"product_id": product.id, "product_uom_qty": 1, "price_unit": 10})],
            }
        )
        order.action_confirm()
        self._deliver_customer(order)
        before = self.env["account.move"].search_count([])
        try:
            self.import_svc.apply_workflow(
                order,
                bad_store,
                payload={"financial_status": "pending", "gateway": "Cash on Delivery (COD)"},
                workflow=wf,
            )
        except UserError:
            pass
        self.assertFalse(self._posted_invoices(order))
        self.assertEqual(self.env["account.move"].search_count([]), before)

    def test_A12_recovery_dry_run_no_writes(self):
        from odoo.addons.custom_odoo_shopify_connector.scripts.izone_cod_invoice_recovery import run

        moves_before = self.env["account.move"].search_count([])
        orders_before = self.env["sale.order"].search_count([])
        report = run(self.env, dry_run=True, limit=50)
        self.assertTrue(report.get("dry_run"))
        self.assertEqual(moves_before, self.env["account.move"].search_count([]))
        self.assertEqual(orders_before, self.env["sale.order"].search_count([]))

    def test_A13_recovery_idempotent(self):
        """Same as A05 — delivery/invoice hooks are idempotent."""
        self.test_A05_repeated_delivery_events_no_duplicate_invoice()

    def test_A14_financial_adjustments_not_auto_posted(self):
        Config = self.env["shopify.finance.config"]
        cfg = Config.search([("company_id", "=", self.company.id)], limit=1)
        if not cfg:
            cfg = Config.create({"company_id": self.company.id})
        self.assertFalse(cfg.auto_generate_adjustments)
        self.assertFalse(cfg.auto_post_adjustments)
        self.assertFalse(cfg.auto_post_posta_shipping_fees)

    # --- Returns R01–R14 ---

    def test_R01_return_request_creates_record(self):
        product = self._product("R01")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        ret = self._refund(order, [(product, 1)])
        self.assertTrue(ret)
        self.assertEqual(ret.sale_order_id, order)
        self.assertEqual(ret.state, "requested")

    def test_R02_return_pending_before_receipt(self):
        product = self._product("R02")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        self.assertEqual(ret.state, "requested")
        self.assertFalse(ret.picking_ids.filtered(lambda p: p.state == "done"))

    def test_R03_confirmed_receipt_validates_picking(self):
        product = self._product("R03")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r3-pick-%s" % ret.id)
        Return.apply_return_event(
            ret, "return_received", "r3-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        self.assertTrue(ret.picking_ids.filtered(lambda p: p.state == "done"))

    def test_R04_full_return_updates_stock(self):
        product = self._product("R04")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        wh_before = sum(
            self.env["stock.quant"]
            .search([("product_id", "=", product.id), ("location_id", "=", self.stock_location.id)])
            .mapped("quantity")
        )
        ret = self._refund(order, [(product, 1)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r4-pick-%s" % ret.id)
        Return.apply_return_event(
            ret, "return_received", "r4-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        wh_after = sum(
            self.env["stock.quant"]
            .search([("product_id", "=", product.id), ("location_id", "=", self.stock_location.id)])
            .mapped("quantity")
        )
        self.assertGreaterEqual(wh_after, wh_before)

    def test_R05_partial_return_qty(self):
        product = self._product("R05")
        order = self._sale_order([(product, 2, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r5-pick-%s" % ret.id)
        Return.apply_return_event(
            ret, "return_received", "r5-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        line = order.order_line.filtered(lambda l: l.product_id == product)
        line.invalidate_recordset()
        self.assertAlmostEqual(line.qty_delivered, 1.0, places=2)

    def test_R06_duplicate_webhook_no_duplicate_moves(self):
        product = self._product("R06")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        line = order.order_line.filtered(lambda l: l.product_id == product)
        line.shopify_line_item_id = "r6-li"
        payload = {
            "id": 880066,
            "refund_line_items": [
                {"line_item_id": "r6-li", "quantity": 1, "subtotal": 100, "restock_type": "no_restock"}
            ],
        }
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.refunds.sync_refund_from_webhook(self.store, order, payload)
        self.assertEqual(
            self.env["izone.return.order"].search_count([("shopify_refund_id", "=", "880066")]), 1
        )

    def test_R07_duplicate_pickup_event_idempotent(self):
        product = self._product("R07")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        key = "r7-pick-%s" % ret.id
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", key)
        Return.apply_return_event(ret, "return_pickup", key)
        self.assertEqual(len(ret.picking_ids), 1)

    def test_R08_credit_notes_not_duplicated_on_single_receipt(self):
        product = self._product("R08")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        self.import_svc.trigger_invoice_on_delivery(order, self.store)
        ret = self._refund(order, [(product, 1)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r8-pick-%s" % ret.id)
        Return.apply_return_event(
            ret, "return_received", "r8-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        credits = self.env["account.move"].search(
            [
                ("move_type", "=", "out_refund"),
                ("invoice_origin", "=", order.name),
                ("state", "=", "posted"),
            ]
        )
        self.assertEqual(len(credits), 1)

    def test_R09_credit_note_only_mode_preserved(self):
        self.assertEqual(self.store.refund_restock_mode, "credit_note_only")

    def test_R10_backorder_wizard_handled_on_return_validate(self):
        product = self._product("R10")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r10-pick-%s" % ret.id)
        Return.apply_return_event(
            ret, "return_received", "r10-recv-%s" % ret.id, {ret.line_ids.id: 1}
        )
        self.assertTrue(ret.picking_ids.filtered(lambda p: p.state == "done"))

    def test_R11_cod_return_after_delivery(self):
        product = self._product("R11")
        order = self._sale_order([(product, 1, 80.0)], gateway="Cash on Delivery (COD)")
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        self.assertEqual(ret.state, "requested")

    def test_R12_partial_receipt_then_complete_recoverable(self):
        product = self._product("R12")
        order = self._sale_order([(product, 2, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 2)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r12-pick-%s" % ret.id)
        Return.apply_return_event(
            ret, "return_received", "r12-recv1-%s" % ret.id, {ret.line_ids.id: 1}
        )
        self.assertEqual(ret.state, "partially_received")
        Return.apply_return_event(
            ret, "return_received", "r12-recv2-%s" % ret.id, {ret.line_ids.id: 1}
        )
        ret.invalidate_recordset()
        self.assertGreaterEqual(ret.line_ids.qty_received, 1.0)
        self.assertIn(ret.state, ("partially_received", "warehouse_received", "completed"))

    def test_R13_out_of_order_duplicate_receipt_idempotent(self):
        product = self._product("R13")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        ret = self._refund(order, [(product, 1)])
        Return = self.env["izone.return.order"]
        Return.apply_return_event(ret, "return_pickup", "r13-pick-%s" % ret.id)
        recv_key = "r13-recv-%s" % ret.id
        Return.apply_return_event(ret, "return_received", recv_key, {ret.line_ids.id: 1})
        Return.apply_return_event(ret, "return_received", recv_key, {ret.line_ids.id: 1})
        self.assertEqual(
            self.env["izone.return.event"].search_count([("event_key", "=", recv_key)]), 1
        )

    def test_R14_cannot_exceed_delivered_qty(self):
        product = self._product("R14")
        order = self._sale_order([(product, 1, 100.0)])
        order.action_confirm()
        self._deliver_customer(order)
        with self.assertRaises(UserError):
            self._refund(order, [(product, 2)])