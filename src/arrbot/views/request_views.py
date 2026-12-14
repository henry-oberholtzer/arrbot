"""Interactive Discord UI views for removing incomplete or oldest requests."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence

import discord

from arrbot.arr_service import format_season_label
from arrbot.db import MediaRequest
from arrbot.views.helpers import _reject_unauthorized, _truncate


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
