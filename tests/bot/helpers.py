"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from arrbot.arr_service import (
    DuplicateCheckResult,
    StatusOverview,
)
from arrbot.config import parse_config


def _make_config(
    tmp_path: Path,
    *,
    guild_id: int | None = 999,
    notification_channel_id: int | None = None,
    admin_channel_id: int | None = None,
    admin_role_ids: tuple[int, ...] = (500,),
    require_for_requests: bool = False,
    require_for_deletions: bool = False,
    max_requests: int | None = 5,
    max_gb: float | None = 50.0,
    window_days: int = 7,
    weighted_requests: bool = False,
    radarr_request_label: str | None = None,
    sonarr_request_label: str | None = None,
    include_radarr: bool = True,
    include_sonarr: bool = True,
    text: dict[str, Any] | None = None,
):
    data: dict = {
        "discord": {
            "token": "discord-token",
            "application_id": 1234567890,
            "admin_user_ids": [100],
            "admin_role_ids": list(admin_role_ids),
        },
        "approvals": {
            "require_for_requests": require_for_requests,
            "require_for_deletions": require_for_deletions,
        },
        "quotas": {
            "window_days": window_days,
            "weighted_requests": weighted_requests,
        },
        "database": {"path": str(tmp_path / "bot_test.db")},
    }
    if include_radarr:
        data["radarr"] = {
            "url": "http://radarr.local:7878",
            "api_key": "r-key",
            "root_folder": "/movies",
        }
        if radarr_request_label is not None:
            data["radarr"]["request_label"] = radarr_request_label
    if include_sonarr:
        data["sonarr"] = {
            "url": "http://sonarr.local:8989",
            "api_key": "s-key",
            "root_folder": "/tv",
        }
        if sonarr_request_label is not None:
            data["sonarr"]["request_label"] = sonarr_request_label
    if guild_id is not None:
        data["discord"]["guild_id"] = guild_id
    if notification_channel_id is not None:
        data["discord"]["notification_channel_id"] = notification_channel_id
    if admin_channel_id is not None:
        data["discord"]["admin_channel_id"] = admin_channel_id
    if max_requests is not None:
        data["quotas"]["max_requests"] = max_requests
    if max_gb is not None:
        data["quotas"]["max_gb"] = max_gb
    if text is not None:
        data["text"] = text
    return parse_config(data)


def _make_user(user_id: int, name: str = "tester", role_ids: tuple[int, ...] = ()):
    roles = [SimpleNamespace(id=rid) for rid in role_ids]
    user = SimpleNamespace(id=user_id, name=name, roles=roles)
    return user


def _make_interaction(
    user,
    *,
    command_name: str = "test",
    channel_id: int | None = None,
    guild: Any | None = None,
) -> SimpleNamespace:
    response = SimpleNamespace()
    response._done = False

    async def _defer(*, ephemeral: bool = False):
        response._done = True

    async def _send_message(*args, **kwargs):
        response._done = True

    async def _edit_message(*args, **kwargs):
        response._done = True

    response.is_done = lambda: response._done
    response.defer = AsyncMock(side_effect=_defer)
    response.send_message = AsyncMock(side_effect=_send_message)
    response.edit_message = AsyncMock(side_effect=_edit_message)

    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        user=user,
        channel_id=channel_id,
        guild=guild,
        response=response,
        followup=followup,
        delete_original_response=AsyncMock(),
        command=SimpleNamespace(name=command_name),
    )


def _make_mock_arr() -> SimpleNamespace:
    return SimpleNamespace(
        search=AsyncMock(return_value=[]),
        check_duplicate=AsyncMock(return_value=DuplicateCheckResult()),
        add_media=AsyncMock(),
        tag_requester=AsyncMock(),
        list_tags=AsyncMock(return_value={}),
        tag_label=AsyncMock(return_value=True),
        untag_label=AsyncMock(return_value=True),
        get_queue=AsyncMock(return_value=[]),
        request_series_season=AsyncMock(),
        unmonitor_series_season=AsyncMock(),
        search_existing=AsyncMock(),
        list_library=AsyncMock(return_value=[]),
        find_in_library=AsyncMock(return_value=None),
        delete_media=AsyncMock(),
        delete_series_season=AsyncMock(return_value=False),
        get_status_overview=AsyncMock(
            return_value=StatusOverview(incomplete=[], completed=[])
        ),
        find_in_queue=AsyncMock(return_value=None),
        remove_from_queue=AsyncMock(),
        resolve_quality_profiles=AsyncMock(return_value={}),
        close=AsyncMock(),
    )
