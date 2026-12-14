"""Unit tests for the Radarr and Sonarr service layer with mocked pyarr clients."""

from __future__ import annotations

import pytest
from pyarr.exceptions import PyarrConnectionError, PyarrRecordNotFound

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    DuplicateMediaError,
    parse_arr_url,
)
from arrbot.config import parse_config

from .helpers import _make_mock_radarr, _make_mock_sonarr, _test_config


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
