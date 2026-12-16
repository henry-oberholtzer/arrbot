"""URL parsing, field extraction, and payload normalization helpers for *arr APIs."""

from __future__ import annotations

import re
from typing import Any, Protocol
from urllib.parse import urlparse

from arrbot.arr_service.models import (
    _BYTES_PER_GB,
    _COMPLETED_QUEUE_STATES,
    HistoryItem,
    LibraryItem,
    MediaSearchResult,
    QueueItem,
    SeasonInfo,
)
from arrbot.config import ArrServiceConfig


def parse_arr_url(url: str) -> tuple[str, int, bool, str]:
    """Parse an http(s) base URL into ``(host, port, tls, base_path)`` for pyarr."""
    parsed = urlparse(url.strip())
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError(f"Invalid *arr URL: {url!r}")
    tls = parsed.scheme == "https"
    port = parsed.port if parsed.port is not None else (443 if tls else 80)
    stripped_path = parsed.path.strip("/")
    base_path = f"/{stripped_path}" if stripped_path else ""
    return parsed.hostname, port, tls, base_path


def _bytes_to_gb(num_bytes: Any) -> float:
    if (
        not isinstance(num_bytes, (int, float))
        or isinstance(num_bytes, bool)
        or num_bytes <= 0
    ):
        return 0.0
    return round(float(num_bytes) / _BYTES_PER_GB, 2)


def is_http_url(value: Any) -> bool:
    """Return True if value is a non-empty http:// or https:// URL string."""
    return isinstance(value, str) and value.startswith(("http://", "https://"))


def build_external_media_url(media_type: str, external_id: int | None) -> str | None:
    """Return the TMDB (movie) or TheTVDB (TV series) URL for a valid external ID."""
    if external_id is None or isinstance(external_id, bool) or external_id <= 0:
        return None
    if media_type == "movie":
        return f"https://www.themoviedb.org/movie/{external_id}"
    if media_type == "tv":
        return f"https://www.thetvdb.com/dereferrer/series/{external_id}"
    return None


def _extract_poster_url(item: dict[str, Any]) -> str | None:
    remote_poster = item.get("remotePoster")
    if is_http_url(remote_poster):
        return remote_poster

    fallback: str | None = (
        remote_poster if isinstance(remote_poster, str) and remote_poster else None
    )
    images = item.get("images")
    if isinstance(images, list):
        for img in images:
            if not isinstance(img, dict) or img.get("coverType") != "poster":
                continue
            for key in ("remoteUrl", "url"):
                url = img.get(key)
                if is_http_url(url):
                    return url
                if fallback is None and isinstance(url, str) and url:
                    fallback = url
    return fallback


def _extract_external_id(media_type: str, item: dict[str, Any]) -> int:
    key = "tmdbId" if media_type == "movie" else "tvdbId"
    value = item.get(key)
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return 0


def _extract_size_bytes(media_type: str, item: dict[str, Any]) -> float:
    if media_type == "movie":
        return float(item.get("sizeOnDisk") or 0)
    stats = item.get("statistics")
    if isinstance(stats, dict) and stats.get("sizeOnDisk"):
        return float(stats["sizeOnDisk"])
    return float(item.get("sizeOnDisk") or 0)


def _extract_has_file(media_type: str, item: dict[str, Any]) -> bool:
    if media_type == "movie":
        return bool(item.get("hasFile", False))
    stats = item.get("statistics")
    if isinstance(stats, dict):
        return int(stats.get("episodeFileCount") or 0) > 0
    return int(item.get("episodeFileCount") or 0) > 0


def _extract_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    return None


def _extract_seasons(media_type: str, item: dict[str, Any]) -> tuple[SeasonInfo, ...]:
    if media_type != "tv":
        return ()
    raw_seasons = item.get("seasons")
    if not isinstance(raw_seasons, list):
        return ()
    parsed: list[SeasonInfo] = []
    for raw in raw_seasons:
        if not isinstance(raw, dict):
            continue
        season_num = _extract_int(raw.get("seasonNumber"))
        if season_num is None or season_num < 0:
            continue
        stats = raw.get("statistics")
        stats_dict = stats if isinstance(stats, dict) else {}
        ep_count = _extract_int(stats_dict.get("episodeCount")) or 0
        ep_file_count = _extract_int(stats_dict.get("episodeFileCount")) or 0
        total_ep_count = _extract_int(stats_dict.get("totalEpisodeCount")) or ep_count
        parsed.append(
            SeasonInfo(
                season_number=season_num,
                monitored=bool(raw.get("monitored", False)),
                episode_count=max(0, ep_count),
                episode_file_count=max(0, ep_file_count),
                total_episode_count=max(0, total_ep_count),
                size_on_disk_gb=_bytes_to_gb(stats_dict.get("sizeOnDisk") or 0),
            )
        )
    parsed.sort(key=lambda s: s.season_number)
    return tuple(parsed)


def _extract_series_status(media_type: str, item: dict[str, Any]) -> str | None:
    if media_type != "tv":
        return None
    status = item.get("status")
    if isinstance(status, str) and status.strip():
        return status.strip().lower()
    return None


def _normalize_search_result(media_type: str, raw: dict[str, Any]) -> MediaSearchResult:
    arr_id = raw.get("id")
    has_arr_id = isinstance(arr_id, int) and not isinstance(arr_id, bool) and arr_id > 0
    year = raw.get("year")
    resolved_year = (
        year
        if isinstance(year, int) and not isinstance(year, bool) and year > 0
        else None
    )
    overview = str(raw.get("overview") or "").strip()

    return MediaSearchResult(
        media_type=media_type,
        external_id=_extract_external_id(media_type, raw),
        title=str(raw.get("title") or "Unknown"),
        year=resolved_year,
        overview=overview,
        poster_url=_extract_poster_url(raw),
        estimated_size_gb=_bytes_to_gb(_extract_size_bytes(media_type, raw)),
        in_library=has_arr_id,
        arr_id=arr_id if has_arr_id else None,
        raw=raw,
        seasons=_extract_seasons(media_type, raw),
        series_status=_extract_series_status(media_type, raw),
    )


def _extract_tag_ids(payload: dict[str, Any]) -> list[int]:
    return [
        t
        for t in (payload.get("tags") or [])
        if isinstance(t, int) and not isinstance(t, bool)
    ]


def _normalize_library_item(media_type: str, raw: dict[str, Any]) -> LibraryItem:
    year = raw.get("year")
    resolved_year = (
        year
        if isinstance(year, int) and not isinstance(year, bool) and year > 0
        else None
    )
    monitor_new = raw.get("monitorNewItems")
    return LibraryItem(
        media_type=media_type,
        arr_id=int(raw["id"]),
        external_id=_extract_external_id(media_type, raw),
        title=str(raw.get("title") or "Unknown"),
        year=resolved_year,
        size_on_disk_gb=_bytes_to_gb(_extract_size_bytes(media_type, raw)),
        monitored=bool(raw.get("monitored", False)),
        has_file=_extract_has_file(media_type, raw),
        poster_url=_extract_poster_url(raw),
        overview=str(raw.get("overview") or "").strip(),
        seasons=_extract_seasons(media_type, raw),
        series_status=_extract_series_status(media_type, raw),
        monitor_new_items=(
            monitor_new.strip().lower()
            if isinstance(monitor_new, str) and monitor_new.strip()
            else None
        ),
        tags=tuple(_extract_tag_ids(raw)),
    )


def _normalize_queue_item(media_type: str, raw: dict[str, Any]) -> QueueItem:
    nested_key = "movie" if media_type == "movie" else "series"
    arr_id_key = "movieId" if media_type == "movie" else "seriesId"
    nested = raw.get(nested_key) if isinstance(raw.get(nested_key), dict) else {}

    arr_id = raw.get(arr_id_key)
    if arr_id is None and isinstance(nested, dict):
        arr_id = nested.get("id")

    external_id: int | None = None
    if isinstance(nested, dict):
        ext = _extract_external_id(media_type, nested)
        if ext > 0:
            external_id = ext

    season_number: int | None = None
    if media_type == "tv":
        ep = raw.get("episode")
        if isinstance(ep, dict):
            season_number = _extract_int(ep.get("seasonNumber"))
        if season_number is None:
            season_number = _extract_int(raw.get("seasonNumber"))

    size_bytes = float(raw.get("size") or 0)
    sizeleft_bytes = float(raw.get("sizeleft") or 0)
    if size_bytes > 0:
        progress = max(
            0.0, min(100.0, round((1.0 - sizeleft_bytes / size_bytes) * 100.0, 1))
        )
    else:
        progress = 0.0

    title = raw.get("title")
    if (not title) and isinstance(nested, dict):
        title = nested.get("title")

    return QueueItem(
        media_type=media_type,
        queue_id=int(raw["id"]),
        arr_id=_extract_int(arr_id),
        external_id=external_id,
        title=str(title or "Unknown"),
        status=str(raw.get("status") or "unknown").lower(),
        tracked_download_status=(
            str(raw["trackedDownloadStatus"]).lower()
            if raw.get("trackedDownloadStatus") is not None
            else None
        ),
        tracked_download_state=(
            str(raw["trackedDownloadState"]).lower()
            if raw.get("trackedDownloadState") is not None
            else None
        ),
        size_gb=_bytes_to_gb(size_bytes),
        sizeleft_gb=_bytes_to_gb(sizeleft_bytes),
        progress_percent=progress,
        timeleft=str(raw["timeleft"]) if raw.get("timeleft") else None,
        season_number=season_number,
    )


