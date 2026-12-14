"""Unit tests for the Radarr and Sonarr service layer with mocked pyarr clients."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    SeasonInfo,
    SeasonSelection,
    format_season_label,
)

from .helpers import _make_mock_radarr, _make_mock_sonarr, _test_config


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


async def test_future_seasons_rejected_for_ended_sonarr_series() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    sonarr.series.get.return_value = {
        "id": 42,
        "tvdbId": 371980,
        "title": "Completed Show",
        "status": "ended",
        "monitored": True,
        "monitorNewItems": "all",
        "seasons": [{"seasonNumber": 1, "monitored": True}],
    }
    service = ArrService(_test_config(), radarr_client=radarr, sonarr_client=sonarr)

    with pytest.raises(ArrServiceError, match="has ended"):
        await service.add_media(
            "tv",
            {"tvdbId": 371980, "title": "Completed Show", "status": "ended"},
            skip_duplicate_check=True,
            season=SeasonSelection(future_seasons=True),
        )
    sonarr.series.add.assert_not_awaited()

    with pytest.raises(ArrServiceError, match="has ended"):
        await service.request_series_season(
            42, SeasonSelection(future_seasons=True), requester_id=201
        )
    sonarr.series.update.assert_not_awaited()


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
