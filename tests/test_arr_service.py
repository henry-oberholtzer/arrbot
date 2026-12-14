"""Unit tests for the Radarr and Sonarr service layer with mocked pyarr clients."""

from __future__ import annotations

import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pyarr.exceptions import PyarrConnectionError, PyarrRecordNotFound

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    DuplicateMediaError,
    LibraryItem,
    SeasonInfo,
    SeasonSelection,
    format_season_label,
    is_deletable_library_item,
    parse_arr_url,
)
from arrbot.config import parse_config


def _test_config():
    return parse_config(
        {
            "discord": {"token": "token", "application_id": 1234567890},
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
                "quality_profile_id": 4,
            },
            "sonarr": {
                "url": "https://sonarr.local",
                "api_key": "s-key",
                "root_folder": "/tv",
                "quality_profile_id": 7,
            },
        }
    )


def _make_mock_radarr() -> SimpleNamespace:
    return SimpleNamespace(
        movie=SimpleNamespace(
            lookup=AsyncMock(return_value=[]),
            get=AsyncMock(return_value=[]),
            add=AsyncMock(return_value={}),
            update=AsyncMock(return_value={}),
            delete=AsyncMock(return_value=None),
        ),
        tag=SimpleNamespace(
            get=AsyncMock(return_value=[]),
            create=AsyncMock(return_value={"id": 1, "label": "201"}),
        ),
        command=SimpleNamespace(
            execute=AsyncMock(return_value={"id": 1}),
        ),
        queue=SimpleNamespace(
            get=AsyncMock(return_value={"records": [], "totalRecords": 0}),
            delete=AsyncMock(return_value=None),
        ),
        history=SimpleNamespace(
            get=AsyncMock(return_value={"records": []}),
        ),
        __aexit__=AsyncMock(return_value=None),
    )


def _make_mock_sonarr() -> SimpleNamespace:
    return SimpleNamespace(
        series=SimpleNamespace(
            lookup=AsyncMock(return_value=[]),
            get=AsyncMock(return_value=[]),
            add=AsyncMock(return_value={}),
            update=AsyncMock(return_value={}),
            delete=AsyncMock(return_value=True),
        ),
        episode_file=SimpleNamespace(
            get=AsyncMock(return_value=[]),
            delete=AsyncMock(return_value=None),
        ),
        episode=SimpleNamespace(
            get=AsyncMock(return_value=[]),
        ),
        tag=SimpleNamespace(
            get=AsyncMock(return_value=[]),
            create=AsyncMock(return_value={"id": 1, "label": "201"}),
        ),
        command=SimpleNamespace(
            execute=AsyncMock(return_value={"id": 2}),
        ),
        queue=SimpleNamespace(
            get=AsyncMock(return_value={"records": [], "totalRecords": 0}),
            delete=AsyncMock(return_value=None),
        ),
        history=SimpleNamespace(
            get=AsyncMock(return_value={"records": []}),
        ),
        __aexit__=AsyncMock(return_value=None),
    )


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://localhost:7878", ("localhost", 7878, False, "")),
        ("https://radarr.example.com", ("radarr.example.com", 443, True, "")),
        ("http://media.local", ("media.local", 80, False, "")),
        ("https://example.com/radarr", ("example.com", 443, True, "/radarr")),
        ("https://example.com/sonarr/", ("example.com", 443, True, "/sonarr")),
        (
            "http://media.local:8989/apps/radarr/",
            ("media.local", 8989, False, "/apps/radarr"),
        ),
    ],
)
def test_parse_arr_url(url: str, expected: tuple[str, int, bool, str]) -> None:
    assert parse_arr_url(url) == expected


def test_parse_arr_url_rejects_invalid() -> None:
    with pytest.raises(ValueError, match="Invalid \\*arr URL"):
        parse_arr_url("ftp://bad-host")


