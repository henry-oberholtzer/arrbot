"""Shared authorization, truncation, and select-option builders for Discord UI views."""

from __future__ import annotations

from collections.abc import Sequence

import discord

from arrbot.arr_service import (
    LibraryItem,
    MediaSearchResult,
    SeasonInfo,
    SeasonSelection,
)
from arrbot.views.models import DeleteTarget

_DESCRIPTION_MAX_CHARS = 280


async def _reject_unauthorized(
    interaction: discord.Interaction, requester_id: int
) -> bool:
    """Return True and send an ephemeral warning if another user clicks the UI."""
    if interaction.user.id == requester_id:
        return False
    msg = "Only the user who started this command can interact with these controls."
    if interaction.response.is_done():
        await interaction.followup.send(msg, ephemeral=True)
    else:
        await interaction.response.send_message(msg, ephemeral=True)
    return True


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _truncate_description(
    description: str | None, limit: int = _DESCRIPTION_MAX_CHARS
) -> str | None:
    """Strip and truncate a media overview description, returning None when empty."""
    cleaned = description.strip() if isinstance(description, str) else ""
    return _truncate(cleaned, limit) if cleaned else None


def _build_media_select_options(
    items: Sequence[MediaSearchResult | LibraryItem | DeleteTarget],
    *,
    selected_index: int | None = None,
) -> list[discord.SelectOption]:
    """Build up to 25 Discord SelectOption items for search, library, or delete targets."""
    options: list[discord.SelectOption] = []
    for idx, item in enumerate(items[:25]):
        year_suffix = f" ({item.year})" if item.year else ""
        if isinstance(item, DeleteTarget):
            pending_tag = " [Pending]" if item.is_pending else ""
            label = _truncate(f"{item.title}{year_suffix}{pending_tag}", 100)
            desc: str | None = (
                _truncate(item.status_summary, 100) if item.status_summary else None
            )
        elif isinstance(item, MediaSearchResult):
            label = _truncate(f"{item.title}{year_suffix}", 100)
            if item.in_library:
                desc = _truncate(
                    f"In library • {item.overview}" if item.overview else "In library",
                    100,
                )
            else:
                desc = _truncate(item.overview, 100) if item.overview else None
        else:
            label = _truncate(f"{item.title}{year_suffix}", 100)
            state = "Downloaded" if item.has_file else "Monitored"
            desc = _truncate(f"{state} • {item.size_on_disk_gb:.1f} GB", 100)
        options.append(
            discord.SelectOption(
                label=label,
                value=str(idx),
                description=desc,
                default=(selected_index is not None and idx == selected_index),
            )
        )
    return options


def _default_season_selection(
    seasons: Sequence[SeasonInfo], *, is_continuing: bool
) -> SeasonSelection | None:
    for season in seasons:
        if season.season_number >= 1 and not season.is_completed:
            return SeasonSelection(season_number=season.season_number)
    if is_continuing:
        return SeasonSelection(future_seasons=True)
    if seasons:
        return SeasonSelection(season_number=seasons[0].season_number)
    return None


def _build_season_select_options(
    result: MediaSearchResult,
    *,
    selected_season: SeasonSelection | None = None,
) -> tuple[list[discord.SelectOption], SeasonSelection | None]:
    """Build up to 25 season SelectOption items for a TV series search result."""
    if result.media_type != "tv":
        return [], None

    is_continuing = (result.series_status or "").lower() == "continuing"
    sorted_seasons = sorted(result.seasons, key=lambda s: s.season_number)
    if len(sorted_seasons) < 24:
        visible_seasons = list(reversed(sorted_seasons))
    else:
        visible_seasons = list(reversed(sorted_seasons[-24:]))

    resolved_selected = selected_season or _default_season_selection(
        visible_seasons, is_continuing=is_continuing
    )

    options: list[discord.SelectOption] = []
    if is_continuing:
        is_default = resolved_selected is not None and resolved_selected.future_seasons
        options.append(
            discord.SelectOption(
                label="Future Seasons",
                value="future",
                default=is_default,
            )
        )

    for season in visible_seasons:
        sel = SeasonSelection(season_number=season.season_number)
        is_default = (
            resolved_selected is not None
            and not resolved_selected.future_seasons
            and resolved_selected.season_number == season.season_number
        )
        options.append(
            discord.SelectOption(
                label=_truncate(sel.label, 100),
                value=str(season.season_number),
                default=is_default,
            )
        )

    return options, resolved_selected


