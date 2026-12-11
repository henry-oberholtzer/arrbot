"""Interactive Discord UI views for selecting, confirming, and removing media."""

from __future__ import annotations

from datetime import datetime, timezone
import inspect
from typing import Any, Awaitable, Callable, Sequence

import discord

from arrbot.arr_service import (
    LibraryItem,
    MediaSearchResult,
    build_external_media_url,
    is_http_url,
)
from arrbot.db import MediaRequest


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


_DESCRIPTION_MAX_CHARS = 140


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


def build_media_preview_embed(result: MediaSearchResult) -> discord.Embed:
    """Build an embed displaying a media search result and its poster image."""
    year_suffix = f" ({result.year})" if result.year else ""
    title = _truncate(f"{result.title}{year_suffix}", 256)
    description = _truncate_description(result.overview)

    embed = discord.Embed(
        title=title,
        description=description,
        color=discord.Color.blurple(),
    )
    embed.add_field(
        name="Type",
        value="Movie" if result.media_type == "movie" else "TV Series",
        inline=True,
    )
    embed.add_field(
        name="Status",
        value="In library" if result.in_library else "Available",
        inline=True,
    )

    if is_http_url(result.poster_url):
        embed.set_image(url=result.poster_url)
        embed.set_footer(text="Select another option below or click Submit to confirm.")
    else:
        embed.set_footer(
            text="No poster available • Select another option below or click Submit to confirm."
        )
    return embed


def build_completion_embed(
    *,
    title: str,
    media_type: str,
    external_id: int | None = None,
    year: int | None = None,
    description: str | None = None,
    poster_url: str | None = None,
    completed_at: datetime | None = None,
) -> discord.Embed:
    """Build an embed notifying requester(s) that their requested media finished downloading."""
    year_suffix = f" ({year})" if year else ""
    embed_title = _truncate(f"{title}{year_suffix}", 256)
    embed_description = _truncate_description(description)
    if completed_at is None:
        resolved_timestamp = datetime.now(timezone.utc)
    elif completed_at.tzinfo is None:
        resolved_timestamp = completed_at.replace(tzinfo=timezone.utc)
    else:
        resolved_timestamp = completed_at.astimezone(timezone.utc)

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


class _MediaOptionSelect(discord.ui.Select["MediaSelectView"]):
    def __init__(
        self,
        items: Sequence[MediaSearchResult | LibraryItem],
        placeholder: str,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=_build_media_select_options(items),
        )

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        assert view is not None
        if await _reject_unauthorized(interaction, view.requester_id):
            return
        selected = view.items[int(self.values[0])]
        view.disable_all()
        view.stop()
        await view.on_select(interaction, selected)


class _RequestOptionSelect(discord.ui.Select["RequestConfirmView"]):
    def __init__(
        self,
        items: Sequence[MediaSearchResult],
        placeholder: str,
        *,
        selected_index: int = 0,
    ) -> None:
        super().__init__(
            placeholder=placeholder,
            min_values=1,
            max_values=1,
            options=_build_media_select_options(items, selected_index=selected_index),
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
        embed = build_media_preview_embed(view.selected_item)
        await interaction.response.edit_message(embed=embed, view=view)


class RequestConfirmView(discord.ui.View):
    """Interactive preview view with poster switching and a Submit confirmation button."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[MediaSearchResult],
        on_submit: Callable[[discord.Interaction, MediaSearchResult], Awaitable[None]],
        placeholder: str = "Select another option...",
        timeout: float = 120.0,
        dismiss_after: float | None = 10.0,
    ) -> None:
        if not items:
            raise ValueError("items must not be empty.")
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.items = list(items[:25])
        self.selected_index = 0
        self.on_submit = on_submit
        self.dismiss_after = dismiss_after
        self.message: Any | None = None
        self.select = _RequestOptionSelect(
            self.items, placeholder, selected_index=self.selected_index
        )
        self.add_item(self.select)

    @property
    def selected_item(self) -> MediaSearchResult:
        """Return the currently previewed search result."""
        return self.items[self.selected_index]

    def select_index(self, index: int) -> MediaSearchResult:
        """Update the selected search result index and dropdown default marker."""
        if index < 0 or index >= len(self.items):
            raise IndexError(f"Selection index {index} out of range.")
        self.selected_index = index
        self.select.set_selected_index(index)
        return self.selected_item

    def disable_all(self) -> None:
        """Disable all select menus and buttons on this view."""
        for child in self.children:
            if isinstance(child, (discord.ui.Select, discord.ui.Button)):
                child.disabled = True

    @discord.ui.button(label="Submit", style=discord.ButtonStyle.success)
    async def submit_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[RequestConfirmView],
    ) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self.disable_all()
        self.stop()
        await self.on_submit(interaction, self.selected_item)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self,
        interaction: discord.Interaction,
        button: discord.ui.Button[RequestConfirmView],
    ) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self.disable_all()
        self.stop()
        kwargs: dict[str, Any] = {
            "content": "Request cancelled.",
            "embed": None,
            "view": self,
        }
        if self.dismiss_after is not None:
            kwargs["delete_after"] = self.dismiss_after
        await interaction.response.edit_message(**kwargs)

    async def on_timeout(self) -> None:
        """Disable controls and remove timed-out ephemeral search prompts."""
        self.disable_all()
        delete_fn = getattr(self.message, "delete", None)
        if inspect.iscoroutinefunction(delete_fn):
            try:
                await delete_fn()
            except discord.DiscordException:
                pass


class MediaSelectView(discord.ui.View):
    """Select menu view for picking a search or library result."""

    def __init__(
        self,
        *,
        requester_id: int,
        items: Sequence[MediaSearchResult | LibraryItem],
        on_select: Callable[[discord.Interaction, MediaSearchResult | LibraryItem], Awaitable[None]],
        placeholder: str = "Select a title...",
        timeout: float = 120.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.items = list(items[:25])
        self.on_select = on_select
        self.select = _MediaOptionSelect(self.items, placeholder)
        self.add_item(self.select)

    def disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, (discord.ui.Select, discord.ui.Button)):
                child.disabled = True


class ConfirmDeleteView(discord.ui.View):
    """Confirmation buttons before deleting a movie or TV series."""

    def __init__(
        self,
        *,
        requester_id: int,
        item: LibraryItem,
        on_confirm: Callable[[discord.Interaction, LibraryItem], Awaitable[None]],
        timeout: float = 60.0,
    ) -> None:
        super().__init__(timeout=timeout)
        self.requester_id = requester_id
        self.item = item
        self.on_confirm = on_confirm

    def _disable_all(self) -> None:
        for child in self.children:
            if isinstance(child, discord.ui.Button):
                child.disabled = True

    @discord.ui.button(label="Confirm Delete", style=discord.ButtonStyle.danger)
    async def confirm_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmDeleteView]
    ) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self._disable_all()
        self.stop()
        await self.on_confirm(interaction, self.item)

    @discord.ui.button(label="Cancel", style=discord.ButtonStyle.secondary)
    async def cancel_button(
        self, interaction: discord.Interaction, button: discord.ui.Button[ConfirmDeleteView]
    ) -> None:
        if await _reject_unauthorized(interaction, self.requester_id):
            return
        self._disable_all()
        self.stop()
        await interaction.response.edit_message(content="Deletion cancelled.", view=self)


class _IncompleteRequestSelect(discord.ui.Select["IncompleteRequestSelectView"]):
    def __init__(self, requests: Sequence[MediaRequest]) -> None:
        options = [
            discord.SelectOption(
                label=_truncate(f"[{req.media_type.upper()}] {req.title}", 100),
                value=str(req.id),
                description=_truncate(f"Status: {req.status.value} • Request #{req.id}", 100),
            )
            for req in requests[:25]
        ]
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