async def test_arr_service_builds_clients_for_subfolder_urls() -> None:
    cfg = parse_config(
        {
            "discord": {"token": "token", "application_id": 1234567890},
            "radarr": {
                "url": "https://example.com/radarr/",
                "api_key": "r-key",
                "root_folder": "/movies",
            },
            "sonarr": {
                "url": "https://example.com/apps/sonarr",
                "api_key": "s-key",
                "root_folder": "/tv",
            },
        }
    )

    async with ArrService(cfg) as service:
        assert str(service._radarr.http_utils.base_url) == "https://example.com/radarr"
        assert (
            str(service._radarr.http_utils.base_url.joinpath("api", "v3", "movie"))
            == "https://example.com/radarr/api/v3/movie"
        )
        assert (
            str(service._sonarr.http_utils.base_url)
            == "https://example.com/apps/sonarr"
        )
        assert (
            str(service._sonarr.http_utils.base_url.joinpath("api", "v3", "series"))
            == "https://example.com/apps/sonarr/api/v3/series"
        )


async def test_search_normalizes_movies_and_tv_series() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()

    radarr.movie.lookup.return_value = [
        {
            "tmdbId": 27205,
            "title": "Inception",
            "year": 2010,
            "overview": "  Dream within a dream.  ",
            "remotePoster": "https://img/inception.jpg",
            "sizeOnDisk": 10 * 1024**3,
        },
        {
            "id": 9,
            "tmdbId": 157336,
            "title": "Interstellar",
            "year": 2014,
            "images": [{"coverType": "poster", "remoteUrl": "https://img/inter.jpg"}],
            "sizeOnDisk": 0,
        },
    ]
    sonarr.series.lookup.return_value = [
        {
            "tvdbId": 371980,
            "title": "Severance",
            "year": 2022,
            "overview": "Work-life split.",
            "images": [{"coverType": "poster", "url": "https://img/sev.jpg"}],
            "statistics": {"sizeOnDisk": int(25.5 * 1024**3)},
        }
    ]

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    movies = await service.search("movie", "Inception", limit=2)
    assert len(movies) == 2
    assert movies[0].external_id == 27205
    assert movies[0].overview == "Dream within a dream."
    assert movies[0].poster_url == "https://img/inception.jpg"
    assert movies[0].estimated_size_gb == 10.0
    assert movies[0].in_library is False
    assert movies[1].in_library is True
    assert movies[1].arr_id == 9
    assert movies[1].poster_url == "https://img/inter.jpg"

    shows = await service.search("tv", "Severance")
    assert len(shows) == 1
    assert shows[0].media_type == "tv"
    assert shows[0].external_id == 371980
    assert shows[0].estimated_size_gb == 25.5
    assert shows[0].poster_url == "https://img/sev.jpg"


async def test_search_validation_errors() -> None:
    service = ArrService(
        _test_config(),
        radarr_client=_make_mock_radarr(),
        sonarr_client=_make_mock_sonarr(),
    )
    with pytest.raises(ValueError, match="empty"):
        await service.search("movie", "   ")
    with pytest.raises(ValueError, match="limit"):
        await service.search("movie", "Dune", limit=0)
    with pytest.raises(ValueError, match="media_type"):
        await service.search("music", "Dune")


async def test_find_in_library_handles_not_found_and_found() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()

    radarr.movie.get.side_effect = PyarrRecordNotFound("missing")
    sonarr.series.get.return_value = [
        {
            "id": 15,
            "tvdbId": 371980,
            "title": "Severance",
            "year": 2022,
            "monitored": True,
            "statistics": {"sizeOnDisk": 5 * 1024**3, "episodeFileCount": 9},
        }
    ]

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    assert await service.find_in_library("movie", 27205) is None
    found_tv = await service.find_in_library("tv", 371980)
    assert found_tv is not None
    assert found_tv.arr_id == 15
    assert found_tv.has_file is True
    assert found_tv.size_on_disk_gb == 5.0
    sonarr.series.get.assert_awaited_once_with(item_id=371980, tvdb=True)


