"""Search, library lookup, queue, history, and deletion operations for ArrService."""

from __future__ import annotations

from typing import Any

from pyarr.exceptions import PyarrRecordNotFound

from arrbot.arr_service.base import ArrServiceBase
from arrbot.arr_service.models import (
    ArrServiceError,
    DuplicateCheckResult,
    HistoryItem,
    LibraryItem,
    MediaSearchResult,
    QueueItem,
    SeasonSelection,
    StatusOverview,
)
from arrbot.arr_service.normalizers import (
    _is_incomplete_queue_item,
    _normalize_history_item,
    _normalize_library_item,
    _normalize_queue_item,
    _normalize_search_result,
    _validate_media_type,
)


class LibraryMixin(ArrServiceBase):
    """Read, search, queue, history, and simple deletion operations."""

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
            handler = getattr(client, "handler", None)
            if mtype == "tv" and handler is not None and hasattr(handler, "request"):
                payload = await self._call(
                    service,
                    "get_history",
                    lambda h=handler: h.request(
                        "history",
                        params={
                            "page": page,
                            "pageSize": page_size,
                            "sortKey": "date",
                            "sortDirection": "descending",
                            "includeEpisode": True,
                        },
                    ),
                )
            else:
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
