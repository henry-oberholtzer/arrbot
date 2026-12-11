"""Background polling task for tracking download completion and notifying users."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

import discord
from discord.ext import tasks

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    HistoryItem,
    LibraryItem,
    QueueItem,
    is_http_url,
)
from arrbot.config import AppConfig
from arrbot.db import Database, MediaRequest, RequestStatus
from arrbot.discord_notify import notify_users
from arrbot.logger import get_logger, log_api_error
from arrbot.views import build_completion_embed

if TYPE_CHECKING:
    from discord.ext import commands


_ACTIVE_POLL_STATUSES = (
    RequestStatus.APPROVED,
    RequestStatus.PENDING,
    RequestStatus.DOWNLOADING,
)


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

        @tasks.loop(seconds=float(config.polling.interval_seconds))
        async def _poll_loop() -> None:
            await self.poll_once()

        @_poll_loop.error
        async def _on_poll_error(error: BaseException) -> None:
            log_api_error(
                service="poller",
                operation="poll_loop",
                error=str(error),
            )

        self.loop = _poll_loop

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

    async def _fetch_service_snapshot(
        self, media_type: str
    ) -> tuple[list[QueueItem], dict[int, LibraryItem], dict[int, LibraryItem], set[int]] | None:
        """Fetch queue, library maps, and imported history IDs for one service."""
        service_name = "radarr" if media_type == "movie" else "sonarr"
        try:
            queue_items = await self.arr.get_queue(media_type, include_completed=False)
            library_items = await self.arr.list_library(media_type)
            history_items = await self.arr.get_history(
                media_type, event_type="downloadFolderImported"
            )
        except ArrServiceError as exc:
            log_api_error(
                service=service_name,
                operation="poll_snapshot",
                error=exc,
            )
            return None
        except Exception as exc:
            log_api_error(
                service=service_name,
                operation="poll_snapshot",
                error=exc,
                exc_info=True,
            )
            return None

        by_arr_id: dict[int, LibraryItem] = {item.arr_id: item for item in library_items}
        by_ext_id: dict[int, LibraryItem] = {
            item.external_id: item for item in library_items if item.external_id > 0
        }
        imported_arr_ids: set[int] = {
            h.arr_id for h in history_items if h.arr_id is not None
        }
        return queue_items, by_arr_id, by_ext_id, imported_arr_ids

    @staticmethod
    def _is_in_queue(req: MediaRequest, queue_items: list[QueueItem]) -> bool:
        for item in queue_items:
            if req.arr_id is not None and item.arr_id == req.arr_id:
                return True
            if item.external_id is not None and item.external_id == req.external_id:
                return True
        return False

    async def _resolve_media_metadata(
        self,
        group: Sequence[tuple[MediaRequest, LibraryItem | None]],
        primary_req: MediaRequest,
    ) -> tuple[str | None, str | None]:
        """Resolve an http(s) poster URL and overview description for a completed group."""
        poster_url: str | None = None
        overview: str | None = None
        for req_item, lib_item in group:
            if poster_url is None:
                if is_http_url(req_item.poster_url):
                    poster_url = req_item.poster_url
                elif lib_item is not None and is_http_url(lib_item.poster_url):
                    poster_url = lib_item.poster_url
            if overview is None and lib_item is not None and lib_item.overview.strip():
                overview = lib_item.overview.strip()

        if (poster_url is None or overview is None) and hasattr(self.arr, "search"):
            try:
                results = await self.arr.search(
                    primary_req.media_type, primary_req.title, limit=10
                )
            except (ArrServiceError, Exception):
                results = []
            for res in results:
                if res.external_id != primary_req.external_id:
                    continue
                if poster_url is None and is_http_url(res.poster_url):
                    poster_url = res.poster_url
                if overview is None and isinstance(res.overview, str) and res.overview.strip():
                    overview = res.overview.strip()
                if poster_url is not None and overview is not None:
                    break

        return poster_url, overview

    async def poll_once(self) -> int:
        """Inspect active requests against Radarr/Sonarr and notify on completion.

        Returns the number of requests transitioned to ``COMPLETED``.
        """
        active_requests: list[MediaRequest] = []
        for status in _ACTIVE_POLL_STATUSES:
            active_requests.extend(await self.db.list_requests(status=status, limit=200))

        if not active_requests:
            return 0

        by_type: dict[str, list[MediaRequest]] = {}
        for req in active_requests:
            by_type.setdefault(req.media_type, []).append(req)

        completed_count = 0
        for media_type, requests in by_type.items():
            snapshot = await self._fetch_service_snapshot(media_type)
            if snapshot is None:
                continue
            queue_items, by_arr_id, by_ext_id, imported_arr_ids = snapshot

            completed_groups: dict[
                tuple[str, int | str],
                list[tuple[MediaRequest, LibraryItem | None]],
            ] = {}

            for req in requests:
                if req.id in self._notified_request_ids:
                    continue

                lib_item = (
                    by_arr_id.get(req.arr_id)
                    if req.arr_id is not None
                    else by_ext_id.get(req.external_id)
                )
                resolved_arr_id = req.arr_id or (lib_item.arr_id if lib_item else None)

                if self._is_in_queue(req, queue_items):
                    if req.status != RequestStatus.DOWNLOADING:
                        await self.db.update_request_status(
                            req.id,
                            RequestStatus.DOWNLOADING,
                            arr_id=resolved_arr_id,
                        )
                    continue

                is_imported = (
                    resolved_arr_id is not None and resolved_arr_id in imported_arr_ids
                )
                has_file = lib_item is not None and lib_item.has_file
                if not (has_file or is_imported):
                    continue

                updated_size = (
                    lib_item.size_on_disk_gb
                    if lib_item is not None and lib_item.size_on_disk_gb > 0 and req.size_gb == 0
                    else None
                )
                updated_req = await self.db.update_request_status(
                    req.id,
                    RequestStatus.COMPLETED,
                    arr_id=resolved_arr_id,
                    size_gb=updated_size,
                )
                self._notified_request_ids.add(req.id)
                completed_count += 1

                group_key: tuple[str, int | str] = (
                    (media_type, req.external_id)
                    if req.external_id > 0
                    else (media_type, f"arr:{resolved_arr_id or req.id}")
                )
                completed_groups.setdefault(group_key, []).append(
                    (updated_req or req, lib_item)
                )

            for group in completed_groups.values():
                group.sort(key=lambda entry: (entry[0].created_at, entry[0].id))
                primary_req, primary_lib = group[0]
                resolved_lib = next(
                    (lib for _, lib in group if lib is not None),
                    primary_lib,
                )
                resolved_external_id = (
                    primary_req.external_id
                    if primary_req.external_id > 0
                    else (
                        resolved_lib.external_id
                        if resolved_lib is not None and resolved_lib.external_id > 0
                        else None
                    )
                )
                poster_url, overview = await self._resolve_media_metadata(
                    group, primary_req
                )

                media_label = "movie" if primary_req.media_type == "movie" else "TV series"
                message = (
                    f"The {media_label} **{primary_req.title}** has finished downloading!"
                )
                request_ids = [r.id for r, _ in group]
                user_ids = [r.user_id for r, _ in group]
                embed = build_completion_embed(
                    title=primary_req.title,
                    media_type=primary_req.media_type,
                    external_id=resolved_external_id,
                    year=resolved_lib.year if resolved_lib is not None else None,
                    description=overview,
                    poster_url=poster_url,
                    completed_at=primary_req.updated_at,
                )
                await notify_users(
                    self.bot,
                    self.config,
                    user_ids,
                    message,
                    embed=embed,
                    prefer_channel=True,
                )
                self._log.info(
                    "Completed request_ids=%s user_ids=%s media_type=%s title=%r",
                    request_ids,
                    list(dict.fromkeys(user_ids)),
                    primary_req.media_type,
                    primary_req.title,
                )

        return completed_count