async def test_add_media_detects_duplicates_in_library_and_queue() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()

    # Case 1: movie already in Radarr library
    radarr.movie.get.return_value = [
        {
            "id": 3,
            "tmdbId": 27205,
            "title": "Inception",
            "year": 2010,
            "hasFile": True,
            "monitored": True,
        }
    ]
    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    with pytest.raises(DuplicateMediaError, match="already in the library"):
        await service.add_media("movie", {"tmdbId": 27205, "title": "Inception"})
    radarr.movie.add.assert_not_awaited()

    # Case 2: series not in library, but already in Sonarr active queue
    sonarr.series.get.return_value = []
    sonarr.queue.get.return_value = {
        "totalRecords": 1,
        "records": [
            {
                "id": 88,
                "seriesId": 12,
                "series": {"id": 12, "tvdbId": 371980, "title": "Severance"},
                "status": "downloading",
                "size": 2 * 1024**3,
                "sizeleft": 1 * 1024**3,
            }
        ],
    }

    with pytest.raises(DuplicateMediaError, match="already in the download queue"):
        await service.add_media("tv", {"tvdbId": 371980, "title": "Severance"})
    sonarr.series.add.assert_not_awaited()


async def test_add_media_submits_movie_and_series_with_config() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()

    radarr.movie.add.return_value = {
        "id": 101,
        "tmdbId": 438631,
        "title": "Dune",
        "year": 2021,
        "monitored": True,
        "hasFile": False,
    }
    sonarr.series.add.return_value = {
        "id": 202,
        "tvdbId": 332179,
        "title": "Dark",
        "year": 2017,
        "monitored": True,
        "statistics": {"episodeFileCount": 0, "sizeOnDisk": 0},
    }

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    raw_movie = {"tmdbId": 438631, "title": "Dune"}
    added_movie = await service.add_media("movie", raw_movie)
    assert added_movie.arr_id == 101
    assert added_movie.title == "Dune"
    radarr.movie.add.assert_awaited_once_with(
        raw_movie,
        root_dir="/movies",
        quality_profile_id=4,
        monitored=True,
        search_for_movie=True,
    )

    raw_series = {"tvdbId": 332179, "title": "Dark"}
    added_series = await service.add_media("tv", raw_series)
    assert added_series.arr_id == 202
    assert added_series.title == "Dark"
    sonarr.series.add.assert_awaited_once_with(
        raw_series,
        quality_profile_id=7,
        language_profile_id=1,
        root_dir="/tv",
        monitored=True,
        search_for_missing_episodes=True,
    )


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


async def test_library_item_extracts_poster_url_preferring_http_remote_url() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.movie.get.return_value = [
        {
            "id": 10,
            "tmdbId": 27205,
            "title": "Inception",
            "year": 2010,
            "monitored": True,
            "hasFile": True,
            "sizeOnDisk": 12 * 1024**3,
            "images": [
                {"coverType": "fanart", "remoteUrl": "https://img/fanart.jpg"},
                {
                    "coverType": "poster",
                    "url": "/MediaCover/10/poster.jpg",
                    "remoteUrl": "https://img/inception-poster.jpg",
                },
            ],
        }
    ]
    sonarr.series.get.return_value = [
        {
            "id": 20,
            "tvdbId": 371980,
            "title": "Severance",
            "year": 2022,
            "monitored": True,
            "statistics": {"sizeOnDisk": 10 * 1024**3, "episodeFileCount": 9},
            "images": [
                {"coverType": "poster", "remoteUrl": "https://img/sev-poster.jpg"}
            ],
        }
    ]

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)
    movies = await service.list_library("movie")
    shows = await service.list_library("tv")

    assert movies[0].poster_url == "https://img/inception-poster.jpg"
    assert shows[0].poster_url == "https://img/sev-poster.jpg"


async def test_search_existing_dispatches_radarr_and_sonarr_commands() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    await service.search_existing("movie", 42)
    radarr.command.execute.assert_awaited_once_with("MoviesSearch", movieIds=[42])

    await service.search_existing("tv", 99)
    sonarr.command.execute.assert_awaited_once_with("SeriesSearch", seriesId=99)

    with pytest.raises(ValueError, match="arr_id"):
        await service.search_existing("movie", 0)

    radarr.command.execute.side_effect = PyarrConnectionError("offline")
    with pytest.raises(ArrServiceError, match="radarr.search_existing failed"):
        await service.search_existing("movie", 42)


