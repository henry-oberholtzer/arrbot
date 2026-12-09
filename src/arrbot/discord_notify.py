"""Shared Discord channel and direct-message notification helpers."""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

import discord

from arrbot.config import AppConfig
from arrbot.logger import log_api_error

if TYPE_CHECKING:
    from discord.ext import commands


async def resolve_channel(bot: commands.Bot, channel_id: int) -> Any | None:
    """Resolve a Discord channel from cache or API, logging failures."""
    channel = bot.get_channel(channel_id)
    if channel is not None:
        return channel
    try:
        return await bot.fetch_channel(channel_id)
    except discord.DiscordException as exc:
        log_api_error(
            service="discord",
            operation="fetch_channel",
            error=exc,
            context=f"channel_id={channel_id}",
        )
        return None


async def resolve_user(bot: commands.Bot, user_id: int) -> Any | None:
    """Resolve a Discord user from cache or API, logging failures."""
    user = bot.get_user(user_id)
    if user is not None:
        return user
    try:
        return await bot.fetch_user(user_id)
    except discord.DiscordException as exc:
        log_api_error(
            service="discord",
            operation="fetch_user",
            error=exc,
            user_id=user_id,
        )
        return None


async def _send_dm(bot: commands.Bot, user_id: int, message: str, *, embed: discord.Embed | None) -> bool:
    user = await resolve_user(bot, user_id)
    if user is None:
        return False
    try:
        kwargs: dict[str, Any] = {}
        if embed is not None:
            kwargs["embed"] = embed
        await user.send(message, **kwargs)
        return True
    except discord.DiscordException as exc:
        log_api_error(
            service="discord",
            operation="notify_user_dm",
            error=exc,
            user_id=user_id,
        )
        return False


async def _send_channel(
    bot: commands.Bot,
    channel_id: int | None,
    user_id: int,
    message: str,
    *,
    embed: discord.Embed | None,
) -> bool:
    if channel_id is None:
        return False
    channel = await resolve_channel(bot, channel_id)
    if channel is None:
        return False
    try:
        kwargs: dict[str, Any] = {}
        if embed is not None:
            kwargs["embed"] = embed
        await channel.send(f"<@{user_id}> {message}", **kwargs)
        return True
    except discord.DiscordException as exc:
        log_api_error(
            service="discord",
            operation="notify_user_channel",
            error=exc,
            user_id=user_id,
        )
        return False


async def notify_user(
    bot: commands.Bot,
    config: AppConfig,
    user_id: int,
    message: str,
    *,
    embed: discord.Embed | None = None,
    prefer_channel: bool = False,
) -> bool:
    """Send a notification to a user via DM or configured notification channel with fallback."""
    channel_id = config.discord.notification_channel_id
    if prefer_channel:
        if await _send_channel(bot, channel_id, user_id, message, embed=embed):
            return True
        return await _send_dm(bot, user_id, message, embed=embed)

    if await _send_dm(bot, user_id, message, embed=embed):
        return True
    return await _send_channel(bot, channel_id, user_id, message, embed=embed)
