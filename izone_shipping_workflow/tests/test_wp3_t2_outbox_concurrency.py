# -*- coding: utf-8 -*-
"""Self-contained two-connection qualification for durable identity allocation."""

import threading
import uuid
from unittest.mock import patch

import odoo
from odoo import SUPERUSER_ID, api
from odoo.modules.registry import Registry
from odoo.orm.environments import Transaction
from odoo.sql_db import db_connect
from odoo.tests import BaseCase, get_db_name, tagged

from odoo.addons.izone_shipping_workflow.services import bosta_outbox_durable


@tagged("post_install", "-at_install", "wp3_t2_concurrency", "wp3_qualification")
class TestWp3T2ConcurrentOutboxBarrier(BaseCase):
    def test_two_connections_barrier_allocate_identity(self):
        dbname = get_db_name()
        real_registry = Registry(dbname)

        class IndependentRegistry:
            def cursor(self):
                cr = db_connect(dbname).cursor()
                cr.execute("SET lock_timeout = '5s'")
                cr.execute("SET statement_timeout = '30s'")
                cr.transaction = Transaction(real_registry)
                return cr

        registry = IndependentRegistry()
        with patch.object(odoo.modules.module, "current_test", False):
            with registry.cursor() as cr:
                env = api.Environment(cr, SUPERUSER_ID, {})
                company_id = env.company.id

            key = "wp3:t2:combined:%s" % uuid.uuid4().hex
            barrier = threading.Barrier(2, timeout=30)
            results = []
            errors = []

            def worker():
                try:
                    barrier.wait()
                    results.append(
                        bosta_outbox_durable.allocate_identity(registry, company_id, key)
                    )
                except Exception as exc:
                    errors.append(exc)

            workers = [threading.Thread(target=worker) for _index in range(2)]
            for worker_thread in workers:
                worker_thread.start()
            for worker_thread in workers:
                worker_thread.join(90)

            self.assertFalse(any(worker_thread.is_alive() for worker_thread in workers))
            self.assertFalse(errors, errors)
            self.assertEqual(len(results), 2)
            self.assertEqual(results[0], results[1])
            with registry.cursor() as cr:
                cr.execute(
                    """
                    SELECT COUNT(*), MIN(global_reconciliation_ref), MAX(global_reconciliation_ref)
                    FROM izone_bosta_outbound_outbox
                    WHERE company_id = %s AND reconciliation_key = %s
                    """,
                    [company_id, key],
                )
                count, minimum, maximum = cr.fetchone()
            self.assertEqual(count, 1)
            self.assertEqual(minimum, maximum)
            self.assertEqual(minimum, results[0])
