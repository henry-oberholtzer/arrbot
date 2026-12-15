"""Tests for background polling state transitions, notifications, and error resilience."""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from arrbot.arr_service import (
    HistoryItem,
    LibraryItem,
    MediaSearchResult,
    QueueItem,
    SeasonInfo,
)
from arrbot.db import Database, RequestStatus
from arrbot.poller import DownloadPoller
from arrbot.views import build_completion_embed

from .helpers import _make_bot_stub, _make_config


async def test_poll_once_sends_poster_embed_from_library_or_lookup_and_handles_missing_poster(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        # TV series without req.poster_url -> resolves from LibraryItem.poster_url
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=55,
            size_gb=18.0,
            status=RequestStatus.DOWNLOADING,
        )
        # Movie with neither req.poster_url nor LibraryItem -> falls back to arr.search
        await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Arrival",
            external_id=329865,
            arr_id=66,
            size_gb=11.0,
            status=RequestStatus.DOWNLOADING,
        )
        # Movie with no poster anywhere -> embed still sent without image
        await db.create_request(
            user_id=203,
            username="carol",
            media_type="movie",
            title="Indie Film",
            external_id=999001,
            arr_id=77,
            size_gb=4.0,
            status=RequestStatus.DOWNLOADING,
        )

        channel = SimpleNamespace(id=8888, send=AsyncMock())
        bot = _make_bot_stub(channel=channel)

        async def _list_library(media_type: str):
            if media_type == "tv":
                return [
                    LibraryItem(
                        media_type="tv",
                        arr_id=55,
                        external_id=371980,
                        title="Severance",
                        year=2022,
                        size_on_disk_gb=18.0,
                        monitored=True,
                        has_file=True,
                        poster_url="https://img/severance.jpg",
                        overview="Mark leads a team of office workers whose memories have been surgically divided.",
                    )
                ]
            return [
                LibraryItem(
                    media_type="movie",
                    arr_id=77,
                    external_id=999001,
                    title="Indie Film",
                    year=2025,
                    size_on_disk_gb=4.0,
                    monitored=True,
                    has_file=True,
                    poster_url=None,
                )
            ]

        async def _get_history(media_type: str, event_type: str | None = None):
            if media_type == "movie":
                return [
                    HistoryItem(
                        media_type="movie",
                        history_id=1,
                        arr_id=66,
                        title="Arrival",
                        event_type="downloadFolderImported",
                        date="2026-12-10T10:00:00Z",
                    )
                ]
            return []

        async def _search(media_type: str, query: str, *, limit: int = 10):
            if query == "Arrival":
                return [
                    MediaSearchResult(
                        media_type="movie",
                        external_id=329865,
                        title="Arrival",
                        year=2016,
                        overview=(
                            "Taking place after alien crafts land around the world, an expert "
                            "linguist is recruited by the military to determine whether they come "
                            "in peace or are a threat as global tensions escalate and nations "
                            "prepare for conflict while she races against time to decipher their "
                            "complex visual language and prevent worldwide catastrophe."
                        ),
                        poster_url="https://img/arrival.jpg",
                        estimated_size_gb=11.0,
                        in_library=True,
                        arr_id=66,
                        raw={},
                    )
                ]
            return []

        arr = SimpleNamespace(
            get_queue=AsyncMock(return_value=[]),
            list_library=AsyncMock(side_effect=_list_library),
            get_history=AsyncMock(side_effect=_get_history),
            search=AsyncMock(side_effect=_search),
        )

        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]
        completed = await poller.poll_once()

        assert completed == 3
        assert channel.send.await_count == 3

        sent_by_mention = {
            call.args[0].split()[-1]: call.kwargs["embed"]
            for call in channel.send.await_args_list
        }
        assert sent_by_mention["<@201>"].image.url == "https://img/severance.jpg"
        assert (
            sent_by_mention["<@201>"].url
            == "https://www.thetvdb.com/dereferrer/series/371980"
        )
        assert (
            sent_by_mention["<@201>"].description
            == "Mark leads a team of office workers whose memories have been surgically divided."
        )
        assert sent_by_mention["<@202>"].image.url == "https://img/arrival.jpg"
        assert (
            sent_by_mention["<@202>"].url == "https://www.themoviedb.org/movie/329865"
        )
        arrival_desc = sent_by_mention["<@202>"].description
        assert arrival_desc is not None
        assert len(arrival_desc) == 280
        assert arrival_desc.endswith("…")
        assert sent_by_mention["<@203>"].image.url is None
        assert sent_by_mention["<@203>"].title == "Indie Film (2025)"
        assert (
            sent_by_mention["<@203>"].url == "https://www.themoviedb.org/movie/999001"
        )
        assert sent_by_mention["<@203>"].description is None
        for sent_embed in sent_by_mention.values():
            assert sent_embed.fields == []


async def test_poll_once_notifies_multiple_requesters_in_single_message(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        req1 = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=77,
            size_gb=12.0,
            status=RequestStatus.DOWNLOADING,
            poster_url="https://img/inception.jpg",
        )
        req2 = await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=77,
            size_gb=12.0,
            status=RequestStatus.PENDING,
        )

        channel = SimpleNamespace(id=8888, send=AsyncMock())
        bot = _make_bot_stub(channel=channel)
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
                        size_on_disk_gb=12.0,
                        monitored=True,
                        has_file=True,
                        poster_url="https://img/inception.jpg",
                    )
                ]
            ),
            get_history=AsyncMock(return_value=[]),
        )

        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]
        completed = await poller.poll_once()

        assert completed == 2
        channel.send.assert_awaited_once()
        sent_text = channel.send.await_args.args[0]
        assert "<@201> <@202>" in sent_text
        assert "Inception" in sent_text
        embed: discord.Embed = channel.send.await_args.kwargs["embed"]
        assert embed.fields == []
        assert (await db.get_request(req1.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
        assert (await db.get_request(req2.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]

        # Subsequent poll does not re-notify
        assert await poller.poll_once() == 0
        channel.send.assert_awaited_once()


def test_build_completion_embed_links_external_ids_and_truncates_description() -> None:
    completed_at = datetime(2026, 12, 10, 22, 30, 0, tzinfo=UTC)
    movie_embed = build_completion_embed(
        title="Inception",
        media_type="movie",
        external_id=27205,
        year=2010,
        description="A thief enters dreams.",
        completed_at=completed_at,
    )
    assert movie_embed.title == "Inception (2010)"
    assert movie_embed.url == "https://www.themoviedb.org/movie/27205"
    assert movie_embed.description == "A thief enters dreams."
    assert movie_embed.fields == []
    assert movie_embed.footer.text == "Completed"
    assert movie_embed.timestamp == completed_at

    long_desc = "x" * 350
    tv_embed = build_completion_embed(
        title="Severance",
        media_type="tv",
        external_id=371980,
        description=long_desc,
    )
    assert tv_embed.title == "Severance"
    assert tv_embed.url == "https://www.thetvdb.com/dereferrer/series/371980"
    assert tv_embed.description == ("x" * 279) + "…"
    assert len(tv_embed.description) == 280
    assert tv_embed.fields == []
    assert tv_embed.footer.text == "Completed"
    assert tv_embed.timestamp is not None
    assert tv_embed.timestamp.tzinfo == UTC

    no_id_embed = build_completion_embed(
        title="Unknown",
        media_type="movie",
        external_id=0,
        description="   ",
    )
    assert no_id_embed.url is None
    assert no_id_embed.description is None


async def test_poll_once_tv_season_two_stage_notifications(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            status=RequestStatus.PENDING,
            season_mode="season",
            season_number=2,
        )
        channel = SimpleNamespace(id=8888, send=AsyncMock())
        bot = _make_bot_stub(channel=channel)

        # Season 1 is already 9/9 complete, Season 2 has 1/10 downloaded and Ep 2 in queue
        arr = SimpleNamespace(
            get_queue=AsyncMock(
                return_value=[
                    QueueItem(
                        media_type="tv",
                        queue_id=1,
                        arr_id=15,
                        external_id=371980,
                        title="Severance S02E02",
                        status="downloading",
                        tracked_download_status="ok",
                        tracked_download_state="downloading",
                        size_gb=1.0,
                        sizeleft_gb=0.5,
                        progress_percent=50.0,
                        timeleft="00:05:00",
                        season_number=2,
                    )
                ]
            ),
            list_library=AsyncMock(
                return_value=[
                    LibraryItem(
                        media_type="tv",
                        arr_id=15,
                        external_id=371980,
                        title="Severance",
                        year=2022,
                        size_on_disk_gb=20.0,
                        monitored=True,
                        has_file=True,
                        seasons=(
                            SeasonInfo(1, True, 9, 9, 9, 18.0),
                            SeasonInfo(2, True, 1, 1, 10, 2.0),
                        ),
                    )
                ]
            ),
            get_history=AsyncMock(return_value=[]),
        )
        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        # Poll 1: First episode downloaded -> notify once, keep active (DOWNLOADING)
        assert await poller.poll_once() == 0
        channel.send.assert_awaited_once()
        first_msg = channel.send.await_args.args[0]
        assert "first episode" in first_msg.lower()
        assert "Season 2" in first_msg
        assert "<@201>" in first_msg
        mid = await db.get_request(req.id)
        assert mid is not None
        assert mid.status == RequestStatus.DOWNLOADING
        assert mid.first_episode_notified is True

        # Poll 2: More episodes downloaded (5/10), still incomplete -> no duplicate alert
        arr.list_library.return_value = [
            LibraryItem(
                media_type="tv",
                arr_id=15,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=28.0,
                monitored=True,
                has_file=True,
                seasons=(
                    SeasonInfo(1, True, 9, 9, 9, 18.0),
                    SeasonInfo(2, True, 5, 5, 10, 10.0),
                ),
            )
        ]
        assert await poller.poll_once() == 0
        assert channel.send.await_count == 1

        # Poll 3: All 10/10 episodes gathered and queue empty -> COMPLETED + completion embed
        arr.get_queue.return_value = []
        arr.list_library.return_value = [
            LibraryItem(
                media_type="tv",
                arr_id=15,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=38.0,
                monitored=True,
                has_file=True,
                seasons=(
                    SeasonInfo(1, True, 9, 9, 9, 18.0),
                    SeasonInfo(2, True, 10, 10, 10, 20.0),
                ),
            )
        ]
        assert await poller.poll_once() == 1
        assert channel.send.await_count == 2
        comp_embed = channel.send.await_args.kwargs["embed"]
        assert comp_embed.title == "Severance (2022) — Season 2"
        done = await db.get_request(req.id)
        assert done is not None
        assert done.status == RequestStatus.COMPLETED
        assert done.size_gb == pytest.approx(20.0)


async def test_poll_once_future_seasons_ignores_old_seasons_and_completes_when_all_gathered(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    created_at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    async with Database(cfg.database.path) as db:
        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            status=RequestStatus.PENDING,
            created_at=created_at,
            season_mode="future",
            baseline_season_number=2,
        )
        channel = SimpleNamespace(id=8888, send=AsyncMock())
        bot = _make_bot_stub(channel=channel)
        arr = SimpleNamespace(
            get_queue=AsyncMock(return_value=[]),
            list_library=AsyncMock(
                return_value=[
                    LibraryItem(
                        media_type="tv",
                        arr_id=15,
                        external_id=371980,
                        title="Severance",
                        year=2022,
                        size_on_disk_gb=38.0,
                        monitored=True,
                        has_file=True,
                        seasons=(
                            SeasonInfo(1, True, 9, 9, 9, 18.0),
                            SeasonInfo(2, True, 10, 10, 10, 20.0),
                        ),
                    )
                ]
            ),
            get_history=AsyncMock(return_value=[]),
        )
        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        # Poll 1: Only Seasons 1 & 2 exist -> stays PENDING, no notification
        assert await poller.poll_once() == 0
        channel.send.assert_not_awaited()
        assert (await db.get_request(req.id)).status == RequestStatus.PENDING  # type: ignore[union-attr]

        # Poll 2: Season 3 begins airing & Ep 1 downloads (1/8) -> first-episode notification
        arr.list_library.return_value = [
            LibraryItem(
                media_type="tv",
                arr_id=15,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=40.0,
                monitored=True,
                has_file=True,
                seasons=(
                    SeasonInfo(1, True, 9, 9, 9, 18.0),
                    SeasonInfo(2, True, 10, 10, 10, 20.0),
                    SeasonInfo(3, True, 1, 1, 8, 2.0),
                ),
            )
        ]
        assert await poller.poll_once() == 0
        channel.send.assert_awaited_once()
        assert "Season 3" in channel.send.await_args.args[0]
        mid = await db.get_request(req.id)
        assert mid is not None
        assert mid.first_episode_notified is True
        assert mid.tracked_season_number == 3
        assert mid.status == RequestStatus.PENDING

        # Poll 3: All 8/8 episodes of Season 3 gathered -> COMPLETED
        arr.list_library.return_value = [
            LibraryItem(
                media_type="tv",
                arr_id=15,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=54.0,
                monitored=True,
                has_file=True,
                seasons=(
                    SeasonInfo(1, True, 9, 9, 9, 18.0),
                    SeasonInfo(2, True, 10, 10, 10, 20.0),
                    SeasonInfo(3, True, 8, 8, 8, 16.0),
                ),
            )
        ]
        assert await poller.poll_once() == 1
        assert channel.send.await_count == 2
        assert (
            channel.send.await_args.kwargs["embed"].title
            == "Severance (2022) — Season 3"
        )
        done = await db.get_request(req.id)
        assert done is not None
        assert done.status == RequestStatus.COMPLETED


async def test_poll_once_propagates_tv_season_milestones_across_users(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    async with Database(cfg.database.path) as db:
        r_alice = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            size_gb=0.0,
            status=RequestStatus.PENDING,
            season_mode="season",
            season_number=2,
        )
        r_bob = await db.create_request(
            user_id=202,
            username="bob",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            size_gb=0.0,
            status=RequestStatus.APPROVED,
            season_mode="season",
            season_number=2,
        )

        channel = SimpleNamespace(id=8888, send=AsyncMock())
        bot = _make_bot_stub(channel=channel)
        arr = SimpleNamespace(
            get_queue=AsyncMock(return_value=[]),
            list_library=AsyncMock(
                return_value=[
                    LibraryItem(
                        media_type="tv",
                        arr_id=15,
                        external_id=371980,
                        title="Severance",
                        year=2022,
                        size_on_disk_gb=20.0,
                        monitored=True,
                        has_file=True,
                        seasons=(
                            SeasonInfo(1, True, 9, 9, 9, 18.0),
                            SeasonInfo(2, True, 1, 1, 10, 2.0),
                        ),
                    )
                ]
            ),
            get_history=AsyncMock(return_value=[]),
        )
        poller = DownloadPoller(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        # First episode imported (queue empty): APPROVED->DOWNLOADING, PENDING stays PENDING, both notified
        assert await poller.poll_once() == 0
        channel.send.assert_awaited_once()
        first_msg = channel.send.await_args.args[0]
        assert "<@201>" in first_msg and "<@202>" in first_msg
        assert (await db.get_request(r_alice.id)).first_episode_notified is True  # type: ignore[union-attr]
        bob_mid = await db.get_request(r_bob.id)
        assert bob_mid is not None
        assert bob_mid.first_episode_notified is True
        assert bob_mid.status == RequestStatus.DOWNLOADING

        # Season 2 completes -> both transition to COMPLETED with size_gb=20.0
        arr.list_library.return_value = [
            LibraryItem(
                media_type="tv",
                arr_id=15,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=38.0,
                monitored=True,
                has_file=True,
                seasons=(
                    SeasonInfo(1, True, 9, 9, 9, 18.0),
                    SeasonInfo(2, True, 10, 10, 10, 20.0),
                ),
            )
        ]
        assert await poller.poll_once() == 2
        assert channel.send.await_count == 2
        for req_id in (r_alice.id, r_bob.id):
            row = await db.get_request(req_id)
            assert row is not None
            assert row.status == RequestStatus.COMPLETED
            assert row.size_gb == pytest.approx(20.0)
