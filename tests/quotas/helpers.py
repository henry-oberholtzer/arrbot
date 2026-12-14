"""Tests for rolling-window quota enforcement and user/admin request tracking."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

from arrbot.config import parse_config


def _make_config(
    tmp_path: Path,
    *,
    window_days: int = 7,
    max_requests: int | None = 3,
    max_gb: float | None = 50.0,
    weighted_requests: bool = False,
):
    quotas: dict = {
        "window_days": window_days,
        "weighted_requests": weighted_requests,
    }
    if max_requests is not None:
        quotas["max_requests"] = max_requests
    if max_gb is not None:
        quotas["max_gb"] = max_gb

    return parse_config(
        {
            "discord": {
                "token": "discord-token",
                "application_id": 1234567890,
                "admin_user_ids": [100],
                "admin_role_ids": [500],
            },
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
            "quotas": quotas,
            "database": {"path": str(tmp_path / "quotas.db")},
        }
    )


def _make_user(user_id: int, name: str = "alice", role_ids: tuple[int, ...] = ()):
    return SimpleNamespace(
        id=user_id,
        name=name,
        roles=[SimpleNamespace(id=r) for r in role_ids],
    )


def _make_interaction(user) -> SimpleNamespace:
    response = SimpleNamespace()
    response._done = False

    async def _defer(*, ephemeral: bool = False):
        response._done = True

    async def _send_message(*args, **kwargs):
        response._done = True

    response.is_done = lambda: response._done
    response.defer = AsyncMock(side_effect=_defer)
    response.send_message = AsyncMock(side_effect=_send_message)
    return SimpleNamespace(
        user=user,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )
