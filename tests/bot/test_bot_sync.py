"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from arrbot.arr_service import (
    LibraryItem,
    QueueItem,
    SeasonInfo,
)
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    RequestStatus,
)

from .helpers import _make_interaction, _make_user


async def test_request_sync_movie_permissions_channel_reconcile_and_unclaimed(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    admin = _make_user(100, "admin_bob")
    regular = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    async def _fetch_member(uid: int):
        if uid == 202:
            return bob
        raise discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "unknown"
        )

    guild = SimpleNamespace(
        id=999,
        get_member=MagicMock(side_effect=lambda uid: regular if uid == 201 else None),
        fetch_member=AsyncMock(side_effect=_fetch_member),
    )

    # Non-admin rejected
    non_admin_inter = _make_interaction(regular, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(non_admin_inter, media_type="movie")
    assert (
        "Only designated admins"
        in non_admin_inter.response.send_message.await_args.kwargs["content"]
    )

    arr.list_tags.return_value = {
        1: "201",
        2: "202",
        3: "4k",
        4: "999",
        5: "unclaimed",
    }
    arr.list_library.return_value = [
        # Mixed valid member (201), unrelated tag (4k), and stale unclaimed -> untags unclaimed, creates COMPLETED
        LibraryItem(
            media_type="movie",
            arr_id=10,
            external_id=1000,
            title="Inception",
            year=2010,
            size_on_disk_gb=12.0,
            monitored=True,
            has_file=True,
            tags=(1, 3, 5),
        ),
        # Fetched member (202) downloading in queue -> DOWNLOADING
        LibraryItem(
            media_type="movie",
            arr_id=11,
            external_id=1001,
            title="Dune",
            year=2021,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
            tags=(2,),
        ),
        # Second item for 202 uses cached lookup (no extra fetch_member call) -> PENDING
        LibraryItem(
            media_type="movie",
            arr_id=12,
            external_id=1002,
            title="Tenet",
            year=2020,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
            tags=(2,),
        ),
        # Untagged -> gets 'unclaimed'
        LibraryItem(
            media_type="movie",
            arr_id=13,
            external_id=1003,
            title="Untagged Movie",
            year=2019,
            size_on_disk_gb=8.0,
            monitored=True,
            has_file=True,
            tags=(),
        ),
        # Non-member ID + non-ID tag -> gets 'unclaimed'
        LibraryItem(
            media_type="movie",
            arr_id=14,
            external_id=1004,
            title="Former Member Movie",
            year=2018,
            size_on_disk_gb=8.0,
            monitored=True,
            has_file=True,
            tags=(3, 4),
        ),
        # Already unclaimed -> does not re-tag
        LibraryItem(
            media_type="movie",
            arr_id=15,
            external_id=1005,
            title="Already Unclaimed",
            year=2017,
            size_on_disk_gb=8.0,
            monitored=True,
            has_file=True,
            tags=(5,),
        ),
    ]
    arr.get_queue.return_value = [
        QueueItem(
            media_type="movie",
            queue_id=50,
            arr_id=11,
            external_id=1001,
            title="Dune",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=15.0,
            sizeleft_gb=5.0,
            progress_percent=66.0,
            timeleft="00:05:00",
        )
    ]

    sync_inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(sync_inter, media_type="movie")

    # Member 202 fetched only once (cached for Tenet); 999 fetched once
    assert guild.fetch_member.await_count == 2
    arr.untag_label.assert_awaited_once_with("movie", 10, "unclaimed")
    assert arr.tag_label.await_args_list == [
        (("movie", 13, "unclaimed"), {}),
        (("movie", 14, "unclaimed"), {}),
    ]

    alice_reqs = await db.list_requests(user_id=201)
    assert [(r.title, r.status, r.size_gb) for r in alice_reqs] == [
        ("Inception", RequestStatus.COMPLETED, 12.0)
    ]
    bob_reqs = await db.list_requests(user_id=202)
    assert {(r.title, r.status) for r in bob_reqs} == {
        ("Dune", RequestStatus.DOWNLOADING),
        ("Tenet", RequestStatus.PENDING),
    }

    # Counts toward user's rolling quota
    usage = await db.get_user_quota_usage(201, window_days=7)
    assert usage.request_count == 1
    assert usage.total_gb == pytest.approx(12.0)

    summary_embed: discord.Embed = sync_inter.followup.send.await_args.kwargs["embed"]
    assert summary_embed.title == "Radarr Library Sync Complete"
    fields = {f.name: f.value for f in summary_embed.fields}
    assert fields["Scanned"] == "6 item(s)"
    assert fields["Requests Created"] == "3 (1 completed, 1 downloading, 1 pending)"
    assert fields["Unclaimed Tags"] == "+2 added, -1 removed"

    # Re-running sync is idempotent (0 new requests created)
    arr.untag_label.reset_mock()
    arr.tag_label.reset_mock()
    arr.list_library.return_value = arr.list_library.return_value[:3]
    rerun_inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(rerun_inter, media_type="movie")
    rerun_fields = {
        f.name: f.value
        for f in rerun_inter.followup.send.await_args.kwargs["embed"].fields
    }
    assert (
        rerun_fields["Requests Created"] == "0 (0 completed, 0 downloading, 0 pending)"
    )
    assert rerun_fields["Existing Requests Skipped"] == "3"


async def test_request_sync_tv_creates_per_season_and_future_requests(make_bot) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    admin = _make_user(100, "admin_bob")
    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    guild = SimpleNamespace(
        id=999,
        get_member=MagicMock(side_effect=lambda uid: {201: alice, 202: bob}.get(uid)),
        fetch_member=AsyncMock(),
    )
    arr.list_tags.return_value = {10: "201", 11: "202"}
    arr.list_library.return_value = [
        LibraryItem(
            media_type="tv",
            arr_id=55,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=20.0,
            monitored=True,
            has_file=True,
            seasons=(
                SeasonInfo(1, True, 9, 9, 9, 18.0),
                SeasonInfo(2, True, 2, 2, 10, 4.0),
                SeasonInfo(3, False, 0, 0, 8, 0.0),
            ),
            series_status="continuing",
            monitor_new_items="all",
            tags=(10, 11),
        ),
        LibraryItem(
            media_type="tv",
            arr_id=56,
            external_id=999111,
            title="Orphan Show",
            year=2020,
            size_on_disk_gb=5.0,
            monitored=True,
            has_file=True,
            seasons=(SeasonInfo(1, True, 8, 8, 8, 5.0),),
            tags=(),
        ),
    ]
    arr.get_queue.return_value = [
        QueueItem(
            media_type="tv",
            queue_id=88,
            arr_id=55,
            external_id=371980,
            title="Severance S02E03",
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

    inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(inter, media_type="tv")

    arr.tag_label.assert_awaited_once_with("tv", 56, "unclaimed")

    for uid in (201, 202):
        reqs = await db.list_requests(user_id=uid)
        by_key = {(r.season_mode, r.season_number): r for r in reqs}
        assert set(by_key) == {("season", 1), ("season", 2), ("future", None)}
        assert by_key[("season", 1)].status == RequestStatus.COMPLETED
        assert by_key[("season", 1)].first_episode_notified is True
        assert by_key[("season", 2)].status == RequestStatus.DOWNLOADING
        assert by_key[("season", 2)].first_episode_notified is True
        assert by_key[("future", None)].status == RequestStatus.PENDING
        assert by_key[("future", None)].baseline_season_number == 2

    embed: discord.Embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Sonarr Library Sync Complete"
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Scanned"] == "2 item(s)"
    assert fields["Requests Created"] == "6 (2 completed, 2 downloading, 2 pending)"
    assert fields["Unclaimed Tags"] == "+1 added, -0 removed"


async def test_sync_tv_does_not_create_future_request_for_ended_series(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    admin = _make_user(100, "admin_bob")
    alice = _make_user(201, "alice")

    guild = SimpleNamespace(
        id=999,
        get_member=MagicMock(side_effect=lambda uid: alice if uid == 201 else None),
        fetch_member=AsyncMock(),
    )
    arr.list_tags.return_value = {10: "201"}
    arr.list_library.return_value = [
        LibraryItem(
            media_type="tv",
            arr_id=60,
            external_id=444555,
            title="Ended With MonitorAll",
            year=2018,
            size_on_disk_gb=15.0,
            monitored=True,
            has_file=True,
            seasons=(SeasonInfo(1, True, 10, 10, 10, 15.0),),
            series_status="ended",
            monitor_new_items="all",
            tags=(10,),
        ),
    ]
    arr.get_queue.return_value = []

    inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(inter, media_type="tv")

    reqs = await db.list_requests(user_id=201)
    assert [(r.season_mode, r.season_number, r.status) for r in reqs] == [
        ("season", 1, RequestStatus.COMPLETED)
    ]
    fields = {
        f.name: f.value for f in inter.followup.send.await_args.kwargs["embed"].fields
    }
    assert fields["Requests Created"] == "1 (1 completed, 0 downloading, 0 pending)"
    assert fields["Stale Future Requests Deleted"] == "0"


async def test_sync_tv_deletes_pending_future_requests_for_ended_series_only(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    admin = _make_user(100, "admin_bob")
    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    guild = SimpleNamespace(
        id=999,
        get_member=MagicMock(side_effect=lambda uid: {201: alice, 202: bob}.get(uid)),
        fetch_member=AsyncMock(),
    )

    # Stale future requests on an ended show (PENDING + PENDING_APPROVAL with approval row)
    ended_pending_future = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Ended Show",
        external_id=777111,
        arr_id=70,
        status=RequestStatus.PENDING,
        season_mode="future",
        baseline_season_number=2,
    )
    ended_approval_future = await db.create_request(
        user_id=202,
        username="bob",
        media_type="tv",
        title="Ended Show",
        external_id=777111,
        arr_id=70,
        status=RequestStatus.PENDING_APPROVAL,
        season_mode="future",
        baseline_season_number=2,
    )
    linked_approval = await db.create_approval(
        action_type=ApprovalActionType.REQUEST,
        requester_id=202,
        requester_name="bob",
        media_type="tv",
        title="Ended Show",
        external_id=777111,
        arr_id=70,
        request_id=ended_approval_future.id,
        season_mode="future",
    )
    # Season-specific PENDING and COMPLETED requests on the ended show must be kept
    ended_season_pending = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Ended Show",
        external_id=777111,
        arr_id=70,
        status=RequestStatus.PENDING,
        season_mode="season",
        season_number=2,
    )
    ended_season_completed = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Ended Show",
        external_id=777111,
        arr_id=70,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
    )
    # Future PENDING request on a continuing show must be kept
    continuing_future = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Continuing Show",
        external_id=777222,
        arr_id=71,
        status=RequestStatus.PENDING,
        season_mode="future",
        baseline_season_number=1,
    )

    arr.list_tags.return_value = {10: "201"}
    arr.list_library.return_value = [
        LibraryItem(
            media_type="tv",
            arr_id=70,
            external_id=777111,
            title="Ended Show",
            year=2020,
            size_on_disk_gb=10.0,
            monitored=True,
            has_file=True,
            seasons=(
                SeasonInfo(1, True, 8, 8, 8, 10.0),
                SeasonInfo(2, True, 8, 0, 8, 0.0),
            ),
            series_status="ended",
            monitor_new_items="all",
            tags=(10,),
        ),
        LibraryItem(
            media_type="tv",
            arr_id=71,
            external_id=777222,
            title="Continuing Show",
            year=2023,
            size_on_disk_gb=5.0,
            monitored=True,
            has_file=True,
            seasons=(SeasonInfo(1, True, 8, 8, 8, 5.0),),
            series_status="continuing",
            monitor_new_items="all",
            tags=(10,),
        ),
    ]
    arr.get_queue.return_value = []

    inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(inter, media_type="tv")

    assert await db.get_request(ended_pending_future.id) is None
    assert await db.get_request(ended_approval_future.id) is None
    updated_approval = await db.get_approval(linked_approval.id)
    assert updated_approval is not None
    assert updated_approval.status == ApprovalStatus.CANCELLED
    assert updated_approval.decided_by == admin.id

    assert await db.get_request(ended_season_pending.id) is not None
    assert await db.get_request(ended_season_completed.id) is not None
    assert await db.get_request(continuing_future.id) is not None

    fields = {
        f.name: f.value for f in inter.followup.send.await_args.kwargs["embed"].fields
    }
    assert fields["Stale Future Requests Deleted"] == "2"
