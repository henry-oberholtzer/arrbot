"""Tests for background polling state transitions, notifications, and error resilience."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from arrbot.config import parse_config


def _make_config(
    tmp_path: Path,
    *,
    notification_channel_id: int | None = 8888,
    interval_seconds: int = 30,
):
    discord_cfg: dict = {
        "token": "discord-token",
        "application_id": 1234567890,
        "admin_user_ids": [100],
    }
    if notification_channel_id is not None:
        discord_cfg["notification_channel_id"] = notification_channel_id

    return parse_config(
        {
            "discord": discord_cfg,
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
            },
            "sonarr": {
                "url": "http://sonarr.local:8989",
                "api_key": "s-key",
                "root_folder": "/tv",
            },
            "polling": {"interval_seconds": interval_seconds},
            "database": {"path": str(tmp_path / "poller.db")},
        }
    )


def _make_bot_stub(channel=None, user=None) -> SimpleNamespace:
    return SimpleNamespace(
        get_channel=MagicMock(return_value=channel),
        fetch_channel=AsyncMock(return_value=channel),
        get_user=MagicMock(return_value=user),
        fetch_user=AsyncMock(return_value=user),
    )