def test_season_selection_validation_and_labels() -> None:
    assert SeasonSelection(season_number=0).label == "Specials (Season 0)"
    assert SeasonSelection(season_number=3).label == "Season 3"
    assert SeasonSelection(season_number=3).mode == "season"
    assert SeasonSelection(future_seasons=True).label == "Future Seasons"
    assert SeasonSelection(future_seasons=True).mode == "future"

    assert format_season_label("season", 2) == "Season 2"
    assert format_season_label("season", 0) == "Specials (Season 0)"
    assert format_season_label("future", None) == "Future Seasons"
    assert format_season_label(None, None) is None

    with pytest.raises(ValueError):
        SeasonSelection()
    with pytest.raises(ValueError):
        SeasonSelection(season_number=1, future_seasons=True)
    with pytest.raises(ValueError):
        SeasonSelection(season_number=-1)


async def test_search_and_library_parse_seasons_status_and_queue_season() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    sonarr.series.lookup.return_value = [
        {
            "tvdbId": 371980,
            "title": "Severance",
            "year": 2022,
            "status": "continuing",
            "seasons": [
                {
                    "seasonNumber": 0,
                    "monitored": False,
                    "statistics": {
                        "episodeCount": 2,
                        "episodeFileCount": 0,
                        "totalEpisodeCount": 2,
                        "sizeOnDisk": 0,
                    },
                },
                {
                    "seasonNumber": 2,
                    "monitored": True,
                    "statistics": {
                        "episodeCount": 4,
                        "episodeFileCount": 4,
                        "totalEpisodeCount": 10,
                        "sizeOnDisk": 8 * 1024**3,
                    },
                },
                {
                    "seasonNumber": 1,
                    "monitored": True,
                    "statistics": {
                        "episodeCount": 9,
                        "episodeFileCount": 9,
                        "totalEpisodeCount": 9,
                        "sizeOnDisk": 18 * 1024**3,
                    },
                },
            ],
        }
    ]
    sonarr.queue.get.return_value = {
        "totalRecords": 1,
        "records": [
            {
                "id": 91,
                "seriesId": 15,
                "series": {"id": 15, "tvdbId": 371980, "title": "Severance"},
                "episode": {"seasonNumber": 2, "episodeNumber": 5},
                "status": "downloading",
                "size": 2 * 1024**3,
                "sizeleft": 1 * 1024**3,
            }
        ],
    }

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)
    results = await service.search("tv", "Severance")
    assert results[0].series_status == "continuing"
    assert [s.season_number for s in results[0].seasons] == [0, 1, 2]
    assert results[0].seasons[1].is_completed is True
    assert results[0].seasons[2].has_any_file is True
    assert results[0].seasons[2].is_completed is False

    # Season 1 is NOT in queue (Season 2 is), while Season 2 IS in queue
    assert (
        await service.find_in_queue("tv", external_id=371980, season_number=1) is None
    )
    q2 = await service.find_in_queue("tv", external_id=371980, season_number=2)
    assert q2 is not None
    assert q2.season_number == 2
    sonarr.queue.get.assert_awaited_with(
        page=1, page_size=100, includeSeries=True, includeEpisode=True
    )


