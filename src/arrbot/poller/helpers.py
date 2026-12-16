"""Pure matching, season-resolution, and metadata enrichment helpers for polling."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime

from arrbot.arr_service import (
    ArrService,
    HistoryItem,
    LibraryItem,
    QueueItem,
    is_http_url,
)
from arrbot.db import MediaRequest, RequestStatus

ACTIVE_POLL_STATUSES = (
    RequestStatus.APPROVED,
    RequestStatus.PENDING,
    RequestStatus.DOWNLOADING,
)


@dataclass(frozen=True, slots=True)
class ServiceSnapshot:
    """Point-in-time Radarr or Sonarr queue, library, and imported-history state."""

    queue_items: list[QueueItem]
    by_arr_id: dict[int, LibraryItem]
    by_ext_id: dict[int, LibraryItem]
    imported_arr_ids: set[int]
    history_items: list[HistoryItem]


def parse_history_dt(raw: str | None) -> datetime | None:
    """Parse an ISO-8601 history timestamp string into a UTC datetime."""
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


def is_in_queue(
    req: MediaRequest,
    queue_items: list[QueueItem],
    *,
    target_season: int | None = None,
) -> bool:
    """Return True if an active queue entry matches the request (and optional season)."""
    season_filter = req.season_number if req.season_mode == "season" else target_season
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


def resolve_future_season(
    req: MediaRequest,
    *,
    resolved_arr_id: int | None,
    lib_item: LibraryItem | None,
    queue_items: list[QueueItem],
    history_items: list[HistoryItem],
) -> int | None:
    """Determine the next post-baseline season number for a future-season request."""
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
                h.event_type == "downloadFolderImported"
                and h.arr_id == resolved_arr_id
                and h.season_number is not None
                and h.season_number >= 1
                and (baseline is None or h.season_number > baseline)
            ):
                h_dt = parse_history_dt(h.date)
                if h_dt is None or h_dt >= req.created_at:
                    candidates.append(h.season_number)

    return min(candidates) if candidates else None


def has_imported_season_history(
    req: MediaRequest,
    *,
    resolved_arr_id: int | None,
    target_season: int,
    history_items: list[HistoryItem],
) -> bool:
    """Return True if an imported history event exists for the target season after request creation."""
    if resolved_arr_id is None:
        return False
    for h in history_items:
        if (
            h.event_type == "downloadFolderImported"
            and h.arr_id == resolved_arr_id
            and h.season_number == target_season
        ):
            h_dt = parse_history_dt(h.date)
            if h_dt is None or h_dt >= req.created_at:
                return True
    return False


def has_season_pack_history(
    req: MediaRequest,
    *,
    resolved_arr_id: int | None,
    target_season: int,
    history_items: list[HistoryItem],
) -> bool:
    """Return True if a non-failed SeasonPack grab/import exists for ``target_season``."""
    if resolved_arr_id is None:
        return False
    failed_download_ids = {
        h.download_id
        for h in history_items
        if h.arr_id == resolved_arr_id
        and h.event_type == "downloadFailed"
        and h.download_id
    }
    pack_download_ids = {
        h.download_id
        for h in history_items
        if h.arr_id == resolved_arr_id
        and (h.release_type or "").lower() == "seasonpack"
        and h.download_id
        and h.download_id not in failed_download_ids
        and ((h_dt := parse_history_dt(h.date)) is None or h_dt >= req.created_at)
    }
    for h in history_items:
        if h.arr_id != resolved_arr_id or h.season_number != target_season:
            continue
        if h.download_id and h.download_id in failed_download_ids:
            continue
        h_dt = parse_history_dt(h.date)
        if h_dt is not None and h_dt < req.created_at:
            continue
        if (h.release_type or "").lower() == "seasonpack":
            return True
        if (
            h.event_type == "downloadFolderImported"
            and h.download_id
            and h.download_id in pack_download_ids
        ):
            return True
    return False


async def resolve_media_metadata(
    arr: ArrService,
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

    if (poster_url is None or overview is None) and hasattr(arr, "search"):
        try:
            results = await arr.search(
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
