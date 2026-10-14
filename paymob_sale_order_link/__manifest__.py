{
    "name": "Paymob Transaction Sales Order Link",
    "version": "19.0.1.0.2",
    "summary": "Show the matched Odoo Sales Order on Paymob transactions",
    "license": "LGPL-3",
    "depends": ["petspot_paymob_sync", "custom_odoo_shopify_connector"],
    "data": [
        "views/paymob_transaction_views.xml",
        "views/shopify_order_map_views.xml",
        "views/shopify_order_map_menu.xml",
    ],
    "installable": True,
    "application": False,
}