"""Media addition and TV season management mutations for ArrService."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from arrbot.arr_service.library import LibraryMixin
from arrbot.arr_service.models import (
    ArrServiceError,
    LibraryItem,
    MediaSearchResult,
    SeasonSelection,
    is_series_ended,
)
from arrbot.arr_service.normalizers import (
    _extract_external_id,
    _extract_int,
    _extract_tag_ids,
    _normalize_library_item,
    _validate_media_type,
)
from arrbot.arr_service.tags import TagsMixin


class MediaMutationsMixin(LibraryMixin, TagsMixin):
    """Methods for adding media and managing Sonarr TV season monitoring/deletion."""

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

        if normalized == "tv" and season is not None and season.future_seasons:
            raw_status = (
                item.series_status
                if isinstance(item, MediaSearchResult)
                and item.series_status is not None
                else payload.get("status")
            )
            if is_series_ended(raw_status if isinstance(raw_status, str) else None):
                raise ArrServiceError(
                    "sonarr",
                    "add_series",
                    f"'{payload.get('title', external_id)}' has ended and is not eligible for future season requests.",
                )

        if not skip_duplicate_check:
            dup = await self.check_duplicate(normalized, external_id, season=season)
            if dup.library_item is not None:
                lib = dup.library_item
                if dup.queue_item is not None:
                    if requester_id is not None:
                        await self.tag_requester(normalized, lib.arr_id, requester_id)
                    return lib
                if normalized == "tv" and season is not None:
                    s_info = (
                        lib.get_season(season.season_number)
                        if not season.future_seasons
                        and season.season_number is not None
                        else None
                    )
                    if s_info is not None and s_info.is_completed:
                        if requester_id is not None:
                            await self.tag_requester(
                                normalized, lib.arr_id, requester_id
                            )
                        return lib
                    return await self.request_series_season(
                        lib.arr_id, season, requester_id=requester_id
                    )
                if requester_id is not None:
                    await self.tag_requester(normalized, lib.arr_id, requester_id)
                if not lib.has_file:
                    await self.search_existing(normalized, lib.arr_id)
                return lib
            if dup.queue_item is not None:
                if dup.queue_item.arr_id is not None and requester_id is not None:
                    await self.tag_requester(
                        normalized, dup.queue_item.arr_id, requester_id
                    )
                return LibraryItem(
                    media_type=normalized,
                    arr_id=dup.queue_item.arr_id or 0,
                    external_id=external_id,
                    title=str(payload.get("title") or dup.queue_item.title),
                    year=_extract_int(payload.get("year")),
                    size_on_disk_gb=0.0,
                    monitored=True,
                    has_file=False,
                )

        merged_tags: list[int] | None = None
        if requester_id is not None:
            tag_id = await self._ensure_tag(normalized, str(requester_id))
            merged_tags = list(dict.fromkeys([*_extract_tag_ids(payload), tag_id]))

        quality_profile_id = await self._get_quality_profile_id(normalized)

        if normalized == "movie":
            if merged_tags is not None:
                added = await self._call(
                    service,
                    "add_movie",
                    lambda: client.movie.add(
                        payload,
                        root_dir=cfg.root_folder,
                        quality_profile_id=quality_profile_id,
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
                        quality_profile_id=quality_profile_id,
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
                payload["qualityProfileId"] = quality_profile_id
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
                            quality_profile_id=quality_profile_id,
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
                        quality_profile_id=quality_profile_id,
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
        _, sonarr_client, _ = self._service_meta("tv")
        series_data = await self._fetch_raw_item("tv", arr_id)
        if season.future_seasons:
            raw_status = series_data.get("status")
            if is_series_ended(raw_status if isinstance(raw_status, str) else None):
                raise ArrServiceError(
                    "sonarr",
                    "update_series",
                    f"'{series_data.get('title', arr_id)}' has ended and is not eligible for future season requests.",
                )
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
                lambda: sonarr_client.series.update(series_data),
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
            lambda: sonarr_client.series.update(series_data),
        )
        await self._call(
            "sonarr",
            "season_search",
            lambda: sonarr_client.command.execute(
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
        _, sonarr_client, _ = self._service_meta("tv")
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
            lambda: sonarr_client.series.update(series_data),
        )

    async def _season_episode_file_ids(
        self, arr_id: int, season_number: int
    ) -> list[int]:
        """Return Sonarr episodeFile IDs belonging to ``season_number``."""
        _, sonarr_client, _ = self._service_meta("tv")
        raw_files = await self._call(
            "sonarr",
            "get_episode_files",
            lambda: sonarr_client.episode_file.get(series_id=arr_id),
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
            lambda: sonarr_client.episode.get(series_id=arr_id),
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

        _, sonarr_client, _ = self._service_meta("tv")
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
                lambda fid=file_id: sonarr_client.episode_file.delete(item_id=fid),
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
            lambda: sonarr_client.series.update(series_data),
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
