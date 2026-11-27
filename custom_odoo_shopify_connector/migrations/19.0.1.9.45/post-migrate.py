# -*- coding: utf-8 -*-
"""Phase 3E — sync posted adjustment messages; reconcile eligible batches (QA-safe)."""


def migrate(cr, version):
    cr.execute(
        """
        UPDATE shopify_financial_adjustment adj
        SET message = 'Journal entry ' || am.name || ' posted.'
        FROM account_move am
        WHERE adj.move_id = am.id
          AND am.state = 'posted'
          AND adj.category = 'posta_shipping_fee'
          AND adj.id != 576
          AND (
            adj.message IS NULL
            OR adj.message ILIKE '%generated (draft)%'
            OR adj.message ILIKE '%Document Draft%'
          )
        """
    )
    cr.execute(
        """
        UPDATE shopify_shipping_cost_line scl
        SET state = 'adjusted', message = NULL
        FROM shopify_financial_adjustment adj
        JOIN account_move am ON am.id = adj.move_id
        WHERE scl.posta_fee_adjustment_id = adj.id
          AND am.state = 'posted'
          AND scl.is_posta_fee_line
          AND scl.state = 'diff'
        """
    )