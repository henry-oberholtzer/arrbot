"""Unit tests for single-service (Radarr-only and Sonarr-only) ArrService behavior."""

from __future__ import annotations

import pytest

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    QualityProfile,
    SeasonSelection,
)
from arrbot.config import parse_config

from .helpers import _make_mock_radarr, _make_mock_sonarr


def _radarr_only_config():
    return parse_config(
        {
            "discord": {"token": "token", "application_id": 1234567890},
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
                "quality_profile": "HD-1080p",
            },
        }
    )


def _sonarr_only_config():
    return parse_config(
        {
            "discord": {"token": "token", "application_id": 1234567890},
            "sonarr": {
                "url": "https://sonarr.local",
                "api_key": "s-key",
                "root_folder": "/tv",
                "quality_profile": "HD-1080p",
            },
        }
    )


async def test_radarr_only_arr_service_scopes_operations_and_rejects_tv() -> None:
    radarr = _make_mock_radarr()
    radarr.movie.get.return_value = [
        {
            "id": 10,
            "tmdbId": 27205,
            "title": "Inception",
            "year": 2010,
            "monitored": True,
            "hasFile": True,
            "sizeOnDisk": 10 * 1024**3,
        }
    ]
    service = ArrService(_radarr_only_config(), radarr_client=radarr)

    assert service._target_media_types(None) == ("movie",)
    profiles = await service.resolve_quality_profiles()
    assert profiles == {"movie": QualityProfile(id=4, name="HD-1080p")}

    overview = await service.get_status_overview()
    assert len(overview.completed) == 1
    assert overview.completed[0].title == "Inception"

    with pytest.raises(ArrServiceError, match="Sonarr is not configured"):
        await service.search("tv", "Severance")
    with pytest.raises(ArrServiceError, match="Sonarr is not configured"):
        await service.request_series_season(1, SeasonSelection(season_number=1))

    await service.close()
    radarr.__aexit__.assert_awaited_once()


async def test_sonarr_only_arr_service_scopes_operations_and_rejects_movie() -> None:
    sonarr = _make_mock_sonarr()
    sonarr.series.get.return_value = [
        {
            "id": 20,
            "tvdbId": 371980,
            "title": "Severance",
            "year": 2022,
            "monitored": True,
            "statistics": {"episodeFileCount": 9, "sizeOnDisk": 20 * 1024**3},
        }
    ]
    service = ArrService(_sonarr_only_config(), sonarr_client=sonarr)

    assert service._target_media_types(None) == ("tv",)
    profiles = await service.resolve_quality_profiles()
    assert profiles == {"tv": QualityProfile(id=7, name="HD-1080p")}

    overview = await service.get_status_overview()
    assert len(overview.completed) == 1
    assert overview.completed[0].title == "Severance"

    with pytest.raises(ArrServiceError, match="Radarr is not configured"):
        await service.search("movie", "Inception")

    await service.close()
    sonarr.__aexit__.assert_awaited_once()
