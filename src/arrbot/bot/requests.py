"""Request search, selection, reconciliation, and submission command handlers."""

from __future__ import annotations

import inspect

import discord

from arrbot.arr_service import DuplicateCheckResult, MediaSearchResult, SeasonSelection
from arrbot.bot.base import ArrBotBase
from arrbot.bot.constants import REQUEST_DISMISS_AFTER_SECONDS
from arrbot.bot.messaging import _edit_or_send, _send_interaction_message
from arrbot.db import ApprovalActionType, MediaRequest, RequestStatus
from arrbot.logger import log_media_request
from arrbot.permissions import is_admin
from arrbot.views import (
    ConfirmRemoveOldestView,
    RequestConfirmView,
    build_media_preview_embed,
)


class RequestCommandsMixin(ArrBotBase):
    """Slash command handlers for ``/request movie`` and ``/request tv``."""

    async def handle_request_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search Radarr/Sonarr and present an interactive selection menu."""
        if not await self._enforce_request_channel(interaction):
            return

        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty title to search.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        results = await self.arr.search(media_type, query, limit=10)
        if not results:
            await _send_interaction_message(
                interaction,
                f"No {media_type} results found matching **{query}**.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = RequestConfirmView(
            requester_id=interaction.user.id,
            items=results,
            on_submit=lambda inter, chosen, season: self._on_request_selected(
                inter, media_type=media_type, result=chosen, season=season
            ),
            placeholder=f"Other {'movie' if media_type == 'movie' else 'TV series'} options...",
        )
        embed = build_media_preview_embed(view.selected_item)
        sent = await _send_interaction_message(
            interaction,
            f"Search results for **{query}** — review the selection or pick another option, then click **Submit**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    @staticmethod
    def _request_season_selection(request: MediaRequest) -> SeasonSelection | None:
        if request.media_type != "tv" or request.season_mode is None:
            return None
        if request.season_mode == "future":
            return SeasonSelection(future_seasons=True)
        if request.season_number is not None:
            return SeasonSelection(season_number=request.season_number)
        return None

    @staticmethod
    def _compute_baseline_season_number(
        result: MediaSearchResult, dup: DuplicateCheckResult
    ) -> int:
        seasons = (
            dup.library_item.seasons
            if dup.library_item is not None and dup.library_item.seasons
            else result.seasons
        )
        aired = [
            s.season_number
            for s in seasons
            if s.season_number >= 1 and (s.episode_count > 0 or s.has_any_file)
        ]
        return max(aired, default=0)

    async def _reconcile_completed_requests(
        self,
        *,
        media_type: str,
        external_id: int,
        dup: DuplicateCheckResult,
        active_reqs: list[MediaRequest],
        season: SeasonSelection | None = None,
    ) -> tuple[bool, DuplicateCheckResult, list[MediaRequest]]:
        """Verify completed DB requests against Radarr/Sonarr and clear stale rows.

        Returns ``(is_actually_completed, updated_dup, remaining_in_progress_reqs)``.
        """
        if media_type == "tv" and season is not None:
            lib_item = (
                dup.library_item
                if dup.library_item is not None
                else await self.arr.find_in_library(media_type, external_id)
            )
            if dup.library_item is None and lib_item is not None:
                dup = DuplicateCheckResult(
                    library_item=lib_item, queue_item=dup.queue_item
                )

            if season.future_seasons:
                # Past completed seasons or past future-season subscriptions don't block new future requests
                in_progress = [
                    r for r in active_reqs if r.status != RequestStatus.COMPLETED
                ]
                return False, dup, in_progress

            assert season.season_number is not None
            season_info = (
                lib_item.get_season(season.season_number)
                if lib_item is not None
                else None
            )
            season_completed_in_arr = (
                season_info is not None and season_info.is_completed
            )
            completed_reqs = [
                r for r in active_reqs if r.status == RequestStatus.COMPLETED
            ]
            if completed_reqs:
                if season_completed_in_arr:
                    return True, dup, active_reqs
                await self.db.update_active_requests_status(
                    media_type=media_type,
                    external_id=external_id,
                    status=RequestStatus.DELETED,
                    from_statuses=(RequestStatus.COMPLETED,),
                    season_mode="season",
                    season_number=season.season_number,
                )
                in_progress = [
                    r for r in active_reqs if r.status != RequestStatus.COMPLETED
                ]
                return False, dup, in_progress
            if season_completed_in_arr:
                return True, dup, active_reqs
            return False, dup, active_reqs

        completed_reqs = [r for r in active_reqs if r.status == RequestStatus.COMPLETED]
        if completed_reqs:
            lib_item = (
                dup.library_item
                if dup.library_item is not None
                else await self.arr.find_in_library(media_type, external_id)
            )
            if lib_item is not None and lib_item.has_file:
                return True, dup, active_reqs

            await self.db.update_active_requests_status(
                media_type=media_type,
                external_id=external_id,
                status=RequestStatus.DELETED,
                from_statuses=(RequestStatus.COMPLETED,),
            )
            if dup.library_item is None and lib_item is not None:
                dup = DuplicateCheckResult(
                    library_item=lib_item, queue_item=dup.queue_item
                )
            in_progress = [
                r for r in active_reqs if r.status != RequestStatus.COMPLETED
            ]
            return False, dup, in_progress

        if dup.library_item is not None and dup.library_item.has_file:
            return True, dup, active_reqs
        return False, dup, active_reqs

    async def _on_request_selected(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        result: MediaSearchResult,
        season: SeasonSelection | None = None,
    ) -> None:
        """Process a user's selected movie or TV series request."""
        dup = (
            await self.arr.check_duplicate(
                media_type, result.external_id, season=season
            )
            if season is not None
            else await self.arr.check_duplicate(media_type, result.external_id)
        )
        active_reqs = await self.db.find_active_requests(
            media_type=media_type,
            external_id=result.external_id,
            season_mode=season.mode if season is not None else None,
            season_number=(
                season.season_number
                if (season is not None and not season.future_seasons)
                else None
            ),
        )
        is_completed, dup, in_progress_reqs = await self._reconcile_completed_requests(
            media_type=media_type,
            external_id=result.external_id,
            dup=dup,
            active_reqs=active_reqs,
            season=season,
        )
        display_title = self._format_title_with_season(result.title, season=season)
        if is_completed:
            await _edit_or_send(
                interaction,
                f"**{display_title}** is already in the library.",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        user_req = next(
            (r for r in in_progress_reqs if r.user_id == interaction.user.id),
            None,
        )
        if user_req is not None:
            await _edit_or_send(
                interaction,
                f"You already have an active request for **{display_title}** (status: `{user_req.status.value}`).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        decision = await self.quotas.evaluate_request(
            interaction.user, additional_gb=result.estimated_size_gb
        )
        if not decision.allowed:
            if decision.violation_type == "max_requests":
                oldest = await self.quotas.get_oldest_counted_request(
                    interaction.user.id
                )
                if oldest is not None:
                    oldest_title = self._format_title_with_season(
                        oldest.title,
                        season_mode=oldest.season_mode,
                        season_number=oldest.season_number,
                    )
                    confirm_view = ConfirmRemoveOldestView(
                        requester_id=interaction.user.id,
                        oldest_request=oldest,
                        on_confirm=lambda inter, old: self._on_remove_oldest_confirmed(  # type: ignore[attr-defined]
                            inter,
                            oldest=old,
                            media_type=media_type,
                            new_result=result,
                            season=season,
                        ),
                    )
                    await _edit_or_send(
                        interaction,
                        (
                            f"{decision.reason}\n"
                            f"You need to delete a request before requesting **{display_title}**.\n"
                            f"Would you like to remove your oldest request: "
                            f"**[{oldest.media_type.upper()}] {oldest_title}** "
                            f"(status: `{oldest.status.value}`, requested {oldest.created_at.strftime('%Y-%m-%d')})?"
                        ),
                        embed=None,
                        view=confirm_view,
                    )
                    return

            await _edit_or_send(
                interaction,
                decision.reason or "Request quota exceeded.",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        msg = await self._submit_or_queue_request(
            interaction,
            media_type=media_type,
            result=result,
            dup=dup,
            season=season,
        )
        await _edit_or_send(
            interaction,
            msg,
            embed=None,
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )

    async def _submit_or_queue_request(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        result: MediaSearchResult,
        dup: DuplicateCheckResult | None = None,
        season: SeasonSelection | None = None,
    ) -> str:
        """Submit a request to Radarr/Sonarr or queue it for admin approval."""
        season_mode = season.mode if season is not None else None
        season_number = (
            season.season_number
            if (season is not None and not season.future_seasons)
            else None
        )
        display_title = self._format_title_with_season(result.title, season=season)

        if dup is None:
            dup = (
                await self.arr.check_duplicate(
                    media_type, result.external_id, season=season
                )
                if season is not None
                else await self.arr.check_duplicate(media_type, result.external_id)
            )
        baseline_season = (
            self._compute_baseline_season_number(result, dup)
            if (season is not None and season.future_seasons)
            else None
        )

        needs_approval = self.config.approvals.require_for_requests and not is_admin(
            interaction.user, self.config
        )
        if needs_approval:
            req = await self.db.create_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                size_gb=result.estimated_size_gb,
                status=RequestStatus.PENDING_APPROVAL,
                poster_url=result.poster_url,
                season_number=season_number,
                season_mode=season_mode,
                baseline_season_number=baseline_season,
            )
            approval = await self.db.create_approval(
                action_type=ApprovalActionType.REQUEST,
                requester_id=interaction.user.id,
                requester_name=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                size_gb=result.estimated_size_gb,
                request_id=req.id,
                season_number=season_number,
                season_mode=season_mode,
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=display_title,
                external_id=result.external_id,
                status="pending_approval",
            )
            if self.approval_dispatcher is not None:
                await self.approval_dispatcher(approval)
            return f"Request for **{display_title}** has been submitted for admin approval (#{req.id})."

        if dup.library_item is not None:
            arr_id = dup.library_item.arr_id
            resolved_title = dup.library_item.title
            resolved_display = self._format_title_with_season(
                resolved_title, season=season
            )
            if dup.queue_item is not None:
                await self.arr.tag_requester(media_type, arr_id, interaction.user.id)
                req_status = RequestStatus.DOWNLOADING
                log_status = "joined_downloading"
                reply = f"Added you to the active download for **{resolved_display}**!"
            elif media_type == "tv" and season is not None:
                await self.arr.request_series_season(
                    arr_id, season, requester_id=interaction.user.id
                )
                req_status = RequestStatus.PENDING
                log_status = "searched_existing_season"
                reply = f"Requested **{resolved_display}**!"
            else:
                await self.arr.tag_requester(media_type, arr_id, interaction.user.id)
                await self.arr.search_existing(media_type, arr_id)
                req_status = RequestStatus.PENDING
                log_status = "searched_existing"
                reply = f"Triggered search for **{resolved_display}**!"
            await self.db.create_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=resolved_title,
                external_id=result.external_id,
                arr_id=arr_id,
                size_gb=result.estimated_size_gb,
                status=req_status,
                poster_url=result.poster_url,
                season_number=season_number,
                season_mode=season_mode,
                baseline_season_number=baseline_season,
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=resolved_display,
                external_id=result.external_id,
                status=log_status,
            )
            return reply

        if dup.queue_item is not None:
            if dup.queue_item.arr_id is not None:
                await self.arr.tag_requester(
                    media_type, dup.queue_item.arr_id, interaction.user.id
                )
            await self.db.create_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                arr_id=dup.queue_item.arr_id,
                size_gb=result.estimated_size_gb,
                status=RequestStatus.DOWNLOADING,
                poster_url=result.poster_url,
                season_number=season_number,
                season_mode=season_mode,
                baseline_season_number=baseline_season,
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=display_title,
                external_id=result.external_id,
                status="joined_downloading",
            )
            return f"Added you to the active download for **{display_title}**!"

        if season is not None:
            added = await self.arr.add_media(
                media_type,
                result,
                skip_duplicate_check=True,
                season=season,
                requester_id=interaction.user.id,
            )
        else:
            added = await self.arr.add_media(
                media_type,
                result,
                skip_duplicate_check=True,
                requester_id=interaction.user.id,
            )
        added_display = self._format_title_with_season(added.title, season=season)
        await self.db.create_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=added.title,
            external_id=result.external_id,
            arr_id=added.arr_id,
            size_gb=result.estimated_size_gb,
            status=RequestStatus.PENDING,
            poster_url=result.poster_url,
            season_number=season_number,
            season_mode=season_mode,
            baseline_season_number=baseline_season,
        )
        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=added_display,
            external_id=result.external_id,
            status="submitted",
        )
        return f"Requested **{added_display}** successfully!"
