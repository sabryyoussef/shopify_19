"""Feature flags for Phase A Shopify discount enrichment.

All flags default to disabled so live imports stay on the legacy path until
explicitly enabled after review.
"""

FLAG_PHASE_A = "shopify.discount.phase_a.enabled"
FLAG_METADATA = "shopify.discount.metadata.enabled"
FLAG_UPDATE_NORMALIZER = "shopify.discount.update_normalizer.enabled"
FLAG_CODES_ON_ORDER = "shopify.discount.codes.on_order"
FLAG_METADATA_WHEN_INVOICED = "shopify.discount.metadata_update_when_invoiced"
FLAG_BACKFILL = "shopify.discount.backfill.enabled"


def _param_true(env, key, default=False):
    ICP = env["ir.config_parameter"].sudo()
    raw = ICP.get_param(key, "True" if default else "False")
    return str(raw or "").strip().lower() in ("1", "true", "yes", "on")


def phase_a_enabled(env):
    return _param_true(env, FLAG_PHASE_A, default=False)


def metadata_enabled(env):
    return phase_a_enabled(env) and _param_true(env, FLAG_METADATA, default=False)


def update_normalizer_enabled(env):
    return phase_a_enabled(env) and _param_true(env, FLAG_UPDATE_NORMALIZER, default=False)


def codes_on_order_enabled(env):
    # Only meaningful when Phase A is on; default True once Phase A is enabled
    # unless explicitly disabled.
    if not phase_a_enabled(env):
        return False
    return _param_true(env, FLAG_CODES_ON_ORDER, default=True)


def metadata_update_when_invoiced(env):
    return _param_true(env, FLAG_METADATA_WHEN_INVOICED, default=True)


def backfill_enabled(env):
    return _param_true(env, FLAG_BACKFILL, default=False)


def set_flag(env, key, value):
    env["ir.config_parameter"].sudo().set_param(key, "True" if value else "False")
