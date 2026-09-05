"""Post-migrate Phase A discount enrichment (19.0.1.9.8)."""


def migrate(cr, version):
    flags = [
        ("shopify.discount.phase_a.enabled", "False"),
        ("shopify.discount.metadata.enabled", "False"),
        ("shopify.discount.update_normalizer.enabled", "False"),
        ("shopify.discount.codes.on_order", "True"),
        ("shopify.discount.metadata_update_when_invoiced", "True"),
        ("shopify.discount.backfill.enabled", "False"),
    ]
    for key, value in flags:
        cr.execute("SELECT 1 FROM ir_config_parameter WHERE key=%s", (key,))
        if not cr.fetchone():
            cr.execute(
                """
                INSERT INTO ir_config_parameter
                    (key, value, create_uid, write_uid, create_date, write_date)
                VALUES (%s, %s, 1, 1, NOW(), NOW())
                """,
                (key, value),
            )
