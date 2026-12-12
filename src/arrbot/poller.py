"""Background polling task for tracking download completion and notifying users."""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from discord.ext import tasks

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    HistoryItem,
    LibraryItem,
    QueueItem,
    format_season_label,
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
    ) -> (
        tuple[
            list[QueueItem],
            dict[int, LibraryItem],
            dict[int, LibraryItem],
            set[int],
            list[HistoryItem],
        ]
        | None
    ):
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
            h.arr_id for h in history_items if h.arr_id is not None
        }
        return queue_items, by_arr_id, by_ext_id, imported_arr_ids, history_items

    @staticmethod
    def _parse_history_dt(raw: str | None) -> datetime | None:
        if not raw:
            return None
        normalized = raw.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(normalized)
        except ValueError:
            return None
        if dt.tzinfo is None:
            return dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)

    @staticmethod
    def _is_in_queue(
        req: MediaRequest,
        queue_items: list[QueueItem],
        *,
        target_season: int | None = None,
    ) -> bool:
        season_filter = (
            req.season_number if req.season_mode == "season" else target_season
        )
        for item in queue_items:
            matches_media = (req.arr_id is not None and item.arr_id == req.arr_id) or (
                item.external_id is not None and item.external_id == req.external_id
            )
            if not matches_media:
                continue
            if (
                req.media_type == "tv"
                and season_filter is not None
                and item.season_number != season_filter
            ):
                continue
            return True
        return False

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
        if req.tracked_season_number is not None:
            return req.tracked_season_number

        candidates: list[int] = []
        baseline = req.baseline_season_number
        if lib_item is not None:
            for s in lib_item.seasons:
                if (
                    s.season_number >= 1
                    and (baseline is None or s.season_number > baseline)
                    and s.has_any_file
                ):
                    candidates.append(s.season_number)

        for q in queue_items:
            matches_media = (
                resolved_arr_id is not None and q.arr_id == resolved_arr_id
            ) or (q.external_id is not None and q.external_id == req.external_id)
            if (
                matches_media
                and q.season_number is not None
                and q.season_number >= 1
                and (baseline is None or q.season_number > baseline)
            ):
                candidates.append(q.season_number)

        if resolved_arr_id is not None:
            for h in history_items:
                if (
                    h.arr_id == resolved_arr_id
                    and h.season_number is not None
                    and h.season_number >= 1
                    and (baseline is None or h.season_number > baseline)
                ):
                    h_dt = cls._parse_history_dt(h.date)
                    if h_dt is None or h_dt >= req.created_at:
                        candidates.append(h.season_number)

        return min(candidates) if candidates else None

    @classmethod
    def _has_imported_season_history(
        cls,
        req: MediaRequest,
        *,
        resolved_arr_id: int | None,
        target_season: int,
        history_items: list[HistoryItem],
    ) -> bool:
        if resolved_arr_id is None:
            return False
        for h in history_items:
            if h.arr_id == resolved_arr_id and h.season_number == target_season:
                h_dt = cls._parse_history_dt(h.date)
                if h_dt is None or h_dt >= req.created_at:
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
            except Exception:  # noqa: BLE001 — metadata enrichment is best-effort
                results = []
            for res in results:
                if res.external_id != primary_req.external_id:
                    continue
                if poster_url is None and is_http_url(res.poster_url):
                    poster_url = res.poster_url
                if (
                    overview is None
                    and isinstance(res.overview, str)
                    and res.overview.strip()
                ):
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
            active_requests.extend(
                await self.db.list_requests(status=status, limit=200)
            )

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
            queue_items, by_arr_id, by_ext_id, imported_arr_ids, history_items = (
                snapshot
            )

            completed_groups: dict[
                tuple[str, int | str, str | None, int | None],
                list[tuple[MediaRequest, LibraryItem | None, str | None]],
            ] = {}
            first_ep_groups: dict[
                tuple[str, int | str, str | None, int | None],
                list[tuple[MediaRequest, LibraryItem | None, str | None]],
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

                # Season-scoped TV tracking (two-stage: first episode alert, complete on all episodes)
                if media_type == "tv" and req.season_mode is not None:
                    target_season = (
                        self._resolve_future_season(
                            req,
                            resolved_arr_id=resolved_arr_id,
                            lib_item=lib_item,
                            queue_items=queue_items,
                            history_items=history_items,
                        )
                        if req.season_mode == "future"
                        else req.season_number
                    )
                    if target_season is None:
                        continue

                    in_queue = self._is_in_queue(
                        req, queue_items, target_season=target_season
                    )
                    season_info = (
                        lib_item.get_season(target_season)
                        if lib_item is not None
                        else None
                    )
                    season_label = (
                        format_season_label("season", target_season)
                        if req.season_mode == "future"
                        else format_season_label(req.season_mode, req.season_number)
                    )
                    group_key: tuple[str, int | str, str | None, int | None] = (
                        media_type,
                        req.external_id
                        if req.external_id > 0
                        else f"arr:{resolved_arr_id or req.id}",
                        req.season_mode,
                        req.season_number
                        if req.season_mode == "season"
                        else target_season,
                    )

                    if (
                        season_info is not None
                        and season_info.is_completed
                        and not in_queue
                    ):
                        updated_size = (
                            season_info.size_on_disk_gb
                            if season_info.size_on_disk_gb > 0 and req.size_gb == 0
                            else None
                        )
                        updated_req = await self.db.update_request_status(
                            req.id,
                            RequestStatus.COMPLETED,
                            arr_id=resolved_arr_id,
                            size_gb=updated_size,
                            first_episode_notified=True,
                            tracked_season_number=(
                                target_season if req.season_mode == "future" else None
                            ),
                        )
                        self._notified_request_ids.add(req.id)
                        completed_count += 1
                        completed_groups.setdefault(group_key, []).append(
                            (updated_req or req, lib_item, season_label)
                        )
                        continue

                    has_first_ep = (
                        season_info is not None and season_info.has_any_file
                    ) or self._has_imported_season_history(
                        req,
                        resolved_arr_id=resolved_arr_id,
                        target_season=target_season,
                        history_items=history_items,
                    )
                    if has_first_ep and not req.first_episode_notified:
                        next_status = (
                            RequestStatus.DOWNLOADING
                            if (in_queue or req.status == RequestStatus.APPROVED)
                            else req.status
                        )
                        updated_req = await self.db.update_request_status(
                            req.id,
                            next_status,
                            arr_id=resolved_arr_id,
                            first_episode_notified=True,
                            tracked_season_number=(
                                target_season if req.season_mode == "future" else None
                            ),
                        )
                        first_ep_groups.setdefault(group_key, []).append(
                            (updated_req or req, lib_item, season_label)
                        )
                        continue

                    if in_queue and (
                        req.status != RequestStatus.DOWNLOADING
                        or (
                            req.season_mode == "future"
                            and req.tracked_season_number != target_season
                        )
                    ):
                        await self.db.update_request_status(
                            req.id,
                            RequestStatus.DOWNLOADING,
                            arr_id=resolved_arr_id,
                            tracked_season_number=(
                                target_season if req.season_mode == "future" else None
                            ),
                        )
                    continue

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
                    if lib_item is not None
                    and lib_item.size_on_disk_gb > 0
                    and req.size_gb == 0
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

                legacy_group_key: tuple[str, int | str, str | None, int | None] = (
                    (media_type, req.external_id, None, None)
                    if req.external_id > 0
                    else (media_type, f"arr:{resolved_arr_id or req.id}", None, None)
                )
                completed_groups.setdefault(legacy_group_key, []).append(
                    (updated_req or req, lib_item, None)
                )

            for group in first_ep_groups.values():
                group.sort(key=lambda entry: (entry[0].created_at, entry[0].id))
                primary_req, _, season_label = group[0]
                user_ids = [r.user_id for r, _, _ in group]
                season_part = f" ({season_label})" if season_label else ""
                message = (
                    f"The first episode of **{primary_req.title}**{season_part} "
                    f"has finished downloading!"
                )
                await notify_users(
                    self.bot,
                    self.config,
                    user_ids,
                    message,
                    prefer_channel=True,
                )
                self._log.info(
                    "First episode downloaded request_ids=%s user_ids=%s title=%r season=%r",
                    [r.id for r, _, _ in group],
                    list(dict.fromkeys(user_ids)),
                    primary_req.title,
                    season_label,
                )

            for group in completed_groups.values():
                group.sort(key=lambda entry: (entry[0].created_at, entry[0].id))
                primary_req, primary_lib, season_label = group[0]
                resolved_lib = next(
                    (lib for _, lib, _ in group if lib is not None),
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
                    [(r, lib) for r, lib, _ in group], primary_req
                )

                media_label = (
                    "movie" if primary_req.media_type == "movie" else "TV series"
                )
                if season_label:
                    message = (
                        f"All episodes of the {media_label} **{primary_req.title}** "
                        f"({season_label}) have finished downloading!"
                    )
                else:
                    message = f"The {media_label} **{primary_req.title}** has finished downloading!"
                request_ids = [r.id for r, _, _ in group]
                user_ids = [r.user_id for r, _, _ in group]
                embed = build_completion_embed(
                    title=primary_req.title,
                    media_type=primary_req.media_type,
                    external_id=resolved_external_id,
                    year=resolved_lib.year if resolved_lib is not None else None,
                    season_label=season_label,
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
                    "Completed request_ids=%s user_ids=%s media_type=%s title=%r season=%r",
                    request_ids,
                    list(dict.fromkeys(user_ids)),
                    primary_req.media_type,
                    primary_req.title,
                    season_label,
                )

        return completed_count
