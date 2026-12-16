"""Unit tests for Radarr and Sonarr quality profile resolution, caching, and errors."""

from __future__ import annotations

import pytest
from pyarr.exceptions import PyarrError

from arrbot.arr_service import ArrService, ArrServiceError, QualityProfile
from arrbot.config import parse_config

from .helpers import _make_mock_radarr, _make_mock_sonarr


def _make_cfg(radarr_profile: str | int, sonarr_profile: str | int):
    return parse_config(
        {
            "discord": {"token": "token", "application_id": 1234567890},
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
                "quality_profile": radarr_profile,
            },
            "sonarr": {
                "url": "https://sonarr.local",
                "api_key": "s-key",
                "root_folder": "/tv",
                "quality_profile": sonarr_profile,
            },
        }
    )


async def test_resolve_quality_profiles_matches_exact_case_insensitive_and_id(
    caplog: pytest.LogCaptureFixture,
) -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.quality_profile.get.return_value = [
        {"id": 1, "name": "Any"},
        {"id": 4, "name": "HD-1080p"},
        {"id": 5, "name": "Ultra-HD"},
    ]
    sonarr.quality_profile.get.return_value = [
        {"id": 1, "name": "Any"},
        {"id": 7, "name": "WEB-1080p"},
    ]

    # Radarr matches case-insensitively by name; Sonarr falls back to integer ID 7
    service = ArrService(
        _make_cfg("hd-1080p", "7"),
        radarr_client=radarr,
        sonarr_client=sonarr,
    )

    with caplog.at_level("INFO", logger="arrbot"):
        resolved = await service.resolve_quality_profiles()

    assert resolved == {
        "movie": QualityProfile(id=4, name="HD-1080p"),
        "tv": QualityProfile(id=7, name="WEB-1080p"),
    }
    messages = [rec.getMessage() for rec in caplog.records]
    assert any(
        "radarr quality profile 'HD-1080p' (id=4, configured='hd-1080p')" in m
        for m in messages
    )
    assert any(
        "sonarr quality profile 'WEB-1080p' (id=7, configured='7')" in m
        for m in messages
    )


async def test_resolve_quality_profile_prefers_literal_name_over_numeric_id() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.quality_profile.get.return_value = [
        {"id": 4, "name": "HD-1080p"},
        {"id": 9, "name": "4"},
    ]
    sonarr.quality_profile.get.return_value = [{"id": 1, "name": "Any"}]

    service = ArrService(
        _make_cfg("4", "Any"),
        radarr_client=radarr,
        sonarr_client=sonarr,
    )

    movie_profile = await service.resolve_quality_profile("movie")
    assert movie_profile == QualityProfile(id=9, name="4")


async def test_resolve_quality_profile_caches_for_add_media() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.quality_profile.get.return_value = [{"id": 6, "name": "Ultra-HD"}]
    radarr.movie.add.return_value = {
        "id": 101,
        "tmdbId": 438631,
        "title": "Dune",
        "year": 2021,
        "monitored": True,
        "hasFile": False,
    }

    service = ArrService(
        _make_cfg("Ultra-HD", "1"),
        radarr_client=radarr,
        sonarr_client=sonarr,
    )

    await service.resolve_quality_profile("movie")
    await service.add_media(
        "movie", {"tmdbId": 438631, "title": "Dune"}, skip_duplicate_check=True
    )
    await service.add_media(
        "movie", {"tmdbId": 438631, "title": "Dune"}, skip_duplicate_check=True
    )

    radarr.quality_profile.get.assert_awaited_once()
    assert radarr.movie.add.await_count == 2
    assert radarr.movie.add.await_args.kwargs["quality_profile_id"] == 6


async def test_resolve_quality_profile_raises_when_missing_or_api_fails() -> None:
    radarr = _make_mock_radarr()
    sonarr = _make_mock_sonarr()
    radarr.quality_profile.get.return_value = [
        {"id": 1, "name": "Any"},
        {"id": 4, "name": "HD-1080p"},
    ]

    service = ArrService(
        _make_cfg("4K-Remux", "999"),
        radarr_client=radarr,
        sonarr_client=sonarr,
    )

    with pytest.raises(ArrServiceError) as exc_info:
        await service.resolve_quality_profile("movie")
    assert exc_info.value.service == "radarr"
    assert exc_info.value.operation == "resolve_quality_profile"
    assert "4K-Remux" in str(exc_info.value)
    assert "'HD-1080p' (id=4)" in str(exc_info.value)

    sonarr.quality_profile.get.return_value = [{"id": 1, "name": "Any"}]
    with pytest.raises(ArrServiceError, match="999"):
        await service.resolve_quality_profile("tv")

    radarr.quality_profile.get.side_effect = PyarrError("connection refused")
    with pytest.raises(ArrServiceError, match="connection refused"):
        await service.resolve_quality_profile("movie")
