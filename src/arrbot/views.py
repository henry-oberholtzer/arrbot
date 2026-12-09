"""Interactive Discord UI views for selecting, confirming, and removing media."""

from __future__ import annotations

from typing import Awaitable, Callable, Sequence

import discord

from arrbot.arr_service import LibraryItem, MediaSearchResult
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


def _truncate(text: str, limit: int) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


class _MediaOptionSelect(discord.ui.Select["MediaSelectView"]):
    def __init__(
        self,
        items: Sequence[MediaSearchResult | LibraryItem],
        placeholder: str,
    ) -> None:
        options: list[discord.SelectOption] = []
        for idx, item in enumerate(items[:25]):
            year_suffix = f" ({item.year})" if item.year else ""
            label = _truncate(f"{item.title}{year_suffix}", 100)
            if isinstance(item, MediaSearchResult):
                status = "In library" if item.in_library else f"Est. {item.estimated_size_gb:.1f} GB"
                desc = _truncate(f"{status} • {item.overview}" if item.overview else status, 100)
            else:
                state = "Downloaded" if item.has_file else "Monitored"
                desc = _truncate(f"{state} • {item.size_on_disk_gb:.1f} GB", 100)
            options.append(discord.SelectOption(label=label, value=str(idx), description=desc))

        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction) -> None:
        view = self.view
        assert view is not None
        if await _reject_unauthorized(interaction, view.requester_id):
            return
        selected = view.items[int(self.values[0])]
        view.disable_all()
        view.stop()
        await view.on_select(interaction, selected)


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
