"""Interactive Discord UI views for selecting, confirming, and removing media."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from datetime import UTC, datetime
from typing import Any

import discord

from arrbot.arr_service import (
    LibraryItem,
    MediaSearchResult,
    SeasonInfo,
    SeasonSelection,
    build_external_media_url,
    format_season_label,
    is_http_url,
)
from arrbot.db import MediaReport, MediaRequest, ReportStatus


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


_DESCRIPTION_MAX_CHARS = 280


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
    items: Sequence[MediaSearchResult | LibraryItem],
    *,
    selected_index: int | None = None,
) -> list[discord.SelectOption]:
    """Build up to 25 Discord SelectOption items for search or library results."""
    options: list[discord.SelectOption] = []
    for idx, item in enumerate(items[:25]):
        year_suffix = f" ({item.year})" if item.year else ""
        label = _truncate(f"{item.title}{year_suffix}", 100)
        if isinstance(item, MediaSearchResult):
            if item.in_library:
                desc: str | None = _truncate(
                    f"In library • {item.overview}" if item.overview else "In library",
                    100,
                )
            else:
                desc = _truncate(item.overview, 100) if item.overview else None
        else:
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


def build_media_preview_embed(
    result: MediaSearchResult | LibraryItem,
    *,
    season: SeasonSelection | None = None,
) -> discord.Embed:
    """Build an embed displaying a media search/library item and its poster image."""
    year_suffix = f" ({result.year})" if result.year else ""
    title = _truncate(f"{result.title}{year_suffix}", 256)
    description = _truncate_description(result.overview)

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.blurple(),
    )

    has_poster = is_http_url(result.poster_url)
    if has_poster:
        embed.set_image(url=result.poster_url)

    if isinstance(result, LibraryItem):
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
    year_suffix = f" ({year})" if year else ""
    season_suffix = f" — {season_label}" if season_label else ""
    embed_title = _truncate(f"{title}{year_suffix}{season_suffix}", 256)
    embed_description = _truncate_description(description)
    if completed_at is None:
        resolved_timestamp = datetime.now(UTC)
    elif completed_at.tzinfo is None:
        resolved_timestamp = completed_at.replace(tzinfo=UTC)
    else:
        resolved_timestamp = completed_at.astimezone(UTC)

    embed = discord.Embed(
        title=embed_title,
        url=build_external_media_url(media_type, external_id),
        description=embed_description,
        color=discord.Color.green(),
        timestamp=resolved_timestamp,
    )
    embed.set_footer(text="Completed")
    if is_http_url(poster_url):
        embed.set_image(url=poster_url)
    return embed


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


class _MediaConfirmOptionSelect[ItemT: (MediaSearchResult, LibraryItem)](
    discord.ui.Select["_MediaConfirmView[ItemT]"]
):
    def __init__(
        self,
        items: Sequence[ItemT],
        placeholder: str,
        *,
        selected_index: int = 0,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=_build_media_select_options(items, selected_index=selected_index),
            row=0,
        )

    def set_selected_index(self, index: int) -> None:
        for i, option in enumerate(self.options):
            option.default = i == index

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        assert view is not None
        if await _reject_unauthorized(interaction, view.requester_id):
            return
        view.select_index(int(self.values[0]))
        embed = build_media_preview_embed(
            view.selected_item, season=view.selected_season
        )
        await interaction.response.edit_message(embed=embed, view=view)


class _MediaConfirmSeasonSelect[ItemT: (MediaSearchResult, LibraryItem)](
    discord.ui.Select["_MediaConfirmView[ItemT]"]
):
    def __init__(self, options: list[discord.SelectOption]) -> None:
        super().__init__(
            placeholder="Select a season...",
            min_values=1,
            max_values=1,
            options=options,
            row=1,
        )

    def set_selected_value(self, value: str) -> None:
        for option in self.options:
            option.default = option.value == value

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        assert view is not None
        if await _reject_unauthorized(interaction, view.requester_id):
            return
        chosen = self.values[0]
        selection = (
            SeasonSelection(future_seasons=True)
            if chosen == "future"
            else SeasonSelection(season_number=int(chosen))
        )
        view.select_season(selection)
        embed = build_media_preview_embed(
            view.selected_item, season=view.selected_season
        )
        await interaction.response.edit_message(embed=embed, view=view)


class _MediaConfirmView[ItemT: (MediaSearchResult, LibraryItem)](discord.ui.View):
    """Shared interactive preview view with title/season dropdowns and confirm/cancel buttons."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[ItemT],
        on_submit: Callable[
            [discord.Interaction, ItemT, SeasonSelection | None],
            Awaitable[None],
        ],
        season_options_builder: Callable[
            [ItemT], tuple[list[discord.SelectOption], SeasonSelection | None]
        ],
        confirm_label: str,
        confirm_style: discord.ButtonStyle,
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
    ) -> None:
        if not items:
            raise ValueError("items must not be empty.")
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.items: list[ItemT] = list(items[:25])
        self.selected_index = 0
        self.on_submit = on_submit
        self._season_options_builder = season_options_builder
        self.message: Any | None = None

        self.select: _MediaConfirmOptionSelect[ItemT] = _MediaConfirmOptionSelect(
            self.items, placeholder, selected_index=self.selected_index
        )
        self.add_item(self.select)

        self.confirm_button: discord.ui.Button[Any] = discord.ui.Button(
            label=confirm_label,
            style=confirm_style,
            row=2,
        )
        self.confirm_button.callback = self._on_confirm_clicked
        self.cancel_button: discord.ui.Button[Any] = discord.ui.Button(
            label="Cancel",
            style=discord.ButtonStyle.secondary,
            row=2,
        )
        self.cancel_button.callback = self._on_cancel_clicked
        self.add_item(self.confirm_button)
        self.add_item(self.cancel_button)

        self.season_select: _MediaConfirmSeasonSelect[ItemT] | None = None
        self.selected_season: SeasonSelection | None = None
        self._refresh_season_select()

    @property
    def selected_item(self) -> ItemT:
        """Return the currently previewed media item."""
        return self.items[self.selected_index]

    def _place_buttons(self, row: int) -> None:
        """Move action and Cancel buttons to the requested view row cleanly."""
        for btn in (self.confirm_button, self.cancel_button):
            if btn.row == row:
                continue
            self.remove_item(btn)
            btn.row = row
            self.add_item(btn)

    def _refresh_season_select(self) -> None:
        """Rebuild the season dropdown for the currently selected TV show."""
        if self.season_select is not None:
            self.remove_item(self.season_select)
            self.season_select = None

        options, resolved_season = self._season_options_builder(self.selected_item)
        self.selected_season = resolved_season
        if options:
            self._place_buttons(2)
            self.season_select = _MediaConfirmSeasonSelect(options)
            self.add_item(self.season_select)
        else:
            self._place_buttons(1)

    def select_index(self, index: int) -> ItemT:
        """Update the selected item index and refresh season choices."""
        if index < 0 or index >= len(self.items):
            raise IndexError(f"Selection index {index} out of range.")
        self.selected_index = index
        self.select.set_selected_index(index)
        self._refresh_season_select()
        return self.selected_item

    def select_season(self, season: SeasonSelection) -> SeasonSelection:
        """Update the selected TV season and dropdown default marker."""
        target_value = "future" if season.future_seasons else str(season.season_number)
        if self.season_select is None or not any(
            opt.value == target_value for opt in self.season_select.options
        ):
            raise ValueError(f"Season option {target_value!r} is not available.")
        self.selected_season = season
        self.season_select.set_selected_value(target_value)
        return season

    def disable_all(self) -> None:
        """Disable all select menus and buttons on this view."""
        for child in self.children:
            if isinstance(child, (discord.ui.Select, discord.ui.Button)):
                child.disabled = True

    async def _on_confirm_clicked(self, interaction: discord.Interaction) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self.disable_all()
        self.stop()
        await self.on_submit(interaction, self.selected_item, self.selected_season)

    async def _dismiss_message(self, interaction: discord.Interaction) -> None:
        """Acknowledge a component interaction and delete the ephemeral message immediately."""
        if not interaction.response.is_done():
            await interaction.response.defer()
        delete_orig = getattr(interaction, "delete_original_response", None)
        if inspect.iscoroutinefunction(delete_orig):
            try:
                await delete_orig()
                return
            except discord.DiscordException:
                pass
        delete_fn = getattr(self.message, "delete", None)
        if inspect.iscoroutinefunction(delete_fn):
            try:
                await delete_fn()
            except discord.DiscordException:
                pass

    async def _on_cancel_clicked(self, interaction: discord.Interaction) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self.disable_all()
        self.stop()
        await self._dismiss_message(interaction)

    async def on_timeout(self) -> None:
        """Disable controls and remove timed-out ephemeral prompts."""
        self.disable_all()
        delete_fn = getattr(self.message, "delete", None)
        if inspect.iscoroutinefunction(delete_fn):
            try:
                await delete_fn()
            except discord.DiscordException:
                pass


