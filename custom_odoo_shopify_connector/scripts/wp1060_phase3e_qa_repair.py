#!/usr/bin/env python3
"""WP1060 Phase 3E QA repair — messages, cost states, batch lifecycle (not JE 929)."""
import odoo
from odoo import api, SUPERUSER_ID


def main():
    odoo.tools.config.parse_config([])
    db = odoo.tools.config["db_name"] or "odoo_wp1060_qa"
    with odoo.registry(db).cursor() as cr:
        env = api.Environment(cr, SUPERUSER_ID, {})
        Adjustment = env["shopify.financial.adjustment"].sudo()
        for adj_id in (279, 280, 281, 577, 578, 579, 669):
            adj = Adjustment.browse(adj_id)
            if adj.exists() and adj.move_id and adj.move_id.state == "posted":
                adj._sync_message_with_move()
        adj576 = Adjustment.browse(576)
        if adj576.exists():
            pass  # preserve finance correction message
        Batch = env["shopify.posta.shipping.fee.batch"].sudo()
        for bid in (89, 90, 91, 118, 121):
            batch = Batch.browse(bid)
            if not batch.exists():
                continue
            if batch.id in (89, 91):
                batch._auto_reconcile_batch_state()
            else:
                batch.try_auto_close_from_accounting()
        cr.commit()
        print("phase3e_qa_repair_ok")


if __name__ == "__main__":
    main()