"""Tests for background polling state transitions, notifications, and error resilience."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from arrbot.arr_service import (
    ArrServiceError,
    HistoryItem,
    LibraryItem,
    QueueItem,
)
from arrbot.bot import ArrBot
from arrbot.config import parse_config
from arrbot.db import Database, RequestStatus
from arrbot.poller import DownloadPoller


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


async def test_poll_once_transitions_approved_to_downloading_then_completed(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=0.0,
            status=RequestStatus.APPROVED,
        )
        # Unrelated pending_approval should never be polled or completed
        pending_req = await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Dune",
            external_id=438631,
            status=RequestStatus.PENDING_APPROVAL,
        )

        channel = SimpleNamespace(id=8888, send=AsyncMock())
        bot = _make_bot_stub(channel=channel)
        arr = SimpleNamespace(
            get_queue=AsyncMock(
                return_value=[
                    QueueItem(
                        media_type="movie",
                        queue_id=1,
                        arr_id=77,
                        external_id=27205,
                        title="Inception",
                        status="downloading",
                        tracked_download_status="ok",
                        tracked_download_state="downloading",
                        size_gb=12.0,
                        sizeleft_gb=6.0,
                        progress_percent=50.0,
                        timeleft="00:05:00",
                    )
                ]
            ),
            list_library=AsyncMock(
                return_value=[
                    LibraryItem(
                        media_type="movie",
                        arr_id=77,
                        external_id=27205,
                        title="Inception",
                        year=2010,
                        size_on_disk_gb=0.0,
                        monitored=True,
                        has_file=False,
                    )
                ]
            ),
            get_history=AsyncMock(return_value=[]),
        )

        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        # Tick 1: still in active queue -> transitions APPROVED -> DOWNLOADING, no notification
        completed_1 = await poller.poll_once()
        assert completed_1 == 0
        channel.send.assert_not_awaited()
        mid_req = await db.get_request(req.id)
        assert mid_req is not None
        assert mid_req.status == RequestStatus.DOWNLOADING
        assert mid_req.arr_id == 77

        # Tick 2: no longer in queue and library has file -> COMPLETED + notification
        arr.get_queue.return_value = []
        arr.list_library.return_value = [
            LibraryItem(
                media_type="movie",
                arr_id=77,
                external_id=27205,
                title="Inception",
                year=2010,
                size_on_disk_gb=12.4,
                monitored=True,
                has_file=True,
            )
        ]

        completed_2 = await poller.poll_once()
        assert completed_2 == 1
        channel.send.assert_awaited_once()
        msg = channel.send.await_args.args[0]
        assert "<@201>" in msg
        assert "Inception" in msg

        done_req = await db.get_request(req.id)
        assert done_req is not None
        assert done_req.status == RequestStatus.COMPLETED
        assert done_req.size_gb == pytest.approx(12.4)

        still_pending = await db.get_request(pending_req.id)
        assert still_pending is not None
        assert still_pending.status == RequestStatus.PENDING_APPROVAL

        # Tick 3: duplicate-notification prevention
        completed_3 = await poller.poll_once()
        assert completed_3 == 0
        assert channel.send.await_count == 1


async def test_poll_once_transitions_pending_to_downloading_when_queued(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=77,
            size_gb=12.0,
            status=RequestStatus.PENDING,
        )
        bot = _make_bot_stub(channel=SimpleNamespace(id=8888, send=AsyncMock()))
        arr = SimpleNamespace(
            get_queue=AsyncMock(return_value=[]),
            list_library=AsyncMock(
                return_value=[
                    LibraryItem(
                        media_type="movie",
                        arr_id=77,
                        external_id=27205,
                        title="Inception",
                        year=2010,
                        size_on_disk_gb=0.0,
                        monitored=True,
                        has_file=False,
                    )
                ]
            ),
            get_history=AsyncMock(return_value=[]),
        )
        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        # Not in queue and no file -> remains PENDING
        assert await poller.poll_once() == 0
        assert (await db.get_request(req.id)).status == RequestStatus.PENDING  # type: ignore[union-attr]

        # Appears in queue -> transitions PENDING -> DOWNLOADING
        arr.get_queue.return_value = [
            QueueItem(
                media_type="movie",
                queue_id=1,
                arr_id=77,
                external_id=27205,
                title="Inception",
                status="downloading",
                tracked_download_status="ok",
                tracked_download_state="downloading",
                size_gb=12.0,
                sizeleft_gb=8.0,
                progress_percent=33.0,
                timeleft="00:10:00",
            )
        ]
        assert await poller.poll_once() == 0
        assert (await db.get_request(req.id)).status == RequestStatus.DOWNLOADING  # type: ignore[union-attr]


async def test_poll_once_detects_completion_via_imported_history_and_dm_fallback(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=55,
            size_gb=18.0,
            status=RequestStatus.DOWNLOADING,
        )

        # Notification channel send fails -> falls back to DM
        channel = SimpleNamespace(
            id=8888,
            send=AsyncMock(side_effect=discord.Forbidden(MagicMock(), "missing perms")),
        )
        user = SimpleNamespace(id=201, send=AsyncMock())
        bot = _make_bot_stub(channel=channel, user=user)
        arr = SimpleNamespace(
            get_queue=AsyncMock(return_value=[]),
            list_library=AsyncMock(return_value=[]),
            get_history=AsyncMock(
                return_value=[
                    HistoryItem(
                        media_type="tv",
                        history_id=900,
                        arr_id=55,
                        title="Severance",
                        event_type="downloadFolderImported",
                        date="2026-12-08T21:00:00Z",
                    )
                ]
            ),
        )

        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]
        completed = await poller.poll_once()

        assert completed == 1
        channel.send.assert_awaited_once()
        user.send.assert_awaited_once()
        assert "Severance" in user.send.await_args.args[0]
        updated = await db.get_request(req.id)
        assert updated is not None
        assert updated.status == RequestStatus.COMPLETED


async def test_poll_once_is_resilient_when_one_service_fails(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=None)
    async with Database(cfg.database.path) as db:
        movie_req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Arrival",
            external_id=329865,
            arr_id=10,
            status=RequestStatus.DOWNLOADING,
        )
        tv_req = await db.create_request(
            user_id=202,
            username="bob",
            media_type="tv",
            title="Dark",
            external_id=332179,
            arr_id=20,
            status=RequestStatus.DOWNLOADING,
        )

        bob = SimpleNamespace(id=202, send=AsyncMock())
        bot = _make_bot_stub(channel=None, user=bob)

        async def _get_queue(media_type: str, *, include_completed: bool = False):
            if media_type == "movie":
                raise ArrServiceError("radarr", "get_queue", "radarr offline")
            return []

        async def _list_library(media_type: str):
            return [
                LibraryItem(
                    media_type="tv",
                    arr_id=20,
                    external_id=332179,
                    title="Dark",
                    year=2017,
                    size_on_disk_gb=22.0,
                    monitored=True,
                    has_file=True,
                )
            ]

        arr = SimpleNamespace(
            get_queue=AsyncMock(side_effect=_get_queue),
            list_library=AsyncMock(side_effect=_list_library),
            get_history=AsyncMock(return_value=[]),
        )

        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        with caplog.at_level(logging.ERROR, logger="arrbot"):
            completed = await poller.poll_once()

        # Sonarr still succeeded despite Radarr failure
        assert completed == 1
        assert (await db.get_request(movie_req.id)).status == RequestStatus.DOWNLOADING  # type: ignore[union-attr]
        assert (await db.get_request(tv_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
        bob.send.assert_awaited_once()
        assert any("radarr" in rec.getMessage() for rec in caplog.records)


async def test_bot_on_ready_starts_and_close_stops_poller(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, interval_seconds=60)
    db = Database(cfg.database.path)
    await db.initialize()
    arr = SimpleNamespace(
        get_queue=AsyncMock(return_value=[]),
        list_library=AsyncMock(return_value=[]),
        get_history=AsyncMock(return_value=[]),
        close=AsyncMock(),
    )
    bot = ArrBot(cfg, db=db, arr=arr)  # type: ignore[arg-type]
    try:
        assert bot.poller.is_running() is False
        await bot.on_ready()
        assert bot.poller.is_running() is True
    finally:
        await bot.close()
        assert bot.poller.is_running() is False
