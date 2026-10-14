"""Preserve administrator-selected Shopify cron states on future upgrades."""


def migrate(cr, version):
    cr.execute(
        """
        UPDATE ir_model_data
           SET noupdate = TRUE,
               write_date = NOW()
         WHERE module = 'custom_odoo_shopify_connector'
           AND model = 'ir.cron'
           AND noupdate IS NOT TRUE
        """
    )
