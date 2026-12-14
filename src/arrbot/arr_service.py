"""Service layer wrapping pyarr AsyncRadarr and AsyncSonarr clients."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from types import TracebackType
from typing import Any, Self
from urllib.parse import urlparse

import httpx
from pyarr import AsyncRadarr, AsyncSonarr
from pyarr.exceptions import PyarrError, PyarrRecordNotFound

from arrbot.config import AppConfig, ArrServiceConfig
from arrbot.logger import log_api_error

_BYTES_PER_GB = 1024**3
_COMPLETED_QUEUE_STATES = frozenset({"imported", "importpending"})


class ArrServiceError(Exception):
    """Raised when a Radarr or Sonarr API call fails."""

    def __init__(self, service: str, operation: str, message: str) -> None:
        self.service = service
        self.operation = operation
        super().__init__(f"{service}.{operation} failed: {message}")


class DuplicateMediaError(ArrServiceError):
    """Raised when attempting to add media already in the library or active queue."""


@dataclass(frozen=True, slots=True)
class SeasonInfo:
    """Normalized Sonarr season metadata and episode statistics."""

    season_number: int
    monitored: bool
    episode_count: int
    episode_file_count: int
    total_episode_count: int
    size_on_disk_gb: float

    @property
    def is_completed(self) -> bool:
        """Return True when all known episodes in this season have files."""
        return (
            self.total_episode_count > 0
            and self.episode_file_count >= self.total_episode_count
        )

    @property
    def has_any_file(self) -> bool:
        """Return True when at least one episode file exists in this season."""
        return self.episode_file_count > 0


@dataclass(frozen=True, slots=True)
class SeasonSelection:
    """User-selected TV season target (a specific season number or future seasons)."""

    season_number: int | None = None
    future_seasons: bool = False

    def __post_init__(self) -> None:
        if self.future_seasons and self.season_number is not None:
            raise ValueError("Cannot set both season_number and future_seasons=True.")
        if not self.future_seasons and self.season_number is None:
            raise ValueError("Provide season_number or set future_seasons=True.")
        if self.season_number is not None and self.season_number < 0:
            raise ValueError("season_number cannot be negative.")

    @property
    def mode(self) -> str:
        """Return persisted mode identifier ('future' or 'season')."""
        return "future" if self.future_seasons else "season"

    @property
    def label(self) -> str:
        """Return human-readable label for Discord UI and notifications."""
        if self.future_seasons:
            return "Future Seasons"
        assert self.season_number is not None
        if self.season_number == 0:
            return "Specials (Season 0)"
        return f"Season {self.season_number}"


def format_season_label(
    season_mode: str | None, season_number: int | None
) -> str | None:
    """Format a persisted season mode/number pair into a human-readable label."""
    if season_mode == "future":
        return "Future Seasons"
    if season_mode == "season" or season_number is not None:
        if season_number is None:
            return None
        if season_number == 0:
            return "Specials (Season 0)"
        return f"Season {season_number}"
    return None


@dataclass(frozen=True, slots=True)
class MediaSearchResult:
    """Normalized movie or TV series search result for Discord display."""

    media_type: str
    external_id: int
    title: str
    year: int | None
    overview: str
    poster_url: str | None
    estimated_size_gb: float
    in_library: bool
    arr_id: int | None
    raw: dict[str, Any]
    seasons: tuple[SeasonInfo, ...] = ()
    series_status: str | None = None


@dataclass(frozen=True, slots=True)
class LibraryItem:
    """Normalized movie or series present in Radarr or Sonarr."""

    media_type: str
    arr_id: int
    external_id: int
    title: str
    year: int | None
    size_on_disk_gb: float
    monitored: bool
    has_file: bool
    poster_url: str | None = None
    overview: str = ""
    seasons: tuple[SeasonInfo, ...] = ()
    series_status: str | None = None
    monitor_new_items: str | None = None
    tags: tuple[int, ...] = ()

    def get_season(self, season_number: int) -> SeasonInfo | None:
        """Return season metadata matching ``season_number``, if present."""
        for season in self.seasons:
            if season.season_number == season_number:
                return season
        return None

    @property
    def deletable_seasons(self) -> tuple[SeasonInfo, ...]:
        """Return TV seasons with at least one downloaded episode file."""
        if self.media_type != "tv":
            return ()
        return tuple(season for season in self.seasons if season.has_any_file)


def is_deletable_library_item(item: LibraryItem) -> bool:
    """Return True when a library movie or TV series has downloaded content to delete."""
    if not item.has_file:
        return False
    if item.media_type == "tv" and item.seasons:
        return bool(item.deletable_seasons)
    return True


@dataclass(frozen=True, slots=True)
class QueueItem:
    """Normalized active download queue item from Radarr or Sonarr."""

    media_type: str
    queue_id: int
    arr_id: int | None
    external_id: int | None
    title: str
    status: str
    tracked_download_status: str | None
    tracked_download_state: str | None
    size_gb: float
    sizeleft_gb: float
    progress_percent: float
    timeleft: str | None
    season_number: int | None = None


@dataclass(frozen=True, slots=True)
class HistoryItem:
    """Normalized history event from Radarr or Sonarr."""

    media_type: str
    history_id: int
    arr_id: int | None
    title: str
    event_type: str
    date: str | None
    season_number: int | None = None


@dataclass(frozen=True, slots=True)
class DuplicateCheckResult:
    """Outcome of checking whether media already exists in library or queue."""

    library_item: LibraryItem | None = None
    queue_item: QueueItem | None = None

    @property
    def is_duplicate(self) -> bool:
        return self.library_item is not None or self.queue_item is not None


@dataclass(frozen=True, slots=True)
class StatusOverview:
    """Combined incomplete queue items and completed library items."""

    incomplete: list[QueueItem]
    completed: list[LibraryItem]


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
            str(monitor_new).strip().lower()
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
        arr_id=int(arr_id) if isinstance(arr_id, int) else None,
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


def _normalize_history_item(media_type: str, raw: dict[str, Any]) -> HistoryItem:
    nested_key = "movie" if media_type == "movie" else "series"
    arr_id_key = "movieId" if media_type == "movie" else "seriesId"
    nested = raw.get(nested_key) if isinstance(raw.get(nested_key), dict) else {}

    season_number: int | None = None
    if media_type == "tv":
        ep = raw.get("episode")
        if isinstance(ep, dict):
            season_number = _extract_int(ep.get("seasonNumber"))
        if season_number is None and isinstance(raw.get("data"), dict):
            raw_sn = raw["data"].get("seasonNumber")
            if isinstance(raw_sn, str) and raw_sn.isdigit():
                season_number = int(raw_sn)
            else:
                season_number = _extract_int(raw_sn)

    title = (nested.get("title") if isinstance(nested, dict) else None) or raw.get(
        "sourceTitle"
    )
    arr_id = raw.get(arr_id_key)
    return HistoryItem(
        media_type=media_type,
        history_id=int(raw["id"]),
        arr_id=int(arr_id) if isinstance(arr_id, int) else None,
        title=str(title or "Unknown"),
        event_type=str(raw.get("eventType") or "unknown"),
        date=str(raw["date"]) if raw.get("date") else None,
        season_number=season_number,
    )


def _is_incomplete_queue_item(item: QueueItem) -> bool:
    state = (item.tracked_download_state or "").lower()
    return item.status != "completed" and state not in _COMPLETED_QUEUE_STATES


def _validate_media_type(media_type: str) -> str:
    normalized = media_type.strip().lower()
    if normalized not in {"movie", "tv"}:
        raise ValueError(f"media_type must be 'movie' or 'tv', got {media_type!r}.")
    return normalized


def _build_client[T](client_cls: type[T], cfg: ArrServiceConfig) -> T:
    host, port, tls, base_path = parse_arr_url(cfg.url)
    return client_cls(  # type: ignore[call-arg]
        host=host,
        api_key=cfg.api_key,
        port=port,
        tls=tls,
        base_path=base_path,
        request_timeout=int(cfg.timeout_seconds),
    )


class ArrService:
    """Unified async service wrapping Radarr and Sonarr pyarr clients."""

    def __init__(
        self,
        config: AppConfig,
        *,
        radarr_client: Any | None = None,
        sonarr_client: Any | None = None,
    ) -> None:
        self._config = config
        self._radarr = radarr_client or _build_client(AsyncRadarr, config.radarr)
        self._sonarr = sonarr_client or _build_client(AsyncSonarr, config.sonarr)

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close underlying async HTTP sessions if supported by the clients."""
        for client in (self._radarr, self._sonarr):
            if hasattr(client, "__aexit__"):
                await client.__aexit__(None, None, None)

    def _service_meta(self, media_type: str) -> tuple[str, Any, ArrServiceConfig]:
        normalized = _validate_media_type(media_type)
        if normalized == "movie":
            return "radarr", self._radarr, self._config.radarr
        return "sonarr", self._sonarr, self._config.sonarr

    def _target_media_types(self, media_type: str | None) -> tuple[str, ...]:
        if media_type is None:
            return ("movie", "tv")
        return (_validate_media_type(media_type),)

    async def _call[T](
        self,
        service: str,
        operation: str,
        coro_factory: Callable[[], Awaitable[T]],
    ) -> T:
        try:
            return await coro_factory()
        except ArrServiceError:
            raise
        except (PyarrError, httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            log_api_error(service=service, operation=operation, error=exc)
            raise ArrServiceError(service, operation, str(exc)) from exc

    async def search(
        self, media_type: str, query: str, *, limit: int = 10
    ) -> list[MediaSearchResult]:
        """Search Radarr or Sonarr by title and return normalized results."""
        if not query.strip():
            raise ValueError("Search query cannot be empty.")
        if limit <= 0:
            raise ValueError("limit must be positive.")

        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        resource = client.movie if normalized == "movie" else client.series
        raw_items = await self._call(
            service, "lookup", lambda: resource.lookup(term=query.strip())
        )
        return [
            _normalize_search_result(normalized, item)
            for item in raw_items[:limit]
            if isinstance(item, dict)
        ]

    async def list_library(self, media_type: str) -> list[LibraryItem]:
        """Return all movies in Radarr or series in Sonarr."""
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        resource = client.movie if normalized == "movie" else client.series
        raw_items = await self._call(service, "list_library", lambda: resource.get())
        if isinstance(raw_items, dict):
            raw_items = [raw_items]
        return [
            _normalize_library_item(normalized, item)
            for item in raw_items
            if isinstance(item, dict)
        ]

    async def find_in_library(
        self, media_type: str, external_id: int
    ) -> LibraryItem | None:
        """Look up an item already in Radarr (TMDB ID) or Sonarr (TVDB ID)."""
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)

        async def _lookup() -> Any:
            try:
                if normalized == "movie":
                    return await client.movie.get(tmdb_id=external_id)
                return await client.series.get(item_id=external_id, tvdb=True)
            except PyarrRecordNotFound:
                return []

        raw = await self._call(service, "find_in_library", _lookup)
        if isinstance(raw, dict):
            return _normalize_library_item(normalized, raw) if raw.get("id") else None
        if isinstance(raw, list) and raw:
            first = raw[0]
            if isinstance(first, dict) and first.get("id"):
                return _normalize_library_item(normalized, first)
        return None

    async def get_queue(
        self, media_type: str | None = None, *, include_completed: bool = False
    ) -> list[QueueItem]:
        """Query Radarr and/or Sonarr download queues."""
        results: list[QueueItem] = []
        for mtype in self._target_media_types(media_type):
            service, client, _ = self._service_meta(mtype)
            page = 1
            page_size = 100
            extra_params = (
                {"includeMovie": True}
                if mtype == "movie"
                else {"includeSeries": True, "includeEpisode": True}
            )
            while True:
                payload = await self._call(
                    service,
                    "get_queue",
                    lambda p=page, ep=extra_params, c=client, ps=page_size: c.queue.get(
                        page=p, page_size=ps, **ep
                    ),
                )
                records = payload.get("records") if isinstance(payload, dict) else []
                if not isinstance(records, list):
                    raise ArrServiceError(
                        service, "get_queue", "Queue 'records' is not a list."
                    )
                for record in records:
                    if isinstance(record, dict):
                        item = _normalize_queue_item(mtype, record)
                        if include_completed or _is_incomplete_queue_item(item):
                            results.append(item)

                total_records = (
                    int(payload.get("totalRecords") or len(records))
                    if isinstance(payload, dict)
                    else len(records)
                )
                if not records or page * page_size >= total_records:
                    break
                page += 1
        return results

    async def find_in_queue(
        self,
        media_type: str,
        *,
        arr_id: int | None = None,
        external_id: int | None = None,
        season_number: int | None = None,
    ) -> QueueItem | None:
        """Find an active queue item matching arr_id or external TMDB/TVDB ID."""
        if arr_id is None and external_id is None:
            raise ValueError("Provide arr_id or external_id to search queue.")
        for item in await self.get_queue(media_type, include_completed=False):
            matches_media = (arr_id is not None and item.arr_id == arr_id) or (
                external_id is not None and item.external_id == external_id
            )
            if not matches_media:
                continue
            if season_number is not None and item.season_number != season_number:
                continue
            return item
        return None

    async def check_duplicate(
        self,
        media_type: str,
        external_id: int,
        *,
        season: SeasonSelection | None = None,
    ) -> DuplicateCheckResult:
        """Check if media is already present in the library or active queue."""
        normalized = _validate_media_type(media_type)
        library_item = await self.find_in_library(normalized, external_id)
        if normalized == "tv" and season is not None:
            if season.future_seasons:
                queue_item = None
            else:
                queue_item = await self.find_in_queue(
                    normalized,
                    arr_id=library_item.arr_id if library_item else None,
                    external_id=external_id,
                    season_number=season.season_number,
                )
        else:
            queue_item = await self.find_in_queue(
                normalized,
                arr_id=library_item.arr_id if library_item else None,
                external_id=external_id,
            )
        return DuplicateCheckResult(library_item=library_item, queue_item=queue_item)

    @staticmethod
    def _prepare_tv_payload_for_season(
        payload: dict[str, Any], season: SeasonSelection
    ) -> None:
        """Configure Sonarr series payload monitoring for a specific season or future seasons."""
        raw_seasons = payload.get("seasons")
        if season.future_seasons:
            if isinstance(raw_seasons, list):
                for entry in raw_seasons:
                    if isinstance(entry, dict):
                        entry["monitored"] = False
            payload["monitorNewItems"] = "all"
            return

        assert season.season_number is not None
        found_target = False
        if isinstance(raw_seasons, list):
            for entry in raw_seasons:
                if isinstance(entry, dict):
                    is_target = entry.get("seasonNumber") == season.season_number
                    entry["monitored"] = is_target
                    if is_target:
                        found_target = True
        if not found_target:
            updated_seasons = list(raw_seasons) if isinstance(raw_seasons, list) else []
            updated_seasons.append(
                {"seasonNumber": season.season_number, "monitored": True}
            )
            payload["seasons"] = updated_seasons
        payload["monitorNewItems"] = "none"

    async def list_tags(self, media_type: str) -> dict[int, str]:
        """Return ``{tag_id: normalized_label}`` configured in Radarr or Sonarr."""
        service, client, _ = self._service_meta(media_type)
        raw_tags = await self._call(service, "list_tags", lambda: client.tag.get())
        tags: dict[int, str] = {}
        if isinstance(raw_tags, list):
            for entry in raw_tags:
                if not isinstance(entry, dict):
                    continue
                tag_id = _extract_int(entry.get("id"))
                label = str(entry.get("label") or "").strip().lower()
                if tag_id is not None and tag_id > 0 and label:
                    tags[tag_id] = label
        return tags

    async def _ensure_tag(self, media_type: str, label: str) -> int:
        """Return the Radarr/Sonarr tag ID for ``label``, creating the tag if needed."""
        service, client, _ = self._service_meta(media_type)
        normalized_label = label.strip().lower()
        if not normalized_label:
            raise ValueError("Tag label cannot be empty.")
        existing_tags = await self.list_tags(media_type)
        for tag_id, existing_label in existing_tags.items():
            if existing_label == normalized_label:
                return tag_id

        created = await self._call(
            service,
            "create_tag",
            lambda: client.tag.create(label=normalized_label),
        )
        created_id = (
            _extract_int(created.get("id")) if isinstance(created, dict) else None
        )
        if created_id is None or created_id <= 0:
            raise ArrServiceError(
                service,
                "create_tag",
                f"Invalid tag response for label {normalized_label!r}.",
            )
        return created_id

    async def _fetch_raw_item(self, media_type: str, arr_id: int) -> dict[str, Any]:
        """Fetch raw Radarr movie or Sonarr series JSON for an existing library entry."""
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        resource = client.movie if normalized == "movie" else client.series
        op = "get_movie" if normalized == "movie" else "get_series"
        label = "Movie" if normalized == "movie" else "Series"
        raw = await self._call(service, op, lambda: resource.get(item_id=arr_id))
        if isinstance(raw, list):
            if not raw or not isinstance(raw[0], dict):
                raise ArrServiceError(service, op, f"{label} {arr_id} not found.")
            return deepcopy(raw[0])
        if isinstance(raw, dict) and raw.get("id"):
            return deepcopy(raw)
        raise ArrServiceError(service, op, f"{label} {arr_id} not found.")

    async def tag_label(self, media_type: str, arr_id: int, label: str) -> bool:
        """Ensure a Radarr movie or Sonarr series carries ``label``. Returns True if updated."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        item_data = await self._fetch_raw_item(normalized, arr_id)
        tag_id = await self._ensure_tag(normalized, label)
        existing_tags = _extract_tag_ids(item_data)
        if tag_id in existing_tags:
            return False
        item_data["tags"] = [*existing_tags, tag_id]
        resource = client.movie if normalized == "movie" else client.series
        update_op = "update_movie" if normalized == "movie" else "update_series"
        await self._call(service, update_op, lambda: resource.update(item_data))
        return True

    async def untag_label(self, media_type: str, arr_id: int, label: str) -> bool:
        """Remove ``label`` from a Radarr movie or Sonarr series if present. Returns True if updated."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        normalized_label = label.strip().lower()
        if not normalized_label:
            raise ValueError("Tag label cannot be empty.")
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        tags_map = await self.list_tags(normalized)
        target_ids = {tid for tid, lbl in tags_map.items() if lbl == normalized_label}
        if not target_ids:
            return False
        item_data = await self._fetch_raw_item(normalized, arr_id)
        existing_tags = _extract_tag_ids(item_data)
        filtered_tags = [tid for tid in existing_tags if tid not in target_ids]
        if len(filtered_tags) == len(existing_tags):
            return False
        item_data["tags"] = filtered_tags
        resource = client.movie if normalized == "movie" else client.series
        update_op = "update_movie" if normalized == "movie" else "update_series"
        await self._call(service, update_op, lambda: resource.update(item_data))
        return True

    async def tag_requester(
        self, media_type: str, arr_id: int, requester_id: int
    ) -> None:
        """Ensure a Radarr movie or Sonarr series carries the requester's Discord ID tag."""
        if requester_id <= 0:
            raise ValueError("requester_id must be positive.")
        await self.tag_label(media_type, arr_id, str(requester_id))

    async def add_media(
        self,
        media_type: str,
        item: MediaSearchResult | dict[str, Any],
        *,
        skip_duplicate_check: bool = False,
        season: SeasonSelection | None = None,
        requester_id: int | None = None,
    ) -> LibraryItem:
        """Add a movie to Radarr or TV series to Sonarr and trigger search."""
        service, client, cfg = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        payload = deepcopy(item.raw if isinstance(item, MediaSearchResult) else item)
        external_id = _extract_external_id(normalized, payload)
        if external_id <= 0:
            raise ValueError(
                f"Lookup payload missing valid external ID for {normalized}."
            )

        if not skip_duplicate_check:
            dup = await self.check_duplicate(normalized, external_id, season=season)
            if dup.queue_item is not None:
                raise DuplicateMediaError(
                    service,
                    "add_media",
                    f"'{payload.get('title', external_id)}' is already in the download queue.",
                )
            if dup.library_item is not None:
                raise DuplicateMediaError(
                    service,
                    "add_media",
                    f"'{dup.library_item.title}' is already in the library.",
                )

        merged_tags: list[int] | None = None
        if requester_id is not None:
            tag_id = await self._ensure_tag(normalized, str(requester_id))
            merged_tags = list(dict.fromkeys([*_extract_tag_ids(payload), tag_id]))

        if normalized == "movie":
            if merged_tags is not None:
                added = await self._call(
                    service,
                    "add_movie",
                    lambda: client.movie.add(
                        payload,
                        root_dir=cfg.root_folder,
                        quality_profile_id=cfg.quality_profile_id,
                        monitored=True,
                        search_for_movie=True,
                        tags=merged_tags,
                    ),
                )
            else:
                added = await self._call(
                    service,
                    "add_movie",
                    lambda: client.movie.add(
                        payload,
                        root_dir=cfg.root_folder,
                        quality_profile_id=cfg.quality_profile_id,
                        monitored=True,
                        search_for_movie=True,
                    ),
                )
        else:
            if merged_tags is not None:
                payload["tags"] = merged_tags
            if season is not None:
                self._prepare_tv_payload_for_season(payload, season)
            if season is not None and season.future_seasons:
                payload["rootFolderPath"] = cfg.root_folder
                payload["qualityProfileId"] = cfg.quality_profile_id
                payload["languageProfileId"] = 1
                payload["seasonFolder"] = True
                payload["monitored"] = True
                payload["addOptions"] = {
                    "ignoreEpisodesWithFiles": False,
                    "ignoreEpisodesWithoutFiles": False,
                    "searchForMissingEpisodes": True,
                    "monitor": "future",
                }
                handler = getattr(client, "handler", None)
                if handler is not None and hasattr(handler, "request"):
                    added = await self._call(
                        service,
                        "add_series",
                        lambda: handler.request(
                            "series", method="POST", json_data=payload
                        ),
                    )
                else:
                    added = await self._call(
                        service,
                        "add_series",
                        lambda: client.series.add(
                            payload,
                            quality_profile_id=cfg.quality_profile_id,
                            language_profile_id=1,
                            root_dir=cfg.root_folder,
                            monitored=True,
                            search_for_missing_episodes=True,
                        ),
                    )
            else:
                added = await self._call(
                    service,
                    "add_series",
                    lambda: client.series.add(
                        payload,
                        quality_profile_id=cfg.quality_profile_id,
                        language_profile_id=1,
                        root_dir=cfg.root_folder,
                        monitored=True,
                        search_for_missing_episodes=True,
                    ),
                )
        return _normalize_library_item(normalized, added)

    async def request_series_season(
        self,
        arr_id: int,
        season: SeasonSelection,
        *,
        requester_id: int | None = None,
    ) -> LibraryItem:
        """Enable monitoring on a season (or future seasons) of an existing Sonarr series."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        series_data = await self._fetch_raw_item("tv", arr_id)
        series_data["monitored"] = True
        if requester_id is not None:
            tag_id = await self._ensure_tag("tv", str(requester_id))
            existing_tags = _extract_tag_ids(series_data)
            if tag_id not in existing_tags:
                series_data["tags"] = [*existing_tags, tag_id]

        if season.future_seasons:
            series_data["monitorNewItems"] = "all"
            updated = await self._call(
                "sonarr",
                "update_series",
                lambda: self._sonarr.series.update(series_data),
            )
            return _normalize_library_item("tv", updated)

        assert season.season_number is not None
        raw_seasons = series_data.get("seasons")
        seasons_list = list(raw_seasons) if isinstance(raw_seasons, list) else []
        matched = False
        for entry in seasons_list:
            if (
                isinstance(entry, dict)
                and entry.get("seasonNumber") == season.season_number
            ):
                entry["monitored"] = True
                matched = True
                break
        if not matched:
            seasons_list.append(
                {"seasonNumber": season.season_number, "monitored": True}
            )
        series_data["seasons"] = seasons_list

        updated = await self._call(
            "sonarr",
            "update_series",
            lambda: self._sonarr.series.update(series_data),
        )
        await self._call(
            "sonarr",
            "season_search",
            lambda: self._sonarr.command.execute(
                "SeasonSearch", seriesId=arr_id, seasonNumber=season.season_number
            ),
        )
        return _normalize_library_item("tv", updated)

    async def unmonitor_series_season(
        self, arr_id: int, season: SeasonSelection
    ) -> None:
        """Disable monitoring for a specific season (or future seasons) on an existing series."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        series_data = await self._fetch_raw_item("tv", arr_id)
        if season.future_seasons:
            series_data["monitorNewItems"] = "none"
        else:
            raw_seasons = series_data.get("seasons")
            if isinstance(raw_seasons, list):
                for entry in raw_seasons:
                    if (
                        isinstance(entry, dict)
                        and entry.get("seasonNumber") == season.season_number
                    ):
                        entry["monitored"] = False
        await self._call(
            "sonarr",
            "update_series",
            lambda: self._sonarr.series.update(series_data),
        )

    async def search_existing(
        self,
        media_type: str,
        arr_id: int,
        *,
        season_number: int | None = None,
    ) -> None:
        """Trigger a search in Radarr or Sonarr for an existing library item."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        if normalized == "movie":
            await self._call(
                service,
                "search_existing",
                lambda: client.command.execute("MoviesSearch", movieIds=[arr_id]),
            )
        elif season_number is not None:
            await self._call(
                service,
                "search_existing",
                lambda: client.command.execute(
                    "SeasonSearch", seriesId=arr_id, seasonNumber=season_number
                ),
            )
        else:
            await self._call(
                service,
                "search_existing",
                lambda: client.command.execute("SeriesSearch", seriesId=arr_id),
            )

    async def _season_episode_file_ids(
        self, arr_id: int, season_number: int
    ) -> list[int]:
        """Return Sonarr episodeFile IDs belonging to ``season_number``."""
        raw_files = await self._call(
            "sonarr",
            "get_episode_files",
            lambda: self._sonarr.episode_file.get(series_id=arr_id),
        )
        if isinstance(raw_files, dict):
            file_entries = [raw_files]
        elif isinstance(raw_files, list):
            file_entries = [f for f in raw_files if isinstance(f, dict)]
        else:
            file_entries = []
        if not file_entries:
            return []

        file_ids: list[int] = []
        needs_episode_lookup = False
        for entry in file_entries:
            file_id = _extract_int(entry.get("id"))
            if file_id is None or file_id <= 0:
                continue
            entry_season = _extract_int(entry.get("seasonNumber"))
            if entry_season is None:
                needs_episode_lookup = True
            elif entry_season == season_number:
                file_ids.append(file_id)

        if not needs_episode_lookup:
            return file_ids

        raw_episodes = await self._call(
            "sonarr",
            "get_episodes",
            lambda: self._sonarr.episode.get(series_id=arr_id),
        )
        ep_entries = (
            [raw_episodes]
            if isinstance(raw_episodes, dict)
            else (raw_episodes if isinstance(raw_episodes, list) else [])
        )
        mapped_ids = {
            ep_file_id
            for ep in ep_entries
            if isinstance(ep, dict)
            and _extract_int(ep.get("seasonNumber")) == season_number
            and (ep_file_id := _extract_int(ep.get("episodeFileId"))) is not None
            and ep_file_id > 0
        }
        for entry in file_entries:
            file_id = _extract_int(entry.get("id"))
            if (
                file_id is not None
                and file_id > 0
                and _extract_int(entry.get("seasonNumber")) is None
                and file_id in mapped_ids
            ):
                file_ids.append(file_id)
        return file_ids

    async def delete_series_season(self, arr_id: int, season_number: int) -> bool:
        """Delete a TV season's files, cancel its queue items, and unmonitor it.

        Deletes the entire series from Sonarr if no other downloaded, monitored, or
        future-monitored seasons remain. Returns True when the whole series was deleted.
        """
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        if season_number < 0:
            raise ValueError("season_number cannot be negative.")

        series_data = await self._fetch_raw_item("tv", arr_id)
        external_id = _extract_external_id("tv", series_data)

        has_other_queue = False
        for queue_item in await self.get_queue("tv", include_completed=False):
            matches_series = queue_item.arr_id == arr_id or (
                external_id > 0 and queue_item.external_id == external_id
            )
            if not matches_series:
                continue
            if queue_item.season_number == season_number:
                await self.remove_from_queue(
                    "tv", queue_item.queue_id, remove_from_client=True
                )
            else:
                has_other_queue = True

        for file_id in await self._season_episode_file_ids(arr_id, season_number):
            await self._call(
                "sonarr",
                "delete_episode_file",
                lambda fid=file_id: self._sonarr.episode_file.delete(item_id=fid),
            )

        raw_seasons = series_data.get("seasons")
        if isinstance(raw_seasons, list):
            for entry in raw_seasons:
                if (
                    isinstance(entry, dict)
                    and entry.get("seasonNumber") == season_number
                ):
                    entry["monitored"] = False

        updated_raw = await self._call(
            "sonarr",
            "update_series",
            lambda: self._sonarr.series.update(series_data),
        )
        effective_raw = (
            updated_raw
            if isinstance(updated_raw, dict) and updated_raw.get("id")
            else series_data
        )
        updated_item = _normalize_library_item("tv", effective_raw)
        other_seasons = [
            s for s in updated_item.seasons if s.season_number != season_number
        ]
        keep_series = (
            any(s.has_any_file or s.monitored for s in other_seasons)
            or updated_item.monitor_new_items == "all"
            or has_other_queue
        )
        if keep_series:
            return False

        await self.delete_media("tv", arr_id, delete_files=True)
        return True

    async def delete_media(
        self,
        media_type: str,
        arr_id: int,
        *,
        delete_files: bool = True,
        add_exclusion: bool = False,
    ) -> None:
        """Delete a movie from Radarr or TV series from Sonarr."""
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        resource = client.movie if normalized == "movie" else client.series
        await self._call(
            service,
            "delete_media",
            lambda: resource.delete(
                item_id=arr_id,
                delete_files=delete_files,
                add_exclusion=add_exclusion,
            ),
        )

    async def remove_from_queue(
        self,
        media_type: str,
        queue_id: int,
        *,
        remove_from_client: bool = True,
        blocklist: bool = False,
    ) -> None:
        """Remove/cancel an incomplete download from Radarr or Sonarr's queue."""
        service, client, _ = self._service_meta(media_type)
        await self._call(
            service,
            "remove_from_queue",
            lambda: client.queue.delete(
                item_id=queue_id,
                remove_from_client=remove_from_client,
                blocklist=blocklist,
            ),
        )

    async def get_history(
        self,
        media_type: str | None = None,
        *,
        page: int = 1,
        page_size: int = 50,
        event_type: str | None = None,
    ) -> list[HistoryItem]:
        """Fetch recent history events from Radarr and/or Sonarr."""
        if page <= 0 or page_size <= 0:
            raise ValueError("page and page_size must be positive.")
        results: list[HistoryItem] = []
        for mtype in self._target_media_types(media_type):
            service, client, _ = self._service_meta(mtype)
            payload = await self._call(
                service,
                "get_history",
                lambda c=client: c.history.get(
                    page=page,
                    page_size=page_size,
                    sort_key="date",
                    sort_dir="descending",
                ),
            )
            records = payload.get("records") if isinstance(payload, dict) else []
            if not isinstance(records, list):
                raise ArrServiceError(
                    service, "get_history", "History 'records' is not a list."
                )
            for record in records:
                if isinstance(record, dict):
                    item = _normalize_history_item(mtype, record)
                    if event_type is None or item.event_type == event_type:
                        results.append(item)
        return results

    async def get_status_overview(
        self, media_type: str | None = None
    ) -> StatusOverview:
        """Return incomplete queue items and completed (downloaded) library items."""
        incomplete = await self.get_queue(media_type, include_completed=False)
        completed: list[LibraryItem] = []
        for mtype in self._target_media_types(media_type):
            for item in await self.list_library(mtype):
                if item.has_file:
                    completed.append(item)
        return StatusOverview(incomplete=incomplete, completed=completed)
