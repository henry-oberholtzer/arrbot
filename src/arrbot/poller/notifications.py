"""Grouped first-episode and download-completion notification dispatchers."""

from __future__ import annotations

import logging
from typing import TYPE_CHECKING

from arrbot.arr_service import ArrService, LibraryItem
from arrbot.config import AppConfig
from arrbot.db import MediaRequest
from arrbot.discord_notify import notify_users
from arrbot.poller.helpers import resolve_media_metadata
from arrbot.views import build_completion_embed

if TYPE_CHECKING:
    from discord.ext import commands

NotificationEntry = tuple[MediaRequest, LibraryItem | None, str | None]
GroupKey = tuple[str, int | str, str | None, int | None]


async def send_first_episode_notifications(
    *,
    bot: commands.Bot,
    config: AppConfig,
    log: logging.Logger,
    groups: dict[GroupKey, list[NotificationEntry]],
) -> None:
    """Send combined first-episode download alerts for TV season request groups."""
    for group in groups.values():
        group.sort(key=lambda entry: (entry[0].created_at, entry[0].id))
        primary_req, _, season_label = group[0]
        user_ids = [r.user_id for r, _, _ in group]
        season_part = f" ({season_label})" if season_label else ""
        message = (
            f"The first episode of **{primary_req.title}**{season_part} "
            f"has finished downloading!"
        )
        await notify_users(
            bot,
            config,
            user_ids,
            message,
            prefer_channel=True,
        )
        log.info(
            "First episode downloaded request_ids=%s user_ids=%s title=%r season=%r",
            [r.id for r, _, _ in group],
            list(dict.fromkeys(user_ids)),
            primary_req.title,
            season_label,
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

        media_label = "movie" if primary_req.media_type == "movie" else "TV series"
        if season_label:
            message = (
                f"All episodes of the {media_label} **{primary_req.title}** "
                f"({season_label}) have finished downloading!"
            )
        else:
            message = (
                f"The {media_label} **{primary_req.title}** has finished downloading!"
            )
        request_ids = [r.id for r, _, _ in group]
        user_ids = [r.user_id for r, _, _ in group]
        embed = build_completion_embed(
            title=primary_req.title,
            media_type=primary_req.media_type,
            external_id=resolved_external_id,
            year=resolved_lib.year if resolved_lib is not None else None,
            season_label=season_label,
            description=overview,
            poster_url=poster_url,
            completed_at=primary_req.updated_at,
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
            "Completed request_ids=%s user_ids=%s media_type=%s title=%r season=%r",
            request_ids,
            list(dict.fromkeys(user_ids)),
            primary_req.media_type,
            primary_req.title,
            season_label,
        )
