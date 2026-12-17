"""Background polling task for tracking download completion and notifying users."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime
from typing import TYPE_CHECKING

from discord.ext import tasks

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    HistoryItem,
    LibraryItem,
    QueueItem,
    format_season_label,
)
from arrbot.config import AppConfig
from arrbot.db import Database, MediaRequest, RequestStatus
from arrbot.logger import get_logger, log_api_error
from arrbot.poller.helpers import (
    ACTIVE_POLL_STATUSES,
    ServiceSnapshot,
    has_imported_season_history,
    has_season_pack_history,
    is_in_queue,
    parse_history_dt,
    resolve_future_season,
    resolve_media_metadata,
)
from arrbot.poller.notifications import (
    GroupKey,
    NotificationEntry,
    send_completion_notifications,
    send_first_episode_notifications,
)

if TYPE_CHECKING:
    from discord.ext import commands


class DownloadPoller:
    """Periodically polls Radarr/Sonarr to update request state and send completion alerts."""

    def __init__(
        self,
        *,
        bot: commands.Bot,
        config: AppConfig,
        db: Database,
        arr: ArrService,
    ) -> None:
        self.bot = bot
        self.config = config
        self.db = db
        self.arr = arr
        self._log = get_logger("poller")
        self._notified_request_ids: set[int] = set()
        self.loop.change_interval(seconds=float(config.polling.interval_seconds))

    @tasks.loop(seconds=60.0)
    async def loop(self) -> None:
        """Execute one polling cycle on the configured interval."""
        await self.poll_once()

    @loop.error
    async def _on_poll_error(self, error: BaseException) -> None:
        log_api_error(
            service="poller",
            operation="poll_loop",
            error=str(error),
        )

    def is_running(self) -> bool:
        """Return True if the background polling loop is currently active."""
        return self.loop.is_running()

    def start(self) -> None:
        """Start the periodic polling task if not already running."""
        if not self.loop.is_running():
            self.loop.start()
            self._log.info(
                "Started download polling loop interval_seconds=%s",
                self.config.polling.interval_seconds,
            )

    def stop(self) -> None:
        """Cancel the periodic polling task if running."""
        if self.loop.is_running():
            self.loop.cancel()
            self._log.info("Stopped download polling loop")

    async def _fetch_service_snapshot(self, media_type: str) -> ServiceSnapshot | None:
        """Fetch queue, library maps, and imported history IDs for one service."""
        service_name = "radarr" if media_type == "movie" else "sonarr"
        try:
            queue_items = await self.arr.get_queue(media_type, include_completed=False)
            library_items = await self.arr.list_library(media_type)
            history_items = await (
                self.arr.get_history(media_type, event_type="downloadFolderImported")
                if media_type == "movie"
                else self.arr.get_history(media_type)
            )
        except ArrServiceError as exc:
            log_api_error(
                service=service_name,
                operation="poll_snapshot",
                error=exc,
            )
            return None
        except Exception as exc:  # noqa: BLE001 — keep background polling resilient to unexpected client errors
            log_api_error(
                service=service_name,
                operation="poll_snapshot",
                error=exc,
                exc_info=True,
            )
            return None

        by_arr_id: dict[int, LibraryItem] = {
            item.arr_id: item for item in library_items
        }
        by_ext_id: dict[int, LibraryItem] = {
            item.external_id: item for item in library_items if item.external_id > 0
        }
        imported_arr_ids: set[int] = {
            h.arr_id
            for h in history_items
            if h.arr_id is not None and h.event_type == "downloadFolderImported"
        }
        return ServiceSnapshot(
            queue_items=queue_items,
            by_arr_id=by_arr_id,
            by_ext_id=by_ext_id,
            imported_arr_ids=imported_arr_ids,
            history_items=history_items,
        )

    @staticmethod
    def _parse_history_dt(raw: str | None) -> datetime | None:
        return parse_history_dt(raw)

    @staticmethod
    def _is_in_queue(
        req: MediaRequest,
        queue_items: list[QueueItem],
        *,
        target_season: int | None = None,
    ) -> bool:
        return is_in_queue(req, queue_items, target_season=target_season)

    @classmethod
    def _resolve_future_season(
        cls,
        req: MediaRequest,
        *,
        resolved_arr_id: int | None,
        lib_item: LibraryItem | None,
        queue_items: list[QueueItem],
        history_items: list[HistoryItem],
    ) -> int | None:
        return resolve_future_season(
            req,
            resolved_arr_id=resolved_arr_id,
            lib_item=lib_item,
            queue_items=queue_items,
            history_items=history_items,
        )

    @classmethod
    def _has_imported_season_history(
        cls,
        req: MediaRequest,
        *,
        resolved_arr_id: int | None,
        target_season: int,
        history_items: list[HistoryItem],
    ) -> bool:
        return has_imported_season_history(
            req,
            resolved_arr_id=resolved_arr_id,
            target_season=target_season,
            history_items=history_items,
        )

    async def _resolve_media_metadata(
        self,
        group: Sequence[tuple[MediaRequest, LibraryItem | None]],
        primary_req: MediaRequest,
    ) -> tuple[str | None, str | None]:
        return await resolve_media_metadata(self.arr, group, primary_req)

    async def _propagate_first_episode(
        self,
        req: MediaRequest,
        *,
        in_queue: bool,
        resolved_arr_id: int | None,
        target_season: int,
    ) -> list[MediaRequest]:
        """Mark first-episode notification across all matching unnotified rows."""
        future_season = target_season if req.season_mode == "future" else None
        if in_queue:
            return await self.db.propagate_item_update(
                media_type=req.media_type,
                external_id=req.external_id,
                status=RequestStatus.DOWNLOADING,
                from_statuses=ACTIVE_POLL_STATUSES,
                arr_id=resolved_arr_id,
                first_episode_notified=True,
                tracked_season_number=future_season,
                season_mode=req.season_mode,
                season_number=req.season_number,
                target_future_season=future_season,
                only_unnotified_first_episode=True,
                fallback_request_id=req.id,
            )

        approved_rows = await self.db.propagate_item_update(
            media_type=req.media_type,
            external_id=req.external_id,
            status=RequestStatus.DOWNLOADING,
            from_statuses=(RequestStatus.APPROVED,),
            arr_id=resolved_arr_id,
            first_episode_notified=True,
            tracked_season_number=future_season,
            season_mode=req.season_mode,
            season_number=req.season_number,
            target_future_season=future_season,
            only_unnotified_first_episode=True,
            fallback_request_id=req.id,
        )
        other_rows = await self.db.propagate_item_update(
            media_type=req.media_type,
            external_id=req.external_id,
            status=None,
            from_statuses=(RequestStatus.PENDING, RequestStatus.DOWNLOADING),
            arr_id=resolved_arr_id,
            first_episode_notified=True,
            tracked_season_number=future_season,
            season_mode=req.season_mode,
            season_number=req.season_number,
            target_future_season=future_season,
            only_unnotified_first_episode=True,
            fallback_request_id=req.id,
        )
        return sorted(
            [*approved_rows, *other_rows],
            key=lambda item: (item.created_at, item.id),
        )

    async def _process_season_request(
        self,
        req: MediaRequest,
        *,
        snapshot: ServiceSnapshot,
        lib_item: LibraryItem | None,
        resolved_arr_id: int | None,
        processed_ids: set[int],
        first_ep_groups: dict[GroupKey, list[NotificationEntry]],
    ) -> int:
        """Evaluate one season-scoped TV request; returns 1 if completed else 0."""
        target_season = (
            self._resolve_future_season(
                req,
                resolved_arr_id=resolved_arr_id,
                lib_item=lib_item,
                queue_items=snapshot.queue_items,
                history_items=snapshot.history_items,
            )
            if req.season_mode == "future"
            else req.season_number
        )
        if target_season is None:
            return 0

        in_queue = self._is_in_queue(
            req, snapshot.queue_items, target_season=target_season
        )
        season_info = (
            lib_item.get_season(target_season) if lib_item is not None else None
        )
        season_label = (
            format_season_label("season", target_season)
            if req.season_mode == "future"
            else format_season_label(req.season_mode, req.season_number)
        )
        group_key: GroupKey = (
            req.media_type,
            req.external_id
            if req.external_id > 0
            else f"arr:{resolved_arr_id or req.id}",
            req.season_mode,
            req.season_number if req.season_mode == "season" else target_season,
        )
        future_season = target_season if req.season_mode == "future" else None

        has_first_ep = (
            season_info is not None and season_info.has_any_file
        ) or self._has_imported_season_history(
            req,
            resolved_arr_id=resolved_arr_id,
            target_season=target_season,
            history_items=snapshot.history_items,
        )
        is_season_pack_completed = has_first_ep and has_season_pack_history(
            req,
            resolved_arr_id=resolved_arr_id,
            target_season=target_season,
            history_items=snapshot.history_items,
        )
        is_season_completed = not in_queue and (
            (season_info is not None and season_info.is_completed)
            or is_season_pack_completed
        )

        if is_season_completed:
            # Flush any unnotified requesters into first_ep_groups before marking COMPLETED,
            # so single-poll full-season/pack imports still send one poster alert.
            unnotified_reqs = await self._propagate_first_episode(
                req,
                in_queue=False,
                resolved_arr_id=resolved_arr_id,
                target_season=target_season,
            )
            for u_req in unnotified_reqs:
                first_ep_groups.setdefault(group_key, []).append(
                    (u_req, lib_item, season_label)
                )

            updated_size = (
                season_info.size_on_disk_gb
                if season_info is not None and season_info.size_on_disk_gb > 0
                else None
            )
            updated_reqs = await self.db.propagate_item_update(
                media_type=req.media_type,
                external_id=req.external_id,
                status=RequestStatus.COMPLETED,
                from_statuses=ACTIVE_POLL_STATUSES,
                arr_id=resolved_arr_id,
                size_gb=updated_size,
                first_episode_notified=True,
                tracked_season_number=future_season,
                season_mode=req.season_mode,
                season_number=req.season_number,
                target_future_season=future_season,
                fallback_request_id=req.id,
            )
            for u_req in updated_reqs:
                self._notified_request_ids.add(u_req.id)
                processed_ids.add(u_req.id)
            return len(updated_reqs)

        if has_first_ep and not req.first_episode_notified:
            updated_reqs = await self._propagate_first_episode(
                req,
                in_queue=in_queue,
                resolved_arr_id=resolved_arr_id,
                target_season=target_season,
            )
            for u_req in updated_reqs:
                processed_ids.add(u_req.id)
                first_ep_groups.setdefault(group_key, []).append(
                    (u_req, lib_item, season_label)
                )
            return 0

        if in_queue:
            updated_reqs = await self.db.propagate_item_update(
                media_type=req.media_type,
                external_id=req.external_id,
                status=RequestStatus.DOWNLOADING,
                from_statuses=(
                    (RequestStatus.APPROVED, RequestStatus.PENDING)
                    if req.status == RequestStatus.DOWNLOADING
                    and (
                        req.season_mode != "future"
                        or req.tracked_season_number == target_season
                    )
                    else ACTIVE_POLL_STATUSES
                ),
                arr_id=resolved_arr_id,
                tracked_season_number=future_season,
                season_mode=req.season_mode,
                season_number=req.season_number,
                target_future_season=future_season,
                fallback_request_id=req.id,
            )
            for u_req in updated_reqs:
                processed_ids.add(u_req.id)
        return 0

    async def _process_standard_request(
        self,
        req: MediaRequest,
        *,
        snapshot: ServiceSnapshot,
        lib_item: LibraryItem | None,
        resolved_arr_id: int | None,
        processed_ids: set[int],
        completed_groups: dict[GroupKey, list[NotificationEntry]],
    ) -> int:
        """Evaluate a movie or legacy (unscoped) TV request; returns 1 if completed else 0."""
        if self._is_in_queue(req, snapshot.queue_items):
            updated_reqs = await self.db.propagate_item_update(
                media_type=req.media_type,
                external_id=req.external_id,
                status=RequestStatus.DOWNLOADING,
                from_statuses=(
                    (RequestStatus.APPROVED, RequestStatus.PENDING)
                    if req.status == RequestStatus.DOWNLOADING
                    else ACTIVE_POLL_STATUSES
                ),
                arr_id=resolved_arr_id,
                season_mode=None,
                fallback_request_id=req.id,
            )
            for u_req in updated_reqs:
                processed_ids.add(u_req.id)
            return 0

        is_imported = (
            resolved_arr_id is not None and resolved_arr_id in snapshot.imported_arr_ids
        )
        has_file = lib_item is not None and lib_item.has_file
        if not (has_file or is_imported):
            return 0

        updated_size = (
            lib_item.size_on_disk_gb
            if lib_item is not None and lib_item.size_on_disk_gb > 0
            else None
        )
        updated_reqs = await self.db.propagate_item_update(
            media_type=req.media_type,
            external_id=req.external_id,
            status=RequestStatus.COMPLETED,
            from_statuses=ACTIVE_POLL_STATUSES,
            arr_id=resolved_arr_id,
            size_gb=updated_size,
            season_mode=None,
            fallback_request_id=req.id,
        )
        legacy_group_key: GroupKey = (
            (req.media_type, req.external_id, None, None)
            if req.external_id > 0
            else (req.media_type, f"arr:{resolved_arr_id or req.id}", None, None)
        )
        for u_req in updated_reqs:
            self._notified_request_ids.add(u_req.id)
            processed_ids.add(u_req.id)
            completed_groups.setdefault(legacy_group_key, []).append(
                (u_req, lib_item, None)
            )
        return len(updated_reqs)

    async def poll_once(self) -> int:
        """Inspect active requests against Radarr/Sonarr and notify on completion.

        Returns the number of requests transitioned to ``COMPLETED``.
        """
        active_requests: list[MediaRequest] = []
        for status in ACTIVE_POLL_STATUSES:
            active_requests.extend(
                await self.db.list_requests(status=status, limit=None)
            )

        if not active_requests:
            return 0

        by_type: dict[str, list[MediaRequest]] = {}
        for req in active_requests:
            by_type.setdefault(req.media_type, []).append(req)

        completed_count = 0
        processed_ids: set[int] = set()
        for media_type, requests in by_type.items():
            if self.config.service_config(media_type) is None:
                continue
            snapshot = await self._fetch_service_snapshot(media_type)
            if snapshot is None:
                continue

            completed_groups: dict[GroupKey, list[NotificationEntry]] = {}
            first_ep_groups: dict[GroupKey, list[NotificationEntry]] = {}

            for req in requests:
                if req.id in self._notified_request_ids or req.id in processed_ids:
                    continue

                lib_item = (
                    snapshot.by_arr_id.get(req.arr_id)
                    if req.arr_id is not None
                    else snapshot.by_ext_id.get(req.external_id)
                )
                resolved_arr_id = req.arr_id or (lib_item.arr_id if lib_item else None)

                if media_type == "tv" and req.season_mode is not None:
                    completed_count += await self._process_season_request(
                        req,
                        snapshot=snapshot,
                        lib_item=lib_item,
                        resolved_arr_id=resolved_arr_id,
                        processed_ids=processed_ids,
                        first_ep_groups=first_ep_groups,
                    )
                else:
                    completed_count += await self._process_standard_request(
                        req,
                        snapshot=snapshot,
                        lib_item=lib_item,
                        resolved_arr_id=resolved_arr_id,
                        processed_ids=processed_ids,
                        completed_groups=completed_groups,
                    )

            await send_first_episode_notifications(
                bot=self.bot,
                config=self.config,
                arr=self.arr,
                log=self._log,
                groups=first_ep_groups,
            )
            await send_completion_notifications(
                bot=self.bot,
                config=self.config,
                arr=self.arr,
                log=self._log,
                groups=completed_groups,
            )

        return completed_count