async def test_add_media_for_specific_season_and_future_seasons() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    sonarr.handler = SimpleNamespace(
        request=AsyncMock(
            return_value={
                "id": 55,
                "tvdbId": 371980,
                "title": "Severance",
                "monitored": True,
                "monitorNewItems": "all",
                "statistics": {"episodeFileCount": 0},
            }
        )
    )
    sonarr.series.add.return_value = {
        "id": 55,
        "tvdbId": 371980,
        "title": "Severance",
        "monitored": True,
        "statistics": {"episodeFileCount": 0},
    }

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)
    raw = {
        "tvdbId": 371980,
        "title": "Severance",
        "status": "continuing",
        "seasons": [
            {"seasonNumber": 1, "monitored": True},
            {"seasonNumber": 2, "monitored": True},
        ],
    }

    await service.add_media(
        "tv", raw, skip_duplicate_check=True, season=SeasonSelection(season_number=2)
    )
    sent_payload = sonarr.series.add.await_args.args[0]
    assert sent_payload["seasons"] == [
        {"seasonNumber": 1, "monitored": False},
        {"seasonNumber": 2, "monitored": True},
    ]
    assert sent_payload["monitorNewItems"] == "none"

    added_future = await service.add_media(
        "tv",
        raw,
        skip_duplicate_check=True,
        season=SeasonSelection(future_seasons=True),
    )
    assert added_future.monitor_new_items == "all"
    sonarr.handler.request.assert_awaited_once()
    post_kwargs = sonarr.handler.request.await_args.kwargs
    assert post_kwargs["method"] == "POST"
    future_payload = post_kwargs["json_data"]
    assert future_payload["seasons"] == [
        {"seasonNumber": 1, "monitored": False},
        {"seasonNumber": 2, "monitored": False},
    ]
    assert future_payload["monitorNewItems"] == "all"
    assert future_payload["addOptions"]["monitor"] == "future"


async def test_request_and_unmonitor_existing_series_seasons() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    existing_raw = {
        "id": 42,
        "tvdbId": 371980,
        "title": "Severance",
        "monitored": True,
        "monitorNewItems": "none",
        "seasons": [
            {"seasonNumber": 1, "monitored": True},
            {"seasonNumber": 2, "monitored": False},
        ],
        "statistics": {"episodeFileCount": 9},
    }
    sonarr.series.get.return_value = existing_raw
    sonarr.series.update.side_effect = lambda data: data

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    updated = await service.request_series_season(42, SeasonSelection(season_number=2))
    assert updated.get_season(2) == SeasonInfo(
        season_number=2,
        monitored=True,
        episode_count=0,
        episode_file_count=0,
        total_episode_count=0,
        size_on_disk_gb=0.0,
    )
    sonarr.command.execute.assert_awaited_once_with(
        "SeasonSearch", seriesId=42, seasonNumber=2
    )

    updated_future = await service.request_series_season(
        42, SeasonSelection(future_seasons=True)
    )
    assert updated_future.monitor_new_items == "all"

    await service.unmonitor_series_season(42, SeasonSelection(season_number=2))
    unmonitored_payload = sonarr.series.update.await_args.args[0]
    assert unmonitored_payload["seasons"][1]["monitored"] is False

    await service.search_existing("tv", 42, season_number=2)
    assert sonarr.command.execute.await_count == 2


async def test_radarr_requester_tagging_on_add_and_multi_user_tag_merge() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.tag.get.return_value = [{"id": 10, "label": "201"}]
    radarr.tag.create.return_value = {"id": 11, "label": "202"}
    radarr.movie.add.return_value = {
        "id": 77,
        "tmdbId": 27205,
        "title": "Inception",
        "year": 2010,
        "monitored": True,
        "hasFile": False,
        "tags": [5, 10],
    }

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    # First requester adds movie -> reuses existing tag 10 ("201") and merges with existing payload tags
    await service.add_media(
        "movie",
        {"tmdbId": 27205, "title": "Inception", "tags": [5]},
        skip_duplicate_check=True,
        requester_id=201,
    )
    radarr.tag.create.assert_not_awaited()
    assert radarr.movie.add.await_args.kwargs["tags"] == [5, 10]

    # Second requester joins existing movie -> creates tag 11 ("202") and keeps tag 10 ("201")
    radarr.movie.get.return_value = {
        "id": 77,
        "tmdbId": 27205,
        "title": "Inception",
        "tags": [10],
    }
    await service.tag_requester("movie", 77, 202)
    radarr.tag.create.assert_awaited_once_with(label="202")
    radarr.movie.update.assert_awaited_once()
    updated_movie = radarr.movie.update.await_args.args[0]
    assert updated_movie["tags"] == [10, 11]

    # Idempotent if user 201 is already tagged
    radarr.movie.update.reset_mock()
    radarr.movie.get.return_value = {
        "id": 77,
        "tmdbId": 27205,
        "title": "Inception",
        "tags": [10, 11],
    }
    await service.tag_requester("movie", 77, 201)
    radarr.movie.update.assert_not_awaited()


