"""Shared Discord channel and direct-message notification helpers."""

from __future__ import annotations

from collections.abc import Sequence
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
    fetch_channel = getattr(bot, "fetch_channel", None)
    if not callable(fetch_channel):
        return None
    try:
        return await fetch_channel(channel_id)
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


async def _send_dm(
    bot: commands.Bot, user_id: int, message: str, *, embed: discord.Embed | None
) -> bool:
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


async def _post_to_channel(
    bot: commands.Bot,
    channel_id: int,
    content: str,
    *,
    embed: discord.Embed | None,
    operation: str,
    user_id: int | None = None,
    context: str | None = None,
) -> bool:
    channel = await resolve_channel(bot, channel_id)
    if channel is None:
        return False
    try:
        kwargs: dict[str, Any] = {}
        if embed is not None:
            kwargs["embed"] = embed
        await channel.send(content, **kwargs)
        return True
    except discord.DiscordException as exc:
        log_api_error(
            service="discord",
            operation=operation,
            error=exc,
            user_id=user_id,
            context=context,
        )
        return False


async def _send_channel(
    bot: commands.Bot,
    channel_id: int | None,
    user_ids: Sequence[int],
    message: str,
    *,
    embed: discord.Embed | None,
) -> bool:
    if channel_id is None or not user_ids:
        return False
    mentions = " ".join(f"<@{uid}>" for uid in user_ids)
    return await _post_to_channel(
        bot,
        channel_id,
        f"{message} {mentions}",
        embed=embed,
        operation="notify_user_channel",
        user_id=user_ids[0],
    )


async def send_notification_channel(
    bot: commands.Bot,
    config: AppConfig,
    message: str,
    *,
    embed: discord.Embed | None = None,
) -> bool:
    """Post a broadcast message to the configured notification channel, if any."""
    channel_id = config.discord.notification_channel_id
    if channel_id is None:
        return False
    return await _post_to_channel(
        bot,
        channel_id,
        message,
        embed=embed,
        operation="send_notification_channel",
        context=f"channel_id={channel_id}",
    )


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
    return await notify_users(
        bot,
        config,
        [user_id],
        message,
        embed=embed,
        prefer_channel=prefer_channel,
    )


async def notify_users(
    bot: commands.Bot,
    config: AppConfig,
    user_ids: Sequence[int],
    message: str,
    *,
    embed: discord.Embed | None = None,
    prefer_channel: bool = False,
) -> bool:
    """Notify one or more users together in one channel message or via DM fallback."""
    unique_ids = list(dict.fromkeys(user_ids))
    if not unique_ids:
        return False

    channel_id = config.discord.notification_channel_id
    if prefer_channel:
        if await _send_channel(bot, channel_id, unique_ids, message, embed=embed):
            return True
        any_dm_sent = False
        for uid in unique_ids:
            if await _send_dm(bot, uid, message, embed=embed):
                any_dm_sent = True
        return any_dm_sent

    failed_ids: list[int] = []
    any_dm_sent = False
    for uid in unique_ids:
        if await _send_dm(bot, uid, message, embed=embed):
            any_dm_sent = True
        else:
            failed_ids.append(uid)

    if not failed_ids:
        return any_dm_sent
    channel_sent = await _send_channel(
        bot, channel_id, failed_ids, message, embed=embed
    )
    return any_dm_sent or channel_sent
