"""Unit tests for the Radarr and Sonarr service layer with mocked pyarr clients."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pyarr.exceptions import PyarrConnectionError

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    LibraryItem,
    SeasonInfo,
    is_deletable_library_item,
)

from .helpers import _make_mock_radarr, _make_mock_sonarr, _test_config


async def test_delete_media_and_remove_from_queue() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    await service.delete_media("movie", 11, delete_files=True, add_exclusion=True)
    radarr.movie.delete.assert_awaited_once_with(
        item_id=11, delete_files=True, add_exclusion=True
    )

    await service.delete_media("tv", 22, delete_files=False, add_exclusion=False)
    sonarr.series.delete.assert_awaited_once_with(
        item_id=22, delete_files=False, add_exclusion=False
    )

    await service.remove_from_queue(
        "movie", 55, remove_from_client=True, blocklist=True
    )
    radarr.queue.delete.assert_awaited_once_with(
        item_id=55, remove_from_client=True, blocklist=True
    )


async def test_queue_filtering_pagination_history_and_status_overview() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()

    # 2 pages on radarr queue + completed item that should be filtered out by default
    radarr.queue.get.side_effect = [
        {
            "totalRecords": 101,
            "records": [
                {
                    "id": 1,
                    "movieId": 10,
                    "movie": {"id": 10, "tmdbId": 100, "title": "Downloading Movie"},
                    "status": "downloading",
                    "trackedDownloadStatus": "ok",
                    "trackedDownloadState": "downloading",
                    "size": 4 * 1024**3,
                    "sizeleft": 1 * 1024**3,
                    "timeleft": "00:10:00",
                },
                {
                    "id": 2,
                    "movieId": 11,
                    "title": "Already Imported",
                    "status": "completed",
                    "trackedDownloadState": "imported",
                    "size": 2 * 1024**3,
                    "sizeleft": 0,
                },
            ],
        },
        {
            "totalRecords": 101,
            "records": [
                {
                    "id": 3,
                    "movieId": 12,
                    "title": "Page 2 Queued",
                    "status": "queued",
                    "size": 2 * 1024**3,
                    "sizeleft": 2 * 1024**3,
                }
            ],
        },
    ]
    sonarr.queue.get.return_value = {
        "totalRecords": 1,
        "records": [
            {
                "id": 4,
                "seriesId": 20,
                "series": {"id": 20, "tvdbId": 200, "title": "Severance"},
                "status": "downloading",
                "size": 8 * 1024**3,
                "sizeleft": 4 * 1024**3,
            }
        ],
    }

    radarr.movie.get.return_value = [
        {
            "id": 50,
            "tmdbId": 500,
            "title": "Completed Movie",
            "hasFile": True,
            "overview": "  A great film.  ",
        },
        {"id": 10, "tmdbId": 100, "title": "Downloading Movie", "hasFile": False},
    ]
    sonarr.series.get.return_value = [
        {
            "id": 60,
            "tvdbId": 600,
            "title": "Completed Show",
            "statistics": {"episodeFileCount": 8},
        }
    ]
    radarr.history.get.return_value = {
        "records": [
            {
                "id": 7,
                "movieId": 50,
                "movie": {"title": "Completed Movie"},
                "eventType": "downloadFolderImported",
                "date": "2026-12-08T19:00:00Z",
            },
            {
                "id": 8,
                "movieId": 10,
                "movie": {"title": "Downloading Movie"},
                "eventType": "grabbed",
                "date": "2026-12-08T19:30:00Z",
            },
        ]
    }

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    incomplete = await service.get_queue()
    assert [(q.queue_id, q.progress_percent) for q in incomplete] == [
        (1, 75.0),
        (3, 0.0),
        (4, 50.0),
    ]

    # Reset side_effect for second call including completed items
    radarr.queue.get.side_effect = None
    radarr.queue.get.return_value = {
        "totalRecords": 1,
        "records": [
            {
                "id": 2,
                "movieId": 11,
                "title": "Already Imported",
                "status": "completed",
                "trackedDownloadState": "imported",
                "size": 2 * 1024**3,
                "sizeleft": 0,
            }
        ],
    }
    all_movies_queue = await service.get_queue("movie", include_completed=True)
    assert [q.queue_id for q in all_movies_queue] == [2]

    radarr.queue.get.return_value = {"totalRecords": 0, "records": []}
    overview = await service.get_status_overview()
    assert [q.queue_id for q in overview.incomplete] == [4]
    assert [c.title for c in overview.completed] == [
        "Completed Movie",
        "Completed Show",
    ]
    assert overview.completed[0].overview == "A great film."
    assert overview.completed[1].overview == ""

    imported_history = await service.get_history(
        "movie", event_type="downloadFolderImported"
    )
    assert len(imported_history) == 1
    assert imported_history[0].title == "Completed Movie"


async def test_api_errors_wrap_and_log(caplog: pytest.LogCaptureFixture) -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.movie.lookup.side_effect = PyarrConnectionError("connection refused")
    sonarr.queue.get.side_effect = httpx.ReadTimeout("timed out")

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    with caplog.at_level(logging.ERROR, logger="arrbot"):
        with pytest.raises(ArrServiceError, match="radarr.lookup failed"):
            await service.search("movie", "Inception")

        with pytest.raises(ArrServiceError, match="sonarr.get_queue failed"):
            await service.get_queue("tv")

    assert len(caplog.records) == 2
    assert "service='radarr'" in caplog.records[0].getMessage()
    assert "service='sonarr'" in caplog.records[1].getMessage()


def test_is_deletable_library_item_and_deletable_seasons() -> None:
    completed_movie = LibraryItem(
        media_type="movie",
        arr_id=1,
        external_id=10,
        title="Inception",
        year=2010,
        size_on_disk_gb=12.0,
        monitored=True,
        has_file=True,
    )
    pending_movie = LibraryItem(
        media_type="movie",
        arr_id=2,
        external_id=11,
        title="Dune",
        year=2021,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
    )
    assert is_deletable_library_item(completed_movie) is True
    assert completed_movie.deletable_seasons == ()
    assert is_deletable_library_item(pending_movie) is False

    mixed_series = LibraryItem(
        media_type="tv",
        arr_id=3,
        external_id=20,
        title="Severance",
        year=2022,
        size_on_disk_gb=18.0,
        monitored=True,
        has_file=True,
        seasons=(
            SeasonInfo(1, True, 9, 9, 9, 14.0),
            SeasonInfo(2, True, 4, 2, 10, 4.0),
            SeasonInfo(3, True, 0, 0, 10, 0.0),
        ),
    )
    assert is_deletable_library_item(mixed_series) is True
    assert [s.season_number for s in mixed_series.deletable_seasons] == [1, 2]

    pending_series = LibraryItem(
        media_type="tv",
        arr_id=4,
        external_id=21,
        title="Pending Show",
        year=2025,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
        seasons=(SeasonInfo(1, True, 0, 0, 8, 0.0),),
    )
    assert is_deletable_library_item(pending_series) is False

    legacy_series = LibraryItem(
        media_type="tv",
        arr_id=5,
        external_id=22,
        title="Legacy Show",
        year=2020,
        size_on_disk_gb=10.0,
        monitored=True,
        has_file=True,
    )
    assert is_deletable_library_item(legacy_series) is True


async def test_sonarr_history_normalizes_season_pack_and_uses_include_episode() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    sonarr.handler = SimpleNamespace(
        request=AsyncMock(
            return_value={
                "records": [
                    {
                        "id": 101,
                        "seriesId": 15,
                        "eventType": "grabbed",
                        "date": "2026-12-10T10:00:00Z",
                        "sourceTitle": "Severance.S02.1080p.WEB-DL-GRP",
                        "downloadId": "HASH123",
                        "data": {
                            "releaseType": "SeasonPack",
                            "downloadId": "HASH123",
                        },
                        "episode": {"seasonNumber": 2, "episodeNumber": 1},
                    },
                    {
                        "id": 102,
                        "seriesId": 15,
                        "eventType": "grabbed",
                        "date": "2026-12-10T11:00:00Z",
                        "sourceTitle": "Severance.Season.3.Complete.1080p",
                        "data": {
                            "releaseType": "SeasonPack",
                            "downloadId": "HASH456",
                        },
                    },
                ]
            }
        )
    )
    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)
    items = await service.get_history("tv")
    sonarr.handler.request.assert_awaited_once_with(
        "history",
        params={
            "page": 1,
            "pageSize": 50,
            "sortKey": "date",
            "sortDirection": "descending",
            "includeEpisode": True,
        },
    )
    assert len(items) == 2
    assert items[0].season_number == 2
    assert items[0].release_type == "seasonpack"
    assert items[0].download_id == "HASH123"
    assert items[0].source_title == "Severance.S02.1080p.WEB-DL-GRP"
    assert items[1].season_number == 3
    assert items[1].release_type == "seasonpack"
    assert items[1].download_id == "HASH456"