_SEASON_PACK_TITLE_RE = re.compile(
    r"(?:^|[.\s_-])(?:S(\d{1,2})(?![.\s_-]?E\d)|Season[.\s_-]*(\d{1,2}))(?:$|[.\s_-])",
    re.IGNORECASE,
)


def _extract_non_empty_str(value: Any) -> str | None:
    if isinstance(value, str):
        stripped = value.strip()
        if stripped:
            return stripped
    return None


def _normalize_history_item(media_type: str, raw: dict[str, Any]) -> HistoryItem:
    nested_key = "movie" if media_type == "movie" else "series"
    arr_id_key = "movieId" if media_type == "movie" else "seriesId"
    nested = raw.get(nested_key) if isinstance(raw.get(nested_key), dict) else {}
    data = raw.get("data") if isinstance(raw.get("data"), dict) else {}

    raw_release_type = _extract_non_empty_str(data.get("releaseType"))
    release_type = raw_release_type.lower() if raw_release_type else None
    download_id = _extract_non_empty_str(
        raw.get("downloadId")
    ) or _extract_non_empty_str(data.get("downloadId"))
    source_title = _extract_non_empty_str(raw.get("sourceTitle"))

    season_number: int | None = None
    if media_type == "tv":
        ep = raw.get("episode")
        if isinstance(ep, dict):
            season_number = _extract_int(ep.get("seasonNumber"))
        if season_number is None and data:
            raw_sn = data.get("seasonNumber")
            if isinstance(raw_sn, str) and raw_sn.isdigit():
                season_number = int(raw_sn)
            else:
                season_number = _extract_int(raw_sn)
        if season_number is None and release_type == "seasonpack" and source_title:
            match = _SEASON_PACK_TITLE_RE.search(source_title)
            if match:
                sn_str = match.group(1) or match.group(2)
                if sn_str is not None:
                    season_number = int(sn_str)

    title = (nested.get("title") if isinstance(nested, dict) else None) or source_title
    arr_id = raw.get(arr_id_key)
    return HistoryItem(
        media_type=media_type,
        history_id=int(raw["id"]),
        arr_id=_extract_int(arr_id),
        title=str(title or "Unknown"),
        event_type=str(raw.get("eventType") or "unknown"),
        date=str(raw["date"]) if raw.get("date") else None,
        season_number=season_number,
        release_type=release_type,
        download_id=download_id,
        source_title=source_title,
    )


def _is_incomplete_queue_item(item: QueueItem) -> bool:
    state = (item.tracked_download_state or "").lower()
    return item.status != "completed" and state not in _COMPLETED_QUEUE_STATES


def _validate_media_type(media_type: str) -> str:
    normalized = media_type.strip().lower()
    if normalized not in {"movie", "tv"}:
        raise ValueError(f"media_type must be 'movie' or 'tv', got {media_type!r}.")
    return normalized


class _ArrClientFactory[T](Protocol):
    """Callable protocol matching AsyncRadarr / AsyncSonarr constructor parameters."""

    def __call__(
        self,
        *,
        host: str,
        api_key: str,
        port: int,
        tls: bool,
        base_path: str,
        request_timeout: int | None,
    ) -> T: ...


def _build_client[T](client_cls: _ArrClientFactory[T], cfg: ArrServiceConfig) -> T:
    host, port, tls, base_path = parse_arr_url(cfg.url)
    return client_cls(
        host=host,
        api_key=cfg.api_key,
        port=port,
        tls=tls,
        base_path=base_path,
        request_timeout=int(cfg.timeout_seconds),
    )
