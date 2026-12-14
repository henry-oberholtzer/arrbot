"""Media and TV season deletion command handlers for ArrBot."""

from __future__ import annotations

import inspect
from collections.abc import Sequence

import discord

from arrbot.arr_service import (
    LibraryItem,
    SeasonSelection,
    is_deletable_library_item,
)
from arrbot.bot.base import ArrBotBase
from arrbot.bot.constants import REQUEST_DISMISS_AFTER_SECONDS
from arrbot.bot.messaging import _edit_or_send, _send_interaction_message
from arrbot.db import DELETABLE_REQUEST_STATUSES, MediaRequest, RequestStatus
from arrbot.logger import log_media_deletion
from arrbot.permissions import is_admin
from arrbot.views import DeleteConfirmView, build_media_preview_embed


class DeleteCommandsMixin(ArrBotBase):
    """Slash command handlers for ``/delete movie`` and ``/delete tv``."""

    @staticmethod
    def _match_caller_request_for_deletion(
        active_reqs: Sequence[MediaRequest],
        user_id: int,
        season_number: int | None,
    ) -> MediaRequest | None:
        """Return the caller's most relevant active request for a deletion target."""
        owned = [r for r in active_reqs if r.user_id == user_id]
        if not owned:
            return None
        if season_number is None:
            return owned[0]
        season_match = next(
            (
                r
                for r in owned
                if (r.season_mode == "season" and r.season_number == season_number)
                or (
                    r.season_mode == "future"
                    and r.tracked_season_number == season_number
                )
            ),
            None,
        )
        if season_match is not None:
            return season_match
        return next((r for r in owned if r.season_mode is None), None)

    async def handle_delete_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search the existing Radarr/Sonarr library and present deletion preview controls."""
        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty title to delete.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        library = await self.arr.list_library(media_type)
        lowered = query.lower()
        title_matches = [item for item in library if lowered in item.title.lower()]
        if not title_matches:
            await _send_interaction_message(
                interaction,
                f"No {media_type} in your library matches **{query}**.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        matches = [item for item in title_matches if is_deletable_library_item(item)]
        if not matches:
            await _send_interaction_message(
                interaction,
                (
                    f"No downloaded {media_type} in your library matches **{query}**. "
                    "Pending or incomplete items cannot be deleted here — use `/request remove` to cancel an incomplete request."
                ),
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = DeleteConfirmView(
            requester_id=interaction.user.id,
            items=matches,
            on_submit=lambda inter, chosen, season: self._on_delete_confirmed(
                inter, chosen, season=season
            ),
            placeholder=f"Other {'movie' if media_type == 'movie' else 'TV series'} options...",
        )
        embed = build_media_preview_embed(
            view.selected_item, season=view.selected_season
        )
        sent = await _send_interaction_message(
            interaction,
            f"Library matches for **{query}** — review the selection or pick another option, then click **Delete**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    async def _on_delete_confirmed(
        self,
        interaction: discord.Interaction,
        item: LibraryItem,
        season: SeasonSelection | None = None,
    ) -> None:
        """Execute deletion (or season deletion) or queue it for admin approval."""
        is_season_delete = (
            item.media_type == "tv"
            and season is not None
            and not season.future_seasons
            and season.season_number is not None
        )
        season_num = season.season_number if is_season_delete else None
        season_mode = "season" if is_season_delete else None
        season_info = item.get_season(season_num) if season_num is not None else None
        size_gb = (
            season_info.size_on_disk_gb
            if season_info is not None
            else item.size_on_disk_gb
        )
        display_title = self._format_title_with_season(
            item.title,
            season=season if is_season_delete else None,
        )

        needs_approval = self.config.approvals.require_for_deletions and not is_admin(
            interaction.user, self.config
        )
        active_reqs = await self.db.find_active_requests(
            media_type=item.media_type, external_id=item.external_id
        )
        caller_req = self._match_caller_request_for_deletion(
            active_reqs, interaction.user.id, season_num
        )

        if needs_approval:
            approval = await self._nominate_for_deletion_approval(  # type: ignore[attr-defined]
                interaction,
                media_type=item.media_type,
                title=item.title,
                external_id=item.external_id,
                arr_id=item.arr_id,
                size_gb=size_gb,
                active_req=caller_req,
                season_number=season_num,
                season_mode=season_mode,
            )
            await _edit_or_send(
                interaction,
                f"Deletion of **{display_title}** has been submitted for admin approval (#{approval.id}).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if season_num is not None:
            series_deleted = await self.arr.delete_series_season(
                item.arr_id, season_num
            )
            if series_deleted:
                await self.db.update_active_requests_status(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    status=RequestStatus.DELETED,
                    from_statuses=DELETABLE_REQUEST_STATUSES,
                )
                reply = (
                    f"Deleted **{display_title}** and removed **{item.title}** "
                    "from Sonarr (no remaining seasons)."
                )
            else:
                await self.db.mark_season_requests_deleted(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    season_number=season_num,
                )
                reply = f"Deleted **{display_title}** from Sonarr."
        else:
            await self.arr.delete_media(item.media_type, item.arr_id, delete_files=True)
            await self.db.update_active_requests_status(
                media_type=item.media_type,
                external_id=item.external_id,
                status=RequestStatus.DELETED,
                from_statuses=DELETABLE_REQUEST_STATUSES,
            )
            reply = (
                f"Deleted **{display_title}** from "
                f"{'Radarr' if item.media_type == 'movie' else 'Sonarr'}."
            )

        log_media_deletion(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=item.media_type,
            title=display_title,
            external_id=item.external_id,
            status="deleted",
        )
        await _edit_or_send(
            interaction,
            reply,
            embed=None,
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )
