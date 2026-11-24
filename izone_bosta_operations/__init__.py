from . import models


def post_init_hook(env):
    """Grant administrators the Bosta Operations launcher group."""
    admin = env.ref("base.user_admin", raise_if_not_found=False)
    group = env.ref("izone_bosta_operations.group_bosta_operations_manager", raise_if_not_found=False)
    if admin and group and group not in admin.group_ids:
        admin.write({"group_ids": [(4, group.id)]})