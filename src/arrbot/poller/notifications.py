"""Grouped first-episode and download-completion notification dispatchers."""

from __future__ import annotations

import logging
from collections.abc import Callable
from datetime import datetime
from typing import TYPE_CHECKING, Protocol

import discord

from arrbot.arr_service import ArrService, LibraryItem
from arrbot.config import AppConfig
from arrbot.db import MediaRequest
from arrbot.discord_notify import notify_users
from arrbot.poller.helpers import resolve_media_metadata
from arrbot.views import build_completion_embed, build_first_episode_embed

if TYPE_CHECKING:
    from discord.ext import commands

NotificationEntry = tuple[MediaRequest, LibraryItem | None, str | None]
GroupKey = tuple[str, int | str, str | None, int | None]


class _DownloadEmbedBuilder(Protocol):
    def __call__(
        self,
        *,
        title: str,
        media_type: str,
        external_id: int | None,
        year: int | None,
        season_label: str | None,
        description: str | None,
        poster_url: str | None,
        timestamp: datetime | None,
    ) -> discord.Embed: ...


async def _send_grouped_notifications(
    *,
    bot: commands.Bot,
    config: AppConfig,
    arr: ArrService,
    log: logging.Logger,
    groups: dict[GroupKey, list[NotificationEntry]],
    build_message: Callable[[MediaRequest, str | None], str],
    build_embed: _DownloadEmbedBuilder,
    log_prefix: str,
) -> None:
    """Resolve metadata, build embeds, and dispatch grouped media alerts."""
    for group in groups.values():
        group.sort(key=lambda entry: (entry[0].created_at, entry[0].id))
        primary_req, primary_lib, season_label = group[0]
        resolved_lib = next(
            (lib for _, lib, _ in group if lib is not None),
            primary_lib,
        )
        resolved_external_id = (
            primary_req.external_id
            if primary_req.external_id > 0
            else (
                resolved_lib.external_id
                if resolved_lib is not None and resolved_lib.external_id > 0
                else None
            )
        )
        poster_url, overview = await resolve_media_metadata(
            arr, [(r, lib) for r, lib, _ in group], primary_req
        )
        message = build_message(primary_req, season_label)
        request_ids = [r.id for r, _, _ in group]
        user_ids = [r.user_id for r, _, _ in group]
        embed = build_embed(
            title=primary_req.title,
            media_type=primary_req.media_type,
            external_id=resolved_external_id,
            year=resolved_lib.year if resolved_lib is not None else None,
            season_label=season_label,
            description=overview,
            poster_url=poster_url,
            timestamp=primary_req.updated_at,
        )
        await notify_users(
            bot,
            config,
            user_ids,
            message,
            embed=embed,
            prefer_channel=True,
        )
        log.info(
            "%s request_ids=%s user_ids=%s media_type=%s title=%r season=%r",
            log_prefix,
            request_ids,
            list(dict.fromkeys(user_ids)),
            primary_req.media_type,
            primary_req.title,
            season_label,
        )


def _first_episode_message(primary_req: MediaRequest, season_label: str | None) -> str:
    season_part = f" ({season_label})" if season_label else ""
    return (
        f"The first episode of **{primary_req.title}**{season_part} "
        f"has finished downloading!"
    )


def _completion_message(primary_req: MediaRequest, season_label: str | None) -> str:
    media_label = "movie" if primary_req.media_type == "movie" else "TV series"
    if season_label:
        return (
            f"All episodes of the {media_label} **{primary_req.title}** "
            f"({season_label}) have finished downloading!"
        )
    return f"The {media_label} **{primary_req.title}** has finished downloading!"


def _build_first_episode_notification_embed(
    *,
    title: str,
    media_type: str,
    external_id: int | None,
    year: int | None,
    season_label: str | None,
    description: str | None,
    poster_url: str | None,
    timestamp: datetime | None,
) -> discord.Embed:
    return build_first_episode_embed(
        title=title,
        media_type=media_type,
        external_id=external_id,
        year=year,
        season_label=season_label,
        description=description,
        poster_url=poster_url,
        downloaded_at=timestamp,
    )


def _build_completion_notification_embed(
    *,
    title: str,
    media_type: str,
    external_id: int | None,
    year: int | None,
    season_label: str | None,
    description: str | None,
    poster_url: str | None,
    timestamp: datetime | None,
) -> discord.Embed:
    return build_completion_embed(
        title=title,
        media_type=media_type,
        external_id=external_id,
        year=year,
        season_label=season_label,
        description=description,
        poster_url=poster_url,
        completed_at=timestamp,
    )


async def send_first_episode_notifications(
    *,
    bot: commands.Bot,
    config: AppConfig,
    arr: ArrService,
    log: logging.Logger,
    groups: dict[GroupKey, list[NotificationEntry]],
) -> None:
    """Send combined first-episode embeds and alerts for TV season request groups."""
    await _send_grouped_notifications(
        bot=bot,
        config=config,
        arr=arr,
        log=log,
        groups=groups,
        build_message=_first_episode_message,
        build_embed=_build_first_episode_notification_embed,
        log_prefix="First episode downloaded",
    )


async def send_completion_notifications(
    *,
    bot: commands.Bot,
    config: AppConfig,
    arr: ArrService,
    log: logging.Logger,
    groups: dict[GroupKey, list[NotificationEntry]],
) -> None:
    """Send combined completion embeds and alerts for finished media requests."""
    await _send_grouped_notifications(
        bot=bot,
        config=config,
        arr=arr,
        log=log,
        groups=groups,
        build_message=_completion_message,
        build_embed=_build_completion_notification_embed,
        log_prefix="Completed",
    )