class RequestConfirmView(_MediaConfirmView[MediaSearchResult]):
    """Interactive preview view with poster switching, season picker, and Submit button."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[MediaSearchResult],
        on_submit: Callable[
            [discord.Interaction, MediaSearchResult, SeasonSelection | None],
            Awaitable[None],
        ],
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            items=items,
            on_submit=on_submit,
            season_options_builder=_build_season_select_options,
            confirm_label="Submit",
            confirm_style=discord.ButtonStyle.success,
            placeholder=placeholder,
            timeout=timeout,
        )
        self.submit_button = self.confirm_button


class DeleteConfirmView(_MediaConfirmView[LibraryItem]):
    """Interactive preview view for selecting and deleting a library movie or TV season."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[LibraryItem],
        on_submit: Callable[
            [discord.Interaction, LibraryItem, SeasonSelection | None],
            Awaitable[None],
        ],
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            items=items,
            on_submit=on_submit,
            season_options_builder=lambda item: _build_library_season_select_options(
                item, only_with_files=True
            ),
            confirm_label="Delete",
            confirm_style=discord.ButtonStyle.danger,
            placeholder=placeholder,
            timeout=timeout,
        )
        self.delete_button = self.confirm_button


class MediaSelectView(_MediaConfirmView[LibraryItem]):
    """Interactive preview view for picking a library item (and TV season) to report."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[LibraryItem],
        on_select: Callable[
            [discord.Interaction, LibraryItem, SeasonSelection | None],
            Awaitable[None],
        ],
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            items=items,
            on_submit=on_select,
            season_options_builder=lambda item: _build_library_season_select_options(
                item, only_with_files=False
            ),
            confirm_label="Submit",
            confirm_style=discord.ButtonStyle.success,
            placeholder=placeholder,
            timeout=timeout,
        )
        self.submit_button = self.confirm_button


class _IncompleteRequestSelect(discord.ui.Select["IncompleteRequestSelectView"]):
    def __init__(self, requests: Sequence[MediaRequest]) -> None:
        options = []
        for req in requests[:25]:
            season_label = format_season_label(req.season_mode, req.season_number)
            title_part = f"{req.title} ({season_label})" if season_label else req.title
            options.append(
                discord.SelectOption(
                    label=_truncate(f"[{req.media_type.upper()}] {title_part}", 100),
                    value=str(req.id),
                    description=_truncate(
                        f"Status: {req.status.value} • Request #{req.id}", 100
                    ),
                )
            )
        super().__init__(
            placeholder="Select an incomplete request to remove...",
            min_values=1,
            max_values=1,
            options=options,
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        assert view is not None
        if await _reject_unauthorized(interaction, view.requester_id):
            return
        selected_id = int(self.values[0])
        selected = next(req for req in view.requests if req.id == selected_id)
        for child in view.children:
            if isinstance(child, discord.ui.Select):
                child.disabled = True
        view.stop()
        await view.on_select(interaction, selected)


class IncompleteRequestSelectView(discord.ui.View):
    """Select menu view for removing an incomplete/pending request."""

    def __init__(
        self,
        *,
        requester_id: int,
        requests: Sequence[MediaRequest],
        on_select: Callable[[discord.Interaction, MediaRequest], Awaitable[None]],
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.requests = list(requests[:25])
        self.on_select = on_select
        self.select = _IncompleteRequestSelect(self.requests)
        self.add_item(self.select)


class ConfirmRemoveOldestView(discord.ui.View):
    """Confirmation view asking a user at request limit to remove their oldest request."""

    def __init__(
        self,
        *,
        requester_id: int,
        oldest_request: MediaRequest,
        on_confirm: Callable[[discord.Interaction, MediaRequest], Awaitable[None]],
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.oldest_request = oldest_request
        self.on_confirm = on_confirm

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(label="Remove Oldest & Submit", style=discord.ButtonStyle.danger)
    async def confirm_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[ConfirmRemoveOldestView],
    ) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self._disable_all()
        self.stop()
        await self.on_confirm(interaction, self.oldest_request)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[ConfirmRemoveOldestView],
    ) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self._disable_all()
        self.stop()
        await interaction.response.edit_message(
            content="Request cancelled. Your existing requests were left unchanged.",
            view=self,
        )
