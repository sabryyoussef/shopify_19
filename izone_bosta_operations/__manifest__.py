{
    "name": "iZone Bosta Operations",
    "version": "19.0.1.0.0",
    "summary": "Standalone launcher for Bosta/Posta shipment, COD, and carrier finance operations.",
    "category": "Operations",
    "license": "LGPL-3",
    "author": "iZone / WorldPosta",
    "depends": ["custom_odoo_shopify_connector", "sale_management", "stock", "account"],
    "data": [
        "security/bosta_security.xml",
        "security/ir.model.access.csv",
        "views/bosta_operations_dashboard.xml",
        "views/bosta_operations_menus.xml",
    ],
    "installable": True,
    "application": True,
    "auto_install": False,
    "post_init_hook": "post_init_hook",
}