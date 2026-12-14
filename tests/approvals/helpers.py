"""Tests for the admin approval workflow, persistent views, and notifications."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from arrbot.arr_service import (
    DuplicateCheckResult,
)
from arrbot.config import parse_config


def _make_config(
    tmp_path: Path,
    *,
    notification_channel_id: int | None = 8888,
    alerts_channel_id: int | None = None,
    deletion_request_channel_id: int | None = None,
):
    discord_cfg: dict = {
        "token": "discord-token",
        "application_id": 1234567890,
        "guild_id": 999,
        "admin_user_ids": [100],
        "admin_role_ids": [500],
    }
    if notification_channel_id is not None:
        discord_cfg["notification_channel_id"] = notification_channel_id
    if alerts_channel_id is not None:
        discord_cfg["alerts_channel_id"] = alerts_channel_id
    if deletion_request_channel_id is not None:
        discord_cfg["deletion_request_channel_id"] = deletion_request_channel_id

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
            "approvals": {
                "require_for_requests": True,
                "require_for_deletions": True,
            },
            "database": {"path": str(tmp_path / "approvals.db")},
        }
    )


def _make_user(user_id: int, name: str = "user", role_ids: tuple[int, ...] = ()):
    return SimpleNamespace(
        id=user_id,
        name=name,
        roles=[SimpleNamespace(id=r) for r in role_ids],
        send=AsyncMock(),
    )


def _make_interaction(user) -> SimpleNamespace:
    response = SimpleNamespace()
    response._done = False

    async def _edit_message(*args, **kwargs):
        response._done = True

    async def _send_message(*args, **kwargs):
        response._done = True

    response.is_done = lambda: response._done
    response.edit_message = AsyncMock(side_effect=_edit_message)
    response.send_message = AsyncMock(side_effect=_send_message)
    return SimpleNamespace(
        user=user,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )


def _make_mock_arr() -> SimpleNamespace:
    return SimpleNamespace(
        search=AsyncMock(return_value=[]),
        check_duplicate=AsyncMock(return_value=DuplicateCheckResult()),
        add_media=AsyncMock(),
        tag_requester=AsyncMock(),
        request_series_season=AsyncMock(),
        search_existing=AsyncMock(),
        find_in_library=AsyncMock(return_value=None),
        delete_media=AsyncMock(),
        delete_series_season=AsyncMock(return_value=False),
        close=AsyncMock(),
    )
