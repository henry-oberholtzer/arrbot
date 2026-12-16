"""Discord embed builders for media previews, download completions, and reports."""

from __future__ import annotations

from datetime import UTC, datetime

import discord

from arrbot.arr_service import (
    LibraryItem,
    MediaSearchResult,
    SeasonSelection,
    build_external_media_url,
    format_season_label,
    is_http_url,
)
from arrbot.db import MediaReport, ReportStatus
from arrbot.views.helpers import _truncate, _truncate_description
from arrbot.views.models import DeleteTarget


def build_media_preview_embed(
    result: MediaSearchResult | LibraryItem | DeleteTarget,
    *,
    season: SeasonSelection | None = None,
) -> discord.Embed:
    """Build an embed displaying a media search, library, or delete target and its poster."""
    year_suffix = f" ({result.year})" if result.year else ""
    season_opt = (
        result.get_season_option(season) if isinstance(result, DeleteTarget) else None
    )
    is_pending_preview = (
        season_opt.is_pending
        if season_opt is not None
        else (result.is_pending if isinstance(result, DeleteTarget) else False)
    )
    pending_suffix = " [Pending]" if is_pending_preview else ""
    title = _truncate(f"{result.title}{year_suffix}{pending_suffix}", 256)
    description = _truncate_description(result.overview)

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.blurple(),
    )

    has_poster = is_http_url(result.poster_url)
    if has_poster:
        embed.set_image(url=result.poster_url)

    if isinstance(result, DeleteTarget):
        footer_parts: list[str] = []
        if season_opt is not None:
            part = (
                f"{season_opt.selection.label} • {season_opt.status_label}"
                if season_opt.status_label
                else season_opt.selection.label
            )
            footer_parts.append(part)
        elif result.status_summary:
            footer_parts.append(result.status_summary)
        if not has_poster:
            footer_parts.append("No poster available")
        if footer_parts:
            embed.set_footer(text=" • ".join(footer_parts))
    elif isinstance(result, LibraryItem):
        footer_parts: list[str] = []
        if (
            season is not None
            and not season.future_seasons
            and season.season_number is not None
        ):
            s_info = result.get_season(season.season_number)
            if s_info is not None:
                footer_parts.append(
                    f"{season.label} • {s_info.episode_file_count}/{s_info.total_episode_count} episodes • {s_info.size_on_disk_gb:.1f} GB"
                )
            else:
                footer_parts.append(
                    f"{season.label} • On disk: {result.size_on_disk_gb:.1f} GB"
                )
        else:
            footer_parts.append(f"On disk: {result.size_on_disk_gb:.1f} GB")
        if not has_poster:
            footer_parts.append("No poster available")
        embed.set_footer(text=" • ".join(footer_parts))
    elif not has_poster:
        embed.set_footer(text="No poster available")
    return embed


def _build_download_embed(
    *,
    title: str,
    media_type: str,
    external_id: int | None = None,
    year: int | None = None,
    season_label: str | None = None,
    description: str | None = None,
    poster_url: str | None = None,
    timestamp: datetime | None = None,
    color: discord.Color,
    footer_text: str,
) -> discord.Embed:
    """Build a download notification embed with poster, overview, and external link."""
    year_suffix = f" ({year})" if year else ""
    season_suffix = f" — {season_label}" if season_label else ""
    embed_title = _truncate(f"{title}{year_suffix}{season_suffix}", 256)
    embed_description = _truncate_description(description)
    if timestamp is None:
        resolved_timestamp = datetime.now(UTC)
    elif timestamp.tzinfo is None:
        resolved_timestamp = timestamp.replace(tzinfo=UTC)
    else:
        resolved_timestamp = timestamp.astimezone(UTC)

    embed = discord.Embed(
        title=embed_title,
        url=build_external_media_url(media_type, external_id),
        description=embed_description,
        color=color,
        timestamp=resolved_timestamp,
    )
    embed.set_footer(text=footer_text)
    if is_http_url(poster_url):
        embed.set_image(url=poster_url)
    return embed


def build_first_episode_embed(
    *,
    title: str,
    media_type: str,
    external_id: int | None = None,
    year: int | None = None,
    season_label: str | None = None,
    description: str | None = None,
    poster_url: str | None = None,
    downloaded_at: datetime | None = None,
) -> discord.Embed:
    """Build an embed notifying requester(s) that the first episode finished downloading."""
    return _build_download_embed(
        title=title,
        media_type=media_type,
        external_id=external_id,
        year=year,
        season_label=season_label,
        description=description,
        poster_url=poster_url,
        timestamp=downloaded_at,
        color=discord.Color.blue(),
        footer_text="First Episode Downloaded",
    )


def build_completion_embed(
    *,
    title: str,
    media_type: str,
    external_id: int | None = None,
    year: int | None = None,
    season_label: str | None = None,
    description: str | None = None,
    poster_url: str | None = None,
    completed_at: datetime | None = None,
) -> discord.Embed:
    """Build an embed notifying requester(s) that their requested media finished downloading."""
    return _build_download_embed(
        title=title,
        media_type=media_type,
        external_id=external_id,
        year=year,
        season_label=season_label,
        description=description,
        poster_url=poster_url,
        timestamp=completed_at,
        color=discord.Color.green(),
        footer_text="Completed",
    )


def build_report_embed(
    report: MediaReport,
    *,
    resolved_by: str | None = None,
) -> discord.Embed:
    """Build a Discord embed displaying an open or resolved media issue report."""
    if report.status == ReportStatus.RESOLVED:
        color = discord.Color.green()
        status_label = "Resolved"
        timestamp = report.resolved_at or report.created_at
    else:
        color = discord.Color.orange()
        status_label = "Open"
        timestamp = report.created_at

    resolved_timestamp = (
        timestamp.replace(tzinfo=UTC)
        if timestamp.tzinfo is None
        else timestamp.astimezone(UTC)
    )
    embed = discord.Embed(
        title=_truncate(f"Media Report #{report.id} — {status_label}", 256),
        url=build_external_media_url(report.media_type, report.external_id),
        color=color,
        timestamp=resolved_timestamp,
    )
    embed.add_field(
        name="Media",
        value=_truncate(f"[{report.media_type.upper()}] {report.title}", 1024),
        inline=True,
    )
    season_label = format_season_label(report.season_mode, report.season_number)
    if season_label is not None:
        embed.add_field(name="Season", value=season_label, inline=True)
    embed.add_field(
        name="Reported By",
        value=_truncate(f"{report.reporter_name} (<@{report.reporter_id}>)", 1024),
        inline=True,
    )
    embed.add_field(name="Issue", value=_truncate(report.issue, 1024), inline=False)
    if resolved_by is not None:
        embed.add_field(
            name="Resolved By", value=_truncate(resolved_by, 1024), inline=True
        )
    if report.resolution_note:
        embed.add_field(
            name="Note", value=_truncate(report.resolution_note, 1024), inline=False
        )
    return embed