async def test_sonarr_requester_tagging_on_add_season_and_multi_user() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    sonarr.tag.get.return_value = [{"id": 20, "label": "201"}]
    sonarr.tag.create.return_value = {"id": 21, "label": "202"}
    sonarr.series.add.return_value = {
        "id": 55,
        "tvdbId": 371980,
        "title": "Severance",
        "monitored": True,
        "tags": [20],
        "statistics": {"episodeFileCount": 0},
    }
    sonarr.series.update.side_effect = lambda data: data

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    # First user adds new TV series for Season 1 -> payload carries tag 20 ("201")
    await service.add_media(
        "tv",
        {
            "tvdbId": 371980,
            "title": "Severance",
            "seasons": [{"seasonNumber": 1, "monitored": True}],
        },
        skip_duplicate_check=True,
        season=SeasonSelection(season_number=1),
        requester_id=201,
    )
    assert sonarr.series.add.await_args.args[0]["tags"] == [20]

    # Second user requests Season 2 on existing series -> merges tag 21 ("202") with 20 ("201")
    sonarr.series.get.return_value = {
        "id": 55,
        "tvdbId": 371980,
        "title": "Severance",
        "monitored": True,
        "tags": [20],
        "seasons": [
            {"seasonNumber": 1, "monitored": True},
            {"seasonNumber": 2, "monitored": False},
        ],
        "statistics": {"episodeFileCount": 9},
    }
    await service.request_series_season(
        55, SeasonSelection(season_number=2), requester_id=202
    )
    updated_series = sonarr.series.update.await_args.args[0]
    assert updated_series["tags"] == [20, 21]

    # Third user joins active download via tag_requester("tv", ...)
    sonarr.tag.create.return_value = {"id": 22, "label": "203"}
    sonarr.series.get.return_value = updated_series
    await service.tag_requester("tv", 55, 203)
    assert sonarr.series.update.await_args.args[0]["tags"] == [20, 21, 22]


async def test_list_tags_tag_label_untag_label_and_library_item_tags() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.tag.get.return_value = [
        {"id": 1, "label": "201"},
        {"id": 2, "label": "Unclaimed"},
    ]
    radarr.movie.get.return_value = [
        {
            "id": 77,
            "tmdbId": 27205,
            "title": "Inception",
            "monitored": True,
            "hasFile": True,
            "tags": [1, 2],
        }
    ]
    sonarr.tag.get.return_value = []
    sonarr.tag.create.return_value = {"id": 9, "label": "unclaimed"}
    sonarr.series.get.return_value = {
        "id": 55,
        "tvdbId": 371980,
        "title": "Severance",
        "monitored": True,
        "tags": [],
        "statistics": {"episodeFileCount": 0},
    }

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    assert await service.list_tags("movie") == {1: "201", 2: "unclaimed"}
    lib_movies = await service.list_library("movie")
    assert lib_movies[0].tags == (1, 2)

    # Remove 'unclaimed' from Radarr movie 77
    radarr.movie.get.return_value = {
        "id": 77,
        "tmdbId": 27205,
        "title": "Inception",
        "tags": [1, 2],
    }
    assert await service.untag_label("movie", 77, "unclaimed") is True
    assert radarr.movie.update.await_args.args[0]["tags"] == [1]
    # Idempotent when tag is absent
    radarr.movie.get.return_value = {
        "id": 77,
        "tmdbId": 27205,
        "title": "Inception",
        "tags": [1],
    }
    assert await service.untag_label("movie", 77, "unclaimed") is False

    # Add 'unclaimed' to Sonarr series 55
    assert await service.tag_label("tv", 55, "unclaimed") is True
    assert sonarr.series.update.await_args.args[0]["tags"] == [9]
    sonarr.series.get.return_value["tags"] = [9]
    assert await service.tag_label("tv", 55, "unclaimed") is False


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


