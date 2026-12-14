"""Shared Discord permissions, exceptions, constants, and invite URL builder."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import discord

from arrbot.db import PendingApproval, RequestStatus

ApprovalDispatcher = Callable[[PendingApproval], Awaitable[None]]

REQUIRED_BOT_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    use_application_commands=True,
)


class DiscordConnectionError(RuntimeError):
    """Raised when startup Discord connection or application verification fails."""


def build_invite_url(application_id: int, *, guild_id: int | None = None) -> str:
    """Build the Discord OAuth2 invite URL with the permissions arrbot requires."""
    guild = (
        discord.Object(id=guild_id) if guild_id is not None else discord.utils.MISSING
    )
    return discord.utils.oauth_url(
        application_id,
        permissions=REQUIRED_BOT_PERMISSIONS,
        guild=guild,
        scopes=("bot", "applications.commands"),
    )


INCOMPLETE_REQUEST_STATUSES = frozenset(
    {
        RequestStatus.PENDING_APPROVAL,
        RequestStatus.APPROVED,
        RequestStatus.PENDING,
        RequestStatus.DOWNLOADING,
    }
)
REQUEST_DISMISS_AFTER_SECONDS = 10.0
