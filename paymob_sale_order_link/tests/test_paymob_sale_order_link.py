from itertools import count
from uuid import uuid4

from lxml import etree

from odoo import Command
from odoo.exceptions import AccessError
from odoo.tests import TransactionCase, tagged


@tagged("post_install", "-at_install")
class TestPaymobSaleOrderLink(TransactionCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company = cls.env.company
        cls.partner = cls.env["res.partner"].create({"name": "Paymob link test"})
        cls.account = cls.env["paymob.sync.account"].search(
            [("company_id", "=", cls.company.id)], limit=1
        )
        if not cls.account:
            cls.account = cls.env["paymob.sync.account"].create(
                {"name": "Paymob link test", "company_id": cls.company.id}
            )

    def setUp(self):
        super().setUp()
        self.paymob_ids = count(990000001)

    def _ref(self):
        return "test-paymob-link-%s" % uuid4().hex

    def _order(self, company=None):
        company = company or self.company
        return self.env["sale.order"].with_company(company).create(
            {"partner_id": self.partner.id, "company_id": company.id}
        )

    def _payment(self, order, ref, kind="sale", status="success"):
        return self.env["shopify.external.payment"].create(
            {
                "sale_order_id": order.id,
                "external_payment_id": ref,
                "kind": kind,
                "status": status,
            }
        )

    def _transaction(
        self,
        ref,
        *,
        success=True,
        pending=False,
        transaction_type="sale",
        account=None,
    ):
        return self.env["paymob.sync.transaction"].create(
            {
                "account_id": (account or self.account).id,
                "paymob_id": next(self.paymob_ids),
                "merchant_order_id": ref or False,
                "transaction_date": "2026-10-01 12:00:00",
                "success": success,
                "pending": pending,
                "transaction_type": transaction_type,
            }
        )

    def test_exact_payment_reference_links_to_sales_order(self):
        order = self._order()
        ref = self._ref()
        self._payment(order, ref)
        transaction = self._transaction(ref)

        self.assertEqual(transaction.sale_order_id, order)

    def test_missing_reference_stays_unmatched(self):
        transaction = self._transaction(False)
        self.assertFalse(transaction.sale_order_id)

    def test_ambiguous_payment_reference_stays_unmatched(self):
        ref = self._ref()
        self._payment(self._order(), ref)
        self._payment(self._order(), ref)
        transaction = self._transaction(ref)

        self.assertFalse(transaction.sale_order_id)

    def test_duplicate_paymob_merchant_reference_stays_unmatched(self):
        ref = self._ref()
        self._payment(self._order(), ref)
        transactions = self.env["paymob.sync.transaction"].concat(
            self._transaction(ref), self._transaction(ref)
        )

        self.assertFalse(transactions.mapped("sale_order_id"))

    def test_duplicate_paymob_merchant_reference_across_companies_stays_unmatched(self):
        other_company = self.env["res.company"].create(
            {"name": "Paymob duplicate company", "currency_id": self.company.currency_id.id}
        )
        other_account = self.env["paymob.sync.account"].create(
            {"name": "Paymob duplicate account", "company_id": other_company.id}
        )
        ref = self._ref()
        self._payment(self._order(), ref)
        self._payment(self._order(company=other_company), ref)
        transactions = self.env["paymob.sync.transaction"].concat(
            self._transaction(ref), self._transaction(ref, account=other_account)
        )

        self.assertFalse(transactions.mapped("sale_order_id"))

    def test_failed_pending_refund_and_void_transactions_stay_unmatched(self):
        ref = self._ref()
        order = self._order()
        self._payment(order, ref)
        ineligible = self.env["paymob.sync.transaction"].concat(
            self._transaction(ref, success=False),
            self._transaction(ref, pending=True),
            self._transaction(ref, transaction_type="refund"),
            self._transaction(ref, transaction_type="void"),
        )

        self.assertFalse(ineligible.mapped("sale_order_id"))

    def test_cancelled_order_stays_unmatched(self):
        order = self._order()
        ref = self._ref()
        self._payment(order, ref)
        order.action_cancel()

        self.assertFalse(self._transaction(ref).sale_order_id)

    def test_company_mismatch_stays_unmatched(self):
        other_company = self.env["res.company"].create(
            {"name": "Paymob link other company", "currency_id": self.company.currency_id.id}
        )
        other_account = self.env["paymob.sync.account"].create(
            {"name": "Paymob link other account", "company_id": other_company.id}
        )
        ref = self._ref()
        self._payment(self._order(company=other_company), ref)

        self.assertFalse(self._transaction(ref, account=self.account).sale_order_id)

    def test_separate_transactions_link_to_separate_orders(self):
        first_order = self._order()
        second_order = self._order()
        first_ref, second_ref = self._ref(), self._ref()
        self._payment(first_order, first_ref)
        self._payment(second_order, second_ref)
        transactions = self.env["paymob.sync.transaction"].concat(
            self._transaction(first_ref), self._transaction(second_ref)
        )

        self.assertEqual(transactions.mapped("sale_order_id"), first_order | second_order)

    def test_compute_has_no_accounting_or_reconciliation_side_effects(self):
        order = self._order()
        ref = self._ref()
        self._payment(order, ref)
        transaction = self._transaction(ref)
        Payment = self.env["account.payment"]
        Move = self.env["account.move"]
        Reconciliation = self.env["shopify.paymob.reconciliation"]
        before = (Payment.search_count([]), Move.search_count([]), Reconciliation.search_count([]))

        self.assertEqual(transaction.sale_order_id, order)
        after = (Payment.search_count([]), Move.search_count([]), Reconciliation.search_count([]))

        self.assertEqual(after, before)

    def test_user_without_payment_reference_access_gets_no_link(self):
        order = self._order()
        ref = self._ref()
        payment = self._payment(order, ref)
        transaction = self._transaction(ref)
        groups = self.env.ref("base.group_user") | self.env.ref(
            "petspot_paymob_sync.group_paymob_sync_user"
        )
        user = self.env["res.users"].create(
            {
                "name": "Paymob link restricted reader",
                "login": "paymob-link-%s" % uuid4().hex,
                "company_id": self.company.id,
                "company_ids": [Command.set([self.company.id])],
                "group_ids": [Command.set(groups.ids)],
            }
        )
        with self.assertRaises(AccessError):
            payment.with_user(user).check_access("read")

        self.assertFalse(transaction.with_user(user).sale_order_id)

    def test_list_view_declares_clickable_many2one_field(self):
        field = self.env["paymob.sync.transaction"]._fields["sale_order_id"]
        view = self.env.ref("petspot_paymob_sync.view_paymob_sync_transaction_list")
        arch = etree.fromstring(
            self.env["paymob.sync.transaction"].get_view(
                view_id=view.id, view_type="list"
            )["arch"]
        )
        nodes = arch.xpath("//list/field[@name='sale_order_id']")

        self.assertEqual(field.type, "many2one")
        self.assertEqual(field.comodel_name, "sale.order")
        self.assertTrue(field.readonly)
        self.assertEqual(len(nodes), 1)
        self.assertEqual(nodes[0].get("string"), "Odoo Sales Order")

    def test_batch_compute_query_count_does_not_scale_per_row(self):
        rows = []
        for _index in range(12):
            order = self._order()
            ref = self._ref()
            self._payment(order, ref)
            rows.append(self._transaction(ref))
        transactions = self.env["paymob.sync.transaction"].concat(*rows)
        self.env.flush_all()

        with self.assertQueryCount(3):
            transactions._compute_sale_order_id()
    # --- WP1 UAT navigation fix -------------------------------------------
    def test_list_view_has_open_sale_order_button(self):
        arch = etree.fromstring(
            self.env["paymob.sync.transaction"].get_view(view_type="list")["arch"]
        )
        buttons = arch.xpath("//list/button[@name='action_open_sale_order']")
        self.assertEqual(len(buttons), 1)
        self.assertEqual(buttons[0].get("type"), "object")

    def test_form_view_shows_sale_order_field(self):
        arch = etree.fromstring(
            self.env["paymob.sync.transaction"].get_view(view_type="form")["arch"]
        )
        nodes = arch.xpath("//field[@name='sale_order_id']")
        self.assertEqual(len(nodes), 1)
        self.assertNotIn("no_open", nodes[0].get("options") or "")

    def test_action_open_sale_order_targets_matched_order(self):
        order = self._order()
        ref = self._ref()
        self._payment(order, ref)
        transaction = self._transaction(ref)
        action = transaction.action_open_sale_order()
        self.assertEqual(action["res_model"], "sale.order")
        self.assertEqual(action["res_id"], order.id)

    def test_action_open_sale_order_unmatched_returns_false(self):
        transaction = self._transaction(self._ref())
        self.assertFalse(transaction.action_open_sale_order())

    def test_order_map_form_renders_sale_order_readonly_link(self):
        arch = etree.fromstring(
            self.env["shopify.order.map"].get_view(view_type="form")["arch"]
        )
        nodes = arch.xpath("//field[@name='odoo_order_id']")
        self.assertEqual(len(nodes), 1)
        self.assertNotIn("no_open", nodes[0].get("options") or "")