async def test_delete_series_season_keeps_series_when_other_seasons_remain() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    raw_series = {
        "id": 55,
        "tvdbId": 371980,
        "title": "Severance",
        "monitored": True,
        "monitorNewItems": "none",
        "seasons": [
            {
                "seasonNumber": 1,
                "monitored": True,
                "statistics": {
                    "episodeCount": 9,
                    "episodeFileCount": 9,
                    "totalEpisodeCount": 9,
                },
            },
            {
                "seasonNumber": 2,
                "monitored": True,
                "statistics": {
                    "episodeCount": 4,
                    "episodeFileCount": 2,
                    "totalEpisodeCount": 10,
                },
            },
        ],
    }
    sonarr.series.get.return_value = raw_series
    sonarr.series.update.side_effect = lambda payload: payload
    sonarr.queue.get.return_value = {
        "records": [
            {
                "id": 901,
                "seriesId": 55,
                "series": {"id": 55, "tvdbId": 371980, "title": "Severance"},
                "episode": {"seasonNumber": 2},
                "status": "downloading",
                "size": 1000,
                "sizeleft": 500,
            },
            {
                "id": 902,
                "seriesId": 55,
                "series": {"id": 55, "tvdbId": 371980, "title": "Severance"},
                "episode": {"seasonNumber": 1},
                "status": "downloading",
                "size": 1000,
                "sizeleft": 200,
            },
        ],
        "totalRecords": 2,
    }
    sonarr.episode_file.get.return_value = [
        {"id": 301, "seasonNumber": 1},
        {"id": 302, "seasonNumber": 2},
        {"id": 303},  # missing seasonNumber -> resolved via episode.get
    ]
    sonarr.episode.get.return_value = [
        {"id": 1, "seasonNumber": 2, "episodeFileId": 303},
    ]

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)
    series_deleted = await service.delete_series_season(55, 2)

    assert series_deleted is False
    sonarr.queue.delete.assert_awaited_once_with(
        item_id=901, remove_from_client=True, blocklist=False
    )
    deleted_file_ids = [
        call.kwargs["item_id"] for call in sonarr.episode_file.delete.await_args_list
    ]
    assert deleted_file_ids == [302, 303]
    updated_payload = sonarr.series.update.await_args.args[0]
    assert updated_payload["seasons"][1]["monitored"] is False
    assert updated_payload["seasons"][0]["monitored"] is True
    sonarr.series.delete.assert_not_awaited()


async def test_delete_series_season_deletes_series_when_no_seasons_remain() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    sonarr.series.get.return_value = {
        "id": 56,
        "tvdbId": 371981,
        "title": "Miniseries",
        "monitored": True,
        "monitorNewItems": "none",
        "seasons": [
            {
                "seasonNumber": 1,
                "monitored": True,
                "statistics": {
                    "episodeCount": 6,
                    "episodeFileCount": 6,
                    "totalEpisodeCount": 6,
                },
            },
            {
                "seasonNumber": 0,
                "monitored": False,
                "statistics": {
                    "episodeCount": 2,
                    "episodeFileCount": 0,
                    "totalEpisodeCount": 2,
                },
            },
        ],
    }
    sonarr.series.update.side_effect = lambda payload: payload
    sonarr.episode_file.get.return_value = [{"id": 401, "seasonNumber": 1}]

    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)
    series_deleted = await service.delete_series_season(56, 1)

    assert series_deleted is True
    sonarr.episode_file.delete.assert_awaited_once_with(item_id=401)
    sonarr.series.delete.assert_awaited_once_with(
        item_id=56, delete_files=True, add_exclusion=False
    )
