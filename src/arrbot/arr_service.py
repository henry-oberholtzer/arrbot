"""Service layer wrapping pyarr AsyncRadarr and AsyncSonarr clients."""

from __future__ import annotations

from copy import deepcopy
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, TypeVar
from urllib.parse import urlparse

import httpx
from pyarr import AsyncRadarr, AsyncSonarr
from pyarr.exceptions import PyarrError, PyarrRecordNotFound

from arrbot.config import AppConfig, ArrServiceConfig
from arrbot.logger import log_api_error

_T = TypeVar("_T")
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


@dataclass(frozen=True, slots=True)
class HistoryItem:
    """Normalized history event from Radarr or Sonarr."""

    media_type: str
    history_id: int
    arr_id: int | None
    title: str
    event_type: str
    date: str | None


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
    if not isinstance(num_bytes, (int, float)) or isinstance(num_bytes, bool) or num_bytes <= 0:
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


def _normalize_search_result(media_type: str, raw: dict[str, Any]) -> MediaSearchResult:
    arr_id = raw.get("id")
    has_arr_id = isinstance(arr_id, int) and not isinstance(arr_id, bool) and arr_id > 0
    year = raw.get("year")
    resolved_year = year if isinstance(year, int) and not isinstance(year, bool) and year > 0 else None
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
    )


def _normalize_library_item(media_type: str, raw: dict[str, Any]) -> LibraryItem:
    year = raw.get("year")
    resolved_year = year if isinstance(year, int) and not isinstance(year, bool) and year > 0 else None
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

    size_bytes = float(raw.get("size") or 0)
    sizeleft_bytes = float(raw.get("sizeleft") or 0)
    if size_bytes > 0:
        progress = max(0.0, min(100.0, round((1.0 - sizeleft_bytes / size_bytes) * 100.0, 1)))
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
    )


def _normalize_history_item(media_type: str, raw: dict[str, Any]) -> HistoryItem:
    nested_key = "movie" if media_type == "movie" else "series"
    arr_id_key = "movieId" if media_type == "movie" else "seriesId"
    nested = raw.get(nested_key) if isinstance(raw.get(nested_key), dict) else {}

    title = (nested.get("title") if isinstance(nested, dict) else None) or raw.get("sourceTitle")
    arr_id = raw.get(arr_id_key)
    return HistoryItem(
        media_type=media_type,
        history_id=int(raw["id"]),
        arr_id=int(arr_id) if isinstance(arr_id, int) else None,
        title=str(title or "Unknown"),
        event_type=str(raw.get("eventType") or "unknown"),
        date=str(raw["date"]) if raw.get("date") else None,
    )


def _is_incomplete_queue_item(item: QueueItem) -> bool:
    state = (item.tracked_download_state or "").lower()
    return item.status != "completed" and state not in _COMPLETED_QUEUE_STATES


def _validate_media_type(media_type: str) -> str:
    normalized = media_type.strip().lower()
    if normalized not in {"movie", "tv"}:
        raise ValueError(f"media_type must be 'movie' or 'tv', got {media_type!r}.")
    return normalized


def _build_client(client_cls: type[_T], cfg: ArrServiceConfig) -> _T:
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

    async def __aenter__(self) -> ArrService:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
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

    async def _call(
        self,
        service: str,
        operation: str,
        coro_factory: Callable[[], Awaitable[_T]],
    ) -> _T:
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
            extra_params = {"includeMovie": True} if mtype == "movie" else {"includeSeries": True}
            while True:
                payload = await self._call(
                    service,
                    "get_queue",
                    lambda p=page, ep=extra_params: client.queue.get(
                        page=p, page_size=page_size, **ep
                    ),
                )
                records = payload.get("records") if isinstance(payload, dict) else []
                if not isinstance(records, list):
                    raise ArrServiceError(service, "get_queue", "Queue 'records' is not a list.")
                for record in records:
                    if isinstance(record, dict):
                        item = _normalize_queue_item(mtype, record)
                        if include_completed or _is_incomplete_queue_item(item):
                            results.append(item)

                total_records = int(payload.get("totalRecords") or len(records)) if isinstance(payload, dict) else len(records)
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
    ) -> QueueItem | None:
        """Find an active queue item matching arr_id or external TMDB/TVDB ID."""
        if arr_id is None and external_id is None:
            raise ValueError("Provide arr_id or external_id to search queue.")
        for item in await self.get_queue(media_type, include_completed=False):
            if arr_id is not None and item.arr_id == arr_id:
                return item
            if external_id is not None and item.external_id == external_id:
                return item
        return None

    async def check_duplicate(
        self, media_type: str, external_id: int
    ) -> DuplicateCheckResult:
        """Check if media is already present in the library or active queue."""
        normalized = _validate_media_type(media_type)
        library_item = await self.find_in_library(normalized, external_id)
        queue_item = await self.find_in_queue(
            normalized,
            arr_id=library_item.arr_id if library_item else None,
            external_id=external_id,
        )
        return DuplicateCheckResult(library_item=library_item, queue_item=queue_item)

    async def add_media(
        self,
        media_type: str,
        item: MediaSearchResult | dict[str, Any],
        *,
        skip_duplicate_check: bool = False,
    ) -> LibraryItem:
        """Add a movie to Radarr or TV series to Sonarr and trigger search."""
        service, client, cfg = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        payload = deepcopy(item.raw if isinstance(item, MediaSearchResult) else item)
        external_id = _extract_external_id(normalized, payload)
        if external_id <= 0:
            raise ValueError(f"Lookup payload missing valid external ID for {normalized}.")

        if not skip_duplicate_check:
            dup = await self.check_duplicate(normalized, external_id)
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

        if normalized == "movie":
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

    async def search_existing(self, media_type: str, arr_id: int) -> None:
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
        else:
            await self._call(
                service,
                "search_existing",
                lambda: client.command.execute("SeriesSearch", seriesId=arr_id),
            )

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
                raise ArrServiceError(service, "get_history", "History 'records' is not a list.")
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
