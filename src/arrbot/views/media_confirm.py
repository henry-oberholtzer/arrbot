"""Interactive Discord preview/confirmation views for requests, deletions, and reports."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord

from arrbot.arr_service import LibraryItem, MediaSearchResult, SeasonSelection
from arrbot.views.embeds import build_media_preview_embed
from arrbot.views.helpers import (
    _build_delete_season_select_options,
    _build_library_season_select_options,
    _build_media_select_options,
    _build_season_select_options,
    _reject_unauthorized,
)
from arrbot.views.models import DeleteTarget


class _MediaConfirmOptionSelect[ItemT: (MediaSearchResult, LibraryItem, DeleteTarget)](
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


class _MediaConfirmSeasonSelect[ItemT: (MediaSearchResult, LibraryItem, DeleteTarget)](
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


class _MediaConfirmView[ItemT: (MediaSearchResult, LibraryItem, DeleteTarget)](
    discord.ui.View
):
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


class DeleteConfirmView(_MediaConfirmView[LibraryItem | DeleteTarget]):
    """Interactive preview view for deleting or removing media and pending requests."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[LibraryItem | DeleteTarget],
        on_submit: Callable[
            [discord.Interaction, LibraryItem | DeleteTarget, SeasonSelection | None],
            Awaitable[None],
        ],
        confirm_label: str = "Delete",
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            items=items,
            on_submit=on_submit,
            season_options_builder=_build_delete_season_select_options,
            confirm_label=confirm_label,
            confirm_style=discord.ButtonStyle.danger,
            placeholder=placeholder,
            timeout=timeout,
        )
        self.delete_button = self.confirm_button


class RemoveConfirmView(DeleteConfirmView):
    """Interactive preview view for removing a user's request or cancelling pending items."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[LibraryItem | DeleteTarget],
        on_submit: Callable[
            [discord.Interaction, LibraryItem | DeleteTarget, SeasonSelection | None],
            Awaitable[None],
        ],
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(
            requester_id=requester_id,
            items=items,
            on_submit=on_submit,
            confirm_label="Remove",
            placeholder=placeholder,
            timeout=timeout,
        )
        self.remove_button = self.confirm_button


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
