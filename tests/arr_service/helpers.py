"""Unit tests for the Radarr and Sonarr service layer with mocked pyarr clients."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

from arrbot.config import parse_config


def _test_config():
    return parse_config(
        {
            "discord": {"token": "token", "application_id": 1234567890},
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
                "quality_profile": "HD-1080p",
            },
            "sonarr": {
                "url": "https://sonarr.local",
                "api_key": "s-key",
                "root_folder": "/tv",
                "quality_profile": 7,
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
        quality_profile=SimpleNamespace(
            get=AsyncMock(
                return_value=[
                    {"id": 1, "name": "Any"},
                    {"id": 4, "name": "HD-1080p"},
                ]
            ),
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
        quality_profile=SimpleNamespace(
            get=AsyncMock(
                return_value=[
                    {"id": 1, "name": "Any"},
                    {"id": 7, "name": "HD-1080p"},
                ]
            ),
        ),
        __aexit__=AsyncMock(return_value=None),
    )
