"""Discord permission helpers for admin checks."""

from __future__ import annotations

from typing import Any

from arrbot.config import AppConfig


def is_admin(user: Any, config: AppConfig) -> bool:
    """Return True if a Discord user/member matches configured admin user or role IDs."""
    user_id = getattr(user, "id", None)
    if user_id in config.discord.admin_user_ids:
        return True

    roles = getattr(user, "roles", None) or ()
    admin_roles = set(config.discord.admin_role_ids)
    if admin_roles:
        return any(getattr(role, "id", None) in admin_roles for role in roles)
    return False