def _build_library_season_select_options(
    item: LibraryItem,
    *,
    only_with_files: bool,
    selected_season: SeasonSelection | None = None,
) -> tuple[list[discord.SelectOption], SeasonSelection | None]:
    """Build up to 25 season SelectOption items for a library TV series."""
    if item.media_type != "tv":
        return [], None

    candidates = item.deletable_seasons if only_with_files else item.seasons
    if not candidates:
        return [], None

    visible_seasons = list(
        reversed(sorted(candidates, key=lambda s: s.season_number)[-25:])
    )
    if selected_season is not None:
        resolved_selected: SeasonSelection | None = selected_season
    elif not only_with_files:
        with_files = next((s for s in visible_seasons if s.has_any_file), None)
        chosen_season = with_files or visible_seasons[0]
        resolved_selected = SeasonSelection(season_number=chosen_season.season_number)
    else:
        resolved_selected = SeasonSelection(
            season_number=visible_seasons[0].season_number
        )

    options: list[discord.SelectOption] = []
    for season in visible_seasons:
        sel = SeasonSelection(season_number=season.season_number)
        if season.is_completed:
            desc = (
                f"Completed ({season.episode_file_count}/{season.total_episode_count} eps) "
                f"• {season.size_on_disk_gb:.1f} GB"
            )
        elif season.has_any_file:
            total_str = (
                str(season.total_episode_count) if season.total_episode_count else "?"
            )
            desc = (
                f"In progress ({season.episode_file_count}/{total_str} eps) "
                f"• {season.size_on_disk_gb:.1f} GB"
            )
        else:
            total_str = (
                str(season.total_episode_count) if season.total_episode_count else "?"
            )
            desc = f"Pending (0/{total_str} eps)"
        is_default = (
            resolved_selected is not None
            and not resolved_selected.future_seasons
            and resolved_selected.season_number == season.season_number
        )
        options.append(
            discord.SelectOption(
                label=_truncate(sel.label, 100),
                value=str(season.season_number),
                description=_truncate(desc, 100),
                default=is_default,
            )
        )
    return options, resolved_selected


def _build_delete_season_select_options(
    item: LibraryItem | DeleteTarget,
    *,
    selected_season: SeasonSelection | None = None,
) -> tuple[list[discord.SelectOption], SeasonSelection | None]:
    """Build up to 25 season SelectOption items for a delete target or library item."""
    if isinstance(item, LibraryItem):
        return _build_library_season_select_options(
            item, only_with_files=True, selected_season=selected_season
        )
    if item.media_type != "tv" or not item.season_options:
        return [], None

    visible = list(item.season_options[:25])
    resolved_selected = selected_season
    if resolved_selected is None or all(
        opt.selection != resolved_selected for opt in visible
    ):
        resolved_selected = visible[0].selection

    options: list[discord.SelectOption] = []
    for opt in visible:
        pending_tag = " [Pending]" if opt.is_pending else ""
        value = (
            "future"
            if opt.selection.future_seasons
            else str(opt.selection.season_number)
        )
        options.append(
            discord.SelectOption(
                label=_truncate(f"{opt.selection.label}{pending_tag}", 100),
                value=value,
                description=_truncate(opt.status_label, 100)
                if opt.status_label
                else None,
                default=(opt.selection == resolved_selected),
            )
        )
    return options, resolved_selected
