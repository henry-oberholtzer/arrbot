"""Discord bot setup, slash commands, and global error handling."""

from __future__ import annotations

from arrbot.bot.constants import (
    INCOMPLETE_REQUEST_STATUSES,
    REQUEST_DISMISS_AFTER_SECONDS,
    REQUIRED_BOT_PERMISSIONS,
    ApprovalDispatcher,
    DiscordConnectionError,
    build_invite_url,
)
from arrbot.bot.deletion import DeleteCommandsMixin
from arrbot.bot.deletion_helpers import DeletionHelpersMixin
from arrbot.bot.messaging import (
    _build_description_embeds,
    _build_requests_embeds,
    _chunk_lines,
    _edit_or_send,
    _send_interaction_message,
)
from arrbot.bot.reports import ReportCommandsMixin
from arrbot.bot.requests import RequestCommandsMixin
from arrbot.bot.status import StatusCommandsMixin
from arrbot.bot.sync import SyncCommandsMixin


class ArrBot(
    RequestCommandsMixin,
    DeletionHelpersMixin,
    DeleteCommandsMixin,
    StatusCommandsMixin,
    SyncCommandsMixin,
    ReportCommandsMixin,
):
    """Discord bot managing media requests and deletions for Radarr and Sonarr."""


__all__ = [
    "INCOMPLETE_REQUEST_STATUSES",
    "REQUEST_DISMISS_AFTER_SECONDS",
    "REQUIRED_BOT_PERMISSIONS",
    "ApprovalDispatcher",
    "ArrBot",
    "DiscordConnectionError",
    "_build_description_embeds",
    "_build_requests_embeds",
    "_chunk_lines",
    "_edit_or_send",
    "_send_interaction_message",
    "build_invite_url",
]
