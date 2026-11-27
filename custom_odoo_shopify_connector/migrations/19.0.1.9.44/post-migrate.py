# -*- coding: utf-8 -*-
"""Backfill settlement_source from adapter labels (WP1060 Phase 3D)."""


def migrate(cr, version):
    cr.execute(
        """
        UPDATE shopify_posta_shipping_fee_batch
        SET settlement_source = CASE
            WHEN mock_adapter_label ILIKE '%LIVE%' THEN 'live_bosta'
            WHEN mock_adapter_label ILIKE '%MOCK%' THEN 'synthetic_mock'
            ELSE 'manual_ui'
        END
        WHERE settlement_source IS NULL OR settlement_source = 'manual_ui'
        """
    )
    cr.execute(
        """
        UPDATE shopify_posta_shipping_fee_batch
        SET accounting_state = 'pending'
        WHERE state != 'done' AND accounting_state = 'complete'
        """
    )