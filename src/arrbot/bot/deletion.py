"""Unified request removal (/remove) and admin library deletion (/delete) handlers."""

from __future__ import annotations

import inspect
from collections.abc import Sequence

import discord

from arrbot.arr_service import (
    ArrServiceError,
    LibraryItem,
    SeasonInfo,
    SeasonSelection,
    format_deletion_notification,
)
from arrbot.bot.base import ArrBotBase
from arrbot.bot.constants import (
    INCOMPLETE_REQUEST_STATUSES,
    REQUEST_DISMISS_AFTER_SECONDS,
)
from arrbot.bot.messaging import _edit_or_send, _send_interaction_message
from arrbot.db import (
    ACTIVE_REQUEST_STATUSES,
    DELETABLE_REQUEST_STATUSES,
    MediaRequest,
    RequestStatus,
)
from arrbot.discord_notify import send_notification_channel
from arrbot.logger import log_api_error, log_media_deletion, log_media_request
from arrbot.permissions import is_admin
from arrbot.views import (
    DeleteConfirmView,
    DeleteSeasonOption,
    DeleteTarget,
    RemoveConfirmView,
    build_media_preview_embed,
)


class DeleteCommandsMixin(ArrBotBase):
    """Slash command handlers for ``/remove movie|tv`` and admin ``/delete movie|tv``."""

    @staticmethod
    def _pending_status_label(
        request: MediaRequest, season_info: SeasonInfo | None = None
    ) -> str:
        """Format a clear pending status description for dropdowns and embeds."""
        if request.status == RequestStatus.PENDING_APPROVAL:
            return "Pending (awaiting approval)"
        if request.status == RequestStatus.APPROVED:
            return "Pending (approved)"
        if request.status == RequestStatus.DOWNLOADING:
            if season_info is not None and season_info.has_any_file:
                total_str = (
                    str(season_info.total_episode_count)
                    if season_info.total_episode_count
                    else "?"
                )
                return f"Pending (downloading • {season_info.episode_file_count}/{total_str} eps)"
            return "Pending (downloading)"
        return "Pending (queued/searching)"

    @staticmethod
    def _library_season_status_label(season_info: SeasonInfo) -> str:
        if season_info.is_completed:
            return (
                f"Completed ({season_info.episode_file_count}/{season_info.total_episode_count} eps) "
                f"• {season_info.size_on_disk_gb:.1f} GB"
            )
        total_str = (
            str(season_info.total_episode_count)
            if season_info.total_episode_count
            else "?"
        )
        return (
            f"In progress ({season_info.episode_file_count}/{total_str} eps) "
            f"• {season_info.size_on_disk_gb:.1f} GB"
        )

    def _build_tv_season_options(
        self,
        *,
        lib_item: LibraryItem | None,
        requests: Sequence[MediaRequest],
        include_all_library_seasons: bool,
    ) -> tuple[DeleteSeasonOption, ...]:
        """Build ordered season options for a TV DeleteTarget."""
        season_reqs: dict[int, list[MediaRequest]] = {}
        future_reqs: list[MediaRequest] = []
        unscoped_reqs: list[MediaRequest] = []

        for req in requests:
            if req.season_mode == "season" and req.season_number is not None:
                season_reqs.setdefault(req.season_number, []).append(req)
            elif req.season_mode == "future":
                if (
                    req.status == RequestStatus.COMPLETED
                    and req.tracked_season_number is not None
                ):
                    season_reqs.setdefault(req.tracked_season_number, []).append(req)
                else:
                    future_reqs.append(req)
            else:
                unscoped_reqs.append(req)

        has_completed_unscoped = any(
            r.status == RequestStatus.COMPLETED for r in unscoped_reqs
        )
        if lib_item is not None and (
            include_all_library_seasons or has_completed_unscoped
        ):
            for s_info in lib_item.deletable_seasons:
                season_reqs.setdefault(s_info.season_number, [])

        options: list[DeleteSeasonOption] = []
        if future_reqs:
            options.append(
                DeleteSeasonOption(
                    selection=SeasonSelection(future_seasons=True),
                    is_pending=True,
                    status_label=self._pending_status_label(future_reqs[0]),
                    size_gb=0.0,
                    requests=tuple(future_reqs),
                )
            )

        for s_num in sorted(season_reqs.keys(), reverse=True):
            reqs_for_season = season_reqs[s_num]
            s_info = lib_item.get_season(s_num) if lib_item is not None else None
            effective_reqs = reqs_for_season or (
                unscoped_reqs if has_completed_unscoped else []
            )
            is_pending = (
                all(r.status in INCOMPLETE_REQUEST_STATUSES for r in effective_reqs)
                if effective_reqs
                else False
            )
            size_gb = (
                s_info.size_on_disk_gb
                if s_info is not None and s_info.size_on_disk_gb > 0
                else max((r.size_gb for r in effective_reqs), default=0.0)
            )
            if is_pending and effective_reqs:
                status_label = self._pending_status_label(effective_reqs[0], s_info)
            elif s_info is not None and (s_info.has_any_file or s_info.is_completed):
                status_label = self._library_season_status_label(s_info)
            else:
                status_label = f"Completed • {size_gb:.1f} GB"
            options.append(
                DeleteSeasonOption(
                    selection=SeasonSelection(season_number=s_num),
                    is_pending=is_pending,
                    status_label=status_label,
                    size_gb=size_gb,
                    requests=tuple(effective_reqs),
                )
            )

        return tuple(options)

    def _build_delete_target(
        self,
        *,
        media_type: str,
        lib_item: LibraryItem | None,
        requests: Sequence[MediaRequest],
        include_all_library_seasons: bool,
    ) -> DeleteTarget:
        """Combine library metadata and DB requests into a single DeleteTarget."""
        primary = requests[0] if requests else None
        title = lib_item.title if lib_item is not None else primary.title  # type: ignore[union-attr]
        external_id = (
            lib_item.external_id if lib_item is not None else primary.external_id  # type: ignore[union-attr]
        )
        arr_id = lib_item.arr_id if lib_item is not None else primary.arr_id  # type: ignore[union-attr]
        year = lib_item.year if lib_item is not None else None
        overview = lib_item.overview if lib_item is not None else ""
        poster_url = (
            lib_item.poster_url
            if lib_item is not None and lib_item.poster_url
            else (primary.poster_url if primary is not None else None)
        )
        size_gb = (
            lib_item.size_on_disk_gb
            if lib_item is not None and lib_item.size_on_disk_gb > 0
            else max((r.size_gb for r in requests), default=0.0)
        )

        if media_type == "tv":
            season_options = self._build_tv_season_options(
                lib_item=lib_item,
                requests=requests,
                include_all_library_seasons=include_all_library_seasons,
            )
            if season_options:
                is_pending = all(opt.is_pending for opt in season_options)
                pending_count = sum(1 for opt in season_options if opt.is_pending)
                completed_count = len(season_options) - pending_count
                if completed_count and pending_count:
                    status_summary = (
                        f"{completed_count} completed • {pending_count} pending"
                    )
                elif pending_count:
                    status_summary = (
                        season_options[0].status_label
                        if pending_count == 1
                        else f"{pending_count} pending seasons"
                    )
                else:
                    status_summary = f"Downloaded • {size_gb:.1f} GB"
                return DeleteTarget(
                    media_type=media_type,
                    title=title,
                    external_id=external_id,
                    arr_id=arr_id,
                    year=year,
                    overview=overview,
                    poster_url=poster_url,
                    size_on_disk_gb=size_gb,
                    is_pending=is_pending,
                    status_summary=status_summary,
                    requests=tuple(requests),
                    season_options=season_options,
                )

        if requests:
            is_pending = all(r.status in INCOMPLETE_REQUEST_STATUSES for r in requests)
            status_summary = (
                self._pending_status_label(requests[0])
                if is_pending
                else f"Downloaded • {size_gb:.1f} GB"
            )
        else:
            is_pending = not (lib_item is not None and lib_item.has_file)
            status_summary = (
                "Pending (unclaimed / no files)"
                if is_pending
                else f"Downloaded • {size_gb:.1f} GB"
            )

        return DeleteTarget(
            media_type=media_type,
            title=title,
            external_id=external_id,
            arr_id=arr_id,
            year=year,
            overview=overview,
            poster_url=poster_url,
            size_on_disk_gb=size_gb,
            is_pending=is_pending,
            status_summary=status_summary,
            requests=tuple(requests),
        )

    async def _find_targets(
        self,
        *,
        media_type: str,
        query: str,
        user_id: int,
        include_all_library: bool,
    ) -> list[DeleteTarget]:
        """Discover eligible targets from the caller's requests or the full library."""
        lowered = query.lower()
        library = await self.arr.list_library(media_type)
        lib_by_ext: dict[int, LibraryItem] = {
            item.external_id: item for item in library if item.external_id > 0
        }
        lib_by_arr: dict[int, LibraryItem] = {item.arr_id: item for item in library}

        scoped_user_reqs = await self.db.list_requests(
            user_id=None if include_all_library else user_id,
            media_type=media_type,
            limit=None,
        )
        active_reqs = [
            req for req in scoped_user_reqs if req.status in ACTIVE_REQUEST_STATUSES
        ]

        reqs_by_key: dict[tuple[str, int], list[MediaRequest]] = {}
        for req in active_reqs:
            key = (
                ("ext", req.external_id)
                if req.external_id > 0
                else ("arr", req.arr_id or req.id)
            )
            reqs_by_key.setdefault(key, []).append(req)

        targets: list[DeleteTarget] = []
        if include_all_library:
            for item in library:
                if lowered not in item.title.lower():
                    continue
                key = (
                    ("ext", item.external_id)
                    if item.external_id > 0
                    else ("arr", item.arr_id)
                )
                targets.append(
                    self._build_delete_target(
                        media_type=media_type,
                        lib_item=item,
                        requests=reqs_by_key.get(key, ()),
                        include_all_library_seasons=True,
                    )
                )
            return targets

        for key, reqs in reqs_by_key.items():
            lib_item = (
                lib_by_ext.get(reqs[0].external_id)
                if reqs[0].external_id > 0
                else (
                    lib_by_arr.get(reqs[0].arr_id)
                    if reqs[0].arr_id is not None
                    else None
                )
            )
            effective_title = lib_item.title if lib_item is not None else reqs[0].title
            if lowered not in effective_title.lower() and not any(
                lowered in r.title.lower() for r in reqs
            ):
                continue
            targets.append(
                self._build_delete_target(
                    media_type=media_type,
                    lib_item=lib_item,
                    requests=reqs,
                    include_all_library_seasons=False,
                )
            )

        return targets

    async def handle_remove_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search the caller's active requests and show a removal confirmation preview."""
        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty title to remove.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        matches = await self._find_targets(
            media_type=media_type,
            query=query,
            user_id=interaction.user.id,
            include_all_library=False,
        )
        if not matches:
            label = self.config.request_label_for(media_type)
            await _send_interaction_message(
                interaction,
                f"No active or pending {label} in your requests matches **{query}**.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = RemoveConfirmView(
            requester_id=interaction.user.id,
            items=matches,
            on_submit=lambda inter, chosen, season: self._on_remove_confirmed(
                inter, chosen, season=season
            ),
            placeholder=f"Other {'movie' if media_type == 'movie' else 'TV series'} options...",
        )
        embed = build_media_preview_embed(
            view.selected_item, season=view.selected_season
        )
        sent = await _send_interaction_message(
            interaction,
            f"Matches for **{query}** — review the selection or pick another option, then click **Remove**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    async def handle_delete_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Admin-only search of the *arr library and show deletion preview."""
        if not is_admin(interaction.user, self.config):
            await _send_interaction_message(
                interaction,
                "Only designated admins can delete media from the library.",
                ephemeral=True,
            )
            return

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

        matches = await self._find_targets(
            media_type=media_type,
            query=query,
            user_id=interaction.user.id,
            include_all_library=True,
        )
        if not matches:
            label = self.config.request_label_for(media_type)
            await _send_interaction_message(
                interaction,
                f"No {label} in the library matches **{query}**.",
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
            f"Matches for **{query}** — review the selection or pick another option, then click **Delete**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    @staticmethod
    def _filter_requests_for_scope(
        active_reqs: Sequence[MediaRequest],
        *,
        is_future_season: bool,
        season_num: int | None,
    ) -> list[MediaRequest]:
        if is_future_season:
            return [
                r
                for r in active_reqs
                if r.season_mode == "future" and r.tracked_season_number is None
            ]
        if season_num is not None:
            return [
                r
                for r in active_reqs
                if (r.season_mode == "season" and r.season_number == season_num)
                or (r.season_mode == "future" and r.tracked_season_number == season_num)
                or r.season_mode is None
            ]
        return list(active_reqs)

    @staticmethod
    def _select_caller_requests(
        scoped_reqs: Sequence[MediaRequest], user_id: int
    ) -> list[MediaRequest]:
        owned = [r for r in scoped_reqs if r.user_id == user_id]
        season_specific = [r for r in owned if r.season_mode is not None]
        return season_specific or owned

    @staticmethod
    def _resolve_scope_args(
        item: LibraryItem | DeleteTarget, season: SeasonSelection | None
    ) -> tuple[bool, int | None, bool, str | None]:
        is_future_season = (
            item.media_type == "tv" and season is not None and season.future_seasons
        )
        season_num = (
            season.season_number
            if item.media_type == "tv"
            and season is not None
            and not season.future_seasons
            else None
        )
        is_season_delete = season_num is not None
        season_mode = "season" if is_season_delete else None
        return is_future_season, season_num, is_season_delete, season_mode

    async def _resolve_arr_id(self, item: LibraryItem | DeleteTarget) -> int | None:
        arr_id = item.arr_id
        if arr_id is None:
            found_lib = await self.arr.find_in_library(
                item.media_type, item.external_id
            )
            if found_lib is not None:
                arr_id = found_lib.arr_id
        return arr_id

    async def _cancel_pending_requests(
        self,
        interaction: discord.Interaction,
        *,
        target_reqs: Sequence[MediaRequest],
        display_title: str,
    ) -> str:
        """Cancel the caller's pending/incomplete requests while preserving other users' downloads."""
        for req in target_reqs:
            if await self._has_other_arr_requests(req):  # type: ignore[attr-defined]
                await self._release_season_from_arr(req)  # type: ignore[attr-defined]
            elif not await self._has_other_same_season_requests(req):  # type: ignore[attr-defined]
                season_num = (
                    req.season_number
                    if req.season_mode == "season"
                    else req.tracked_season_number
                )
                if req.season_mode != "future" or season_num is not None:
                    queue_item = await self.arr.find_in_queue(
                        req.media_type,
                        arr_id=req.arr_id,
                        external_id=req.external_id,
                        season_number=season_num,
                    )
                    if queue_item is not None:
                        await self.arr.remove_from_queue(
                            req.media_type,
                            queue_item.queue_id,
                            remove_from_client=True,
                        )
                season_sel = self._season_selection_for_request(req)  # type: ignore[attr-defined]
                if (
                    season_sel is not None
                    and req.arr_id is not None
                    and hasattr(self.arr, "unmonitor_series_season")
                ):
                    await self.arr.unmonitor_series_season(req.arr_id, season_sel)

            await self.db.update_request_status(req.id, RequestStatus.CANCELLED)
            await self._cancel_pending_approvals_for_request(
                req.id, cancelled_by=interaction.user.id
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=req.media_type,
                title=display_title,
                external_id=req.external_id,
                status="cancelled",
            )

        if len(target_reqs) == 1:
            return (
                f"Cancelled pending request **#{target_reqs[0].id} ({display_title})**."
            )
        return f"Cancelled {len(target_reqs)} pending requests for **{display_title}**."

    async def _execute_library_deletion(
        self,
        interaction: discord.Interaction,
        *,
        item: LibraryItem | DeleteTarget,
        arr_id: int,
        season: SeasonSelection | None,
        season_num: int | None,
        is_season_delete: bool,
        display_title: str,
        scoped_reqs: Sequence[MediaRequest],
    ) -> None:
        """Delete media or season from Radarr/Sonarr, update DB state, and notify channel."""
        if season_num is not None:
            series_deleted = await self.arr.delete_series_season(arr_id, season_num)
            if series_deleted:
                await self._cancel_pending_approvals_for_media(  # type: ignore[attr-defined]
                    media_type=item.media_type,
                    external_id=item.external_id,
                    cancelled_by=interaction.user.id,
                )
                await self.db.update_active_requests_status(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    status=RequestStatus.DELETED,
                    from_statuses=DELETABLE_REQUEST_STATUSES,
                )
                await self.db.update_active_requests_status(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    status=RequestStatus.CANCELLED,
                    from_statuses=(RequestStatus.PENDING_APPROVAL,),
                )
                reply = (
                    f"Deleted **{display_title}** and removed **{item.title}** "
                    "from Sonarr (no remaining seasons)."
                )
            else:
                await self._cancel_pending_approvals_for_media(  # type: ignore[attr-defined]
                    media_type=item.media_type,
                    external_id=item.external_id,
                    cancelled_by=interaction.user.id,
                    season_number=season_num,
                )
                await self.db.mark_season_requests_deleted(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    season_number=season_num,
                )
                for req in scoped_reqs:
                    if req.status == RequestStatus.PENDING_APPROVAL:
                        await self.db.update_request_status(
                            req.id, RequestStatus.CANCELLED
                        )
                reply = f"Deleted **{display_title}** from Sonarr."
        else:
            queue_item = await self.arr.find_in_queue(
                item.media_type,
                arr_id=arr_id,
                external_id=item.external_id,
            )
            if queue_item is not None:
                await self.arr.remove_from_queue(
                    item.media_type,
                    queue_item.queue_id,
                    remove_from_client=True,
                )
            await self.arr.delete_media(item.media_type, arr_id, delete_files=True)
            await self._cancel_pending_approvals_for_media(  # type: ignore[attr-defined]
                media_type=item.media_type,
                external_id=item.external_id,
                cancelled_by=interaction.user.id,
            )
            await self.db.update_active_requests_status(
                media_type=item.media_type,
                external_id=item.external_id,
                status=RequestStatus.DELETED,
                from_statuses=DELETABLE_REQUEST_STATUSES,
            )
            await self.db.update_active_requests_status(
                media_type=item.media_type,
                external_id=item.external_id,
                status=RequestStatus.CANCELLED,
                from_statuses=(RequestStatus.PENDING_APPROVAL,),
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
        await send_notification_channel(
            self,
            self.config,
            format_deletion_notification(
                item.title,
                season=season if is_season_delete else None,
            ),
        )

    async def _on_remove_confirmed(
        self,
        interaction: discord.Interaction,
        item: LibraryItem | DeleteTarget,
        season: SeasonSelection | None = None,
    ) -> None:
        """Remove caller's request, deleting media only if no other requests persist."""
        caller_is_admin = is_admin(interaction.user, self.config)
        is_future_season, season_num, is_season_delete, season_mode = (
            self._resolve_scope_args(item, season)
        )
        display_title = self._format_title_with_season(
            item.title,
            season=season if (is_season_delete or is_future_season) else None,
        )

        active_reqs = await self.db.find_active_requests(
            media_type=item.media_type, external_id=item.external_id
        )
        scoped_reqs = self._filter_requests_for_scope(
            active_reqs, is_future_season=is_future_season, season_num=season_num
        )
        caller_reqs = self._select_caller_requests(scoped_reqs, interaction.user.id)

        if not caller_reqs:
            await _edit_or_send(
                interaction,
                f"You do not have an active request for **{display_title}**.",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if isinstance(item, DeleteTarget):
            s_opt = item.get_season_option(season)
            target_is_pending = (
                s_opt.is_pending if s_opt is not None else item.is_pending
            )
        else:
            target_is_pending = not item.has_file

        is_pending_target = target_is_pending and all(
            r.status in INCOMPLETE_REQUEST_STATUSES for r in caller_reqs
        )
        if is_pending_target:
            reply = await self._cancel_pending_requests(
                interaction,
                target_reqs=caller_reqs,
                display_title=display_title,
            )
            await _edit_or_send(
                interaction,
                reply,
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        other_active = [
            r
            for r in scoped_reqs
            if r.user_id != interaction.user.id
            and r.status
            in (
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
                RequestStatus.DOWNLOADING,
                RequestStatus.COMPLETED,
            )
        ]
        if other_active:
            for req in caller_reqs:
                await self.db.update_request_status(req.id, RequestStatus.DELETED)
                log_media_request(
                    user_id=interaction.user.id,
                    username=str(interaction.user),
                    media_type=req.media_type,
                    title=display_title,
                    external_id=req.external_id,
                    status="deleted",
                )
            try:
                arr_id = await self._resolve_arr_id(item)
                if arr_id is not None:
                    remaining_user_reqs = await self.db.find_active_requests(
                        media_type=item.media_type,
                        external_id=item.external_id,
                        user_id=interaction.user.id,
                    )
                    if not remaining_user_reqs:
                        await self.arr.untag_label(
                            item.media_type, arr_id, str(interaction.user.id)
                        )
            except ArrServiceError as exc:
                log_api_error(
                    service="radarr" if item.media_type == "movie" else "sonarr",
                    operation="untag_released_requester",
                    error=exc,
                    user_id=interaction.user.id,
                    context=f"external_id={item.external_id}",
                )
            await _edit_or_send(
                interaction,
                f"Released your request for **{display_title}** (kept for other requester(s)).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        arr_id = await self._resolve_arr_id(item)
        if arr_id is None:
            for req in caller_reqs:
                await self.db.update_request_status(req.id, RequestStatus.DELETED)
            await _edit_or_send(
                interaction,
                f"Removed **{display_title}** from tracked requests (not found in library).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        size_gb = item.size_on_disk_gb
        if isinstance(item, DeleteTarget):
            s_opt = item.get_season_option(season)
            if s_opt is not None:
                size_gb = s_opt.size_gb
        elif season_num is not None:
            season_info = item.get_season(season_num)
            if season_info is not None:
                size_gb = season_info.size_on_disk_gb
        if size_gb <= 0:
            size_gb = caller_reqs[0].size_gb

        needs_approval = (
            self.config.approvals.require_for_deletions and not caller_is_admin
        )
        if needs_approval:
            approval = await self._nominate_for_deletion_approval(  # type: ignore[attr-defined]
                interaction,
                media_type=item.media_type,
                title=item.title,
                external_id=item.external_id,
                arr_id=arr_id,
                size_gb=size_gb,
                active_req=caller_reqs[0],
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

        await self._execute_library_deletion(
            interaction,
            item=item,
            arr_id=arr_id,
            season=season,
            season_num=season_num,
            is_season_delete=is_season_delete,
            display_title=display_title,
            scoped_reqs=scoped_reqs,
        )

    async def _on_delete_confirmed(
        self,
        interaction: discord.Interaction,
        item: LibraryItem | DeleteTarget,
        season: SeasonSelection | None = None,
    ) -> None:
        """Admin-only deletion of a library item or season regardless of active requests."""
        if not is_admin(interaction.user, self.config):
            await _edit_or_send(
                interaction,
                "Only designated admins can delete media from the library.",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        is_future_season, season_num, is_season_delete, _ = self._resolve_scope_args(
            item, season
        )
        display_title = self._format_title_with_season(
            item.title,
            season=season if (is_season_delete or is_future_season) else None,
        )

        active_reqs = await self.db.find_active_requests(
            media_type=item.media_type, external_id=item.external_id
        )
        scoped_reqs = self._filter_requests_for_scope(
            active_reqs, is_future_season=is_future_season, season_num=season_num
        )
        arr_id = await self._resolve_arr_id(item)

        if is_future_season:
            if arr_id is not None and hasattr(self.arr, "unmonitor_series_season"):
                await self.arr.unmonitor_series_season(
                    arr_id, SeasonSelection(future_seasons=True)
                )
            await self._cancel_pending_approvals_for_media(  # type: ignore[attr-defined]
                media_type=item.media_type,
                external_id=item.external_id,
                cancelled_by=interaction.user.id,
                future_only=True,
            )
            for req in scoped_reqs:
                await self.db.update_request_status(req.id, RequestStatus.CANCELLED)
            await _edit_or_send(
                interaction,
                f"Stopped monitoring future seasons for **{item.title}** and cancelled {len(scoped_reqs)} request(s).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if arr_id is None:
            await self._cancel_pending_approvals_for_media(  # type: ignore[attr-defined]
                media_type=item.media_type,
                external_id=item.external_id,
                cancelled_by=interaction.user.id,
                season_number=season_num,
            )
            for req in scoped_reqs:
                target_status = (
                    RequestStatus.CANCELLED
                    if req.status == RequestStatus.PENDING_APPROVAL
                    else RequestStatus.DELETED
                )
                await self.db.update_request_status(req.id, target_status)
            await _edit_or_send(
                interaction,
                f"Removed **{display_title}** from tracked requests (not found in library).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        await self._execute_library_deletion(
            interaction,
            item=item,
            arr_id=arr_id,
            season=season,
            season_num=season_num,
            is_season_delete=is_season_delete,
            display_title=display_title,
            scoped_reqs=scoped_reqs,
        )
