"""Tests for the admin approval workflow, persistent views, and notifications."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from arrbot.approvals import ApprovalView, ApprovalWorkflow, build_approval_embed
from arrbot.arr_service import (
    DuplicateCheckResult,
    LibraryItem,
    SeasonInfo,
    SeasonSelection,
)
from arrbot.db import (
    ApprovalActionType,
    Database,
    RequestStatus,
)

from .helpers import _make_config, _make_interaction, _make_mock_arr, _make_user


async def test_approve_delete_and_dm_failure_channel_fallback(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        requester = _make_user(201, "alice")
        requester.send.side_effect = discord.Forbidden(MagicMock(), "DMs disabled")
        channel = SimpleNamespace(id=8888, send=AsyncMock())

        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_user=MagicMock(return_value=requester),
            fetch_user=AsyncMock(return_value=requester),
            get_channel=MagicMock(return_value=channel),
            fetch_channel=AsyncMock(return_value=channel),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Dark",
            external_id=332179,
            arr_id=45,
            status=RequestStatus.COMPLETED,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Dark",
            external_id=332179,
            arr_id=45,
            request_id=req.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        admin_inter = _make_interaction(_make_user(100, "admin"))
        await view.approve_button.callback(admin_inter)

        arr.delete_media.assert_awaited_once_with("tv", 45, delete_files=True)
        updated_req = await db.get_request(req.id)
        assert updated_req is not None
        assert updated_req.status == RequestStatus.DELETED
        assert channel.send.await_count == 2
        sent_messages = [call.args[0] for call in channel.send.await_args_list]
        assert any("<@201>" in msg for msg in sent_messages)
        assert "**Dark** has been deleted." in sent_messages
    finally:
        await db.close()


async def test_approve_second_user_request_for_existing_item_searches_without_error(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        arr.check_duplicate.return_value = DuplicateCheckResult(
            library_item=LibraryItem(
                media_type="movie",
                arr_id=77,
                external_id=27205,
                title="Inception",
                year=2010,
                size_on_disk_gb=0.0,
                monitored=True,
                has_file=False,
            )
        )
        requester = _make_user(202, "bob")
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_user=MagicMock(return_value=requester),
            fetch_user=AsyncMock(return_value=requester),
            get_channel=MagicMock(return_value=None),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req = await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            status=RequestStatus.PENDING_APPROVAL,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=202,
            requester_name="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            request_id=req.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        admin_inter = _make_interaction(_make_user(100, "admin"))
        await view.approve_button.callback(admin_inter)

        arr.add_media.assert_not_awaited()
        arr.tag_requester.assert_awaited_once_with("movie", 77, 202)
        arr.search_existing.assert_awaited_once_with("movie", 77)
        updated = await db.get_request(req.id)
        assert updated is not None
        assert updated.status == RequestStatus.PENDING
        assert updated.arr_id == 77
    finally:
        await db.close()


async def test_approve_delete_marks_all_user_requests_deleted(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        requester = _make_user(201, "alice")
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_user=MagicMock(return_value=requester),
            fetch_user=AsyncMock(return_value=requester),
            get_channel=MagicMock(return_value=None),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req1 = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=77,
            status=RequestStatus.PENDING_DELETION,
        )
        req2 = await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=77,
            status=RequestStatus.COMPLETED,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=77,
            request_id=req1.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        admin_inter = _make_interaction(_make_user(100, "admin"))
        await view.approve_button.callback(admin_inter)

        arr.delete_media.assert_awaited_once_with("movie", 77, delete_files=True)
        assert (await db.get_request(req1.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
        assert (await db.get_request(req2.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    finally:
        await db.close()


async def test_approve_tv_season_request_on_existing_and_new_series(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        # Season 1 is downloaded, Season 2 is unmonitored -> approving Season 2 calls request_series_season
        arr.check_duplicate.return_value = DuplicateCheckResult(
            library_item=LibraryItem(
                media_type="tv",
                arr_id=88,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=12.0,
                monitored=True,
                has_file=True,
                seasons=(
                    SeasonInfo(1, True, 9, 9, 9, 12.0),
                    SeasonInfo(2, False, 10, 0, 10, 0.0),
                ),
            )
        )
        requester = _make_user(201, "alice")
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_user=MagicMock(return_value=requester),
            fetch_user=AsyncMock(return_value=requester),
            get_channel=MagicMock(return_value=None),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            status=RequestStatus.PENDING_APPROVAL,
            season_mode="season",
            season_number=2,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            request_id=req.id,
            season_mode="season",
            season_number=2,
        )
        embed = build_approval_embed(approval)
        assert any(f.name == "Season" and f.value == "Season 2" for f in embed.fields)

        view = ApprovalView(approval_id=approval.id, workflow=workflow)
        await view.approve_button.callback(_make_interaction(_make_user(100, "admin")))

        arr.request_series_season.assert_awaited_once_with(
            88, SeasonSelection(season_number=2), requester_id=201
        )
        arr.add_media.assert_not_awaited()
        updated = await db.get_request(req.id)
        assert updated is not None
        assert updated.status == RequestStatus.PENDING
        assert updated.arr_id == 88

        # Future Seasons approval on a new series passes season=SeasonSelection(future_seasons=True)
        arr.check_duplicate.return_value = DuplicateCheckResult()
        arr.add_media.return_value = LibraryItem(
            media_type="tv",
            arr_id=99,
            external_id=999999,
            title="New Show",
            year=2026,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
        )
        req_f = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="New Show",
            external_id=999999,
            status=RequestStatus.PENDING_APPROVAL,
            season_mode="future",
        )
        app_f = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="New Show",
            external_id=999999,
            request_id=req_f.id,
            season_mode="future",
        )
        view_f = ApprovalView(approval_id=app_f.id, workflow=workflow)
        await view_f.approve_button.callback(
            _make_interaction(_make_user(100, "admin"))
        )

        arr.add_media.assert_awaited_once()
        assert arr.add_media.await_args.kwargs["requester_id"] == 201
        assert arr.add_media.await_args.kwargs["season"] == SeasonSelection(
            future_seasons=True
        )
    finally:
        await db.close()


async def test_approve_tv_season_delete_partial_and_full_series(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        requester = _make_user(201, "alice")
        notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_user=MagicMock(return_value=requester),
            fetch_user=AsyncMock(return_value=requester),
            get_channel=MagicMock(return_value=notif_ch),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req_s1 = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            status=RequestStatus.COMPLETED,
            season_mode="season",
            season_number=1,
        )
        req_s2 = await db.create_request(
            user_id=202,
            username="bob",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            status=RequestStatus.PENDING_DELETION,
            season_mode="season",
            season_number=2,
        )
        # Partial delete (Season 2 only -> series stays in Sonarr)
        arr.delete_series_season.return_value = False
        app_s2 = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            request_id=req_s2.id,
            season_mode="season",
            season_number=2,
        )
        view_s2 = ApprovalView(approval_id=app_s2.id, workflow=workflow)
        await view_s2.approve_button.callback(
            _make_interaction(_make_user(100, "admin"))
        )

        arr.delete_series_season.assert_awaited_once_with(15, 2)
        arr.delete_media.assert_not_awaited()
        assert (await db.get_request(req_s2.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
        assert (await db.get_request(req_s1.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
        assert "Severance (Season 2)" in requester.send.await_args.args[0]
        notif_ch.send.assert_awaited_once_with(
            "**Severance** (Season 2) has been deleted."
        )

        # Full series delete when deleting final season (Season 1)
        arr.delete_series_season.reset_mock()
        notif_ch.send.reset_mock()
        arr.delete_series_season.return_value = True
        app_s1 = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            arr_id=15,
            request_id=req_s1.id,
            season_mode="season",
            season_number=1,
        )
        view_s1 = ApprovalView(approval_id=app_s1.id, workflow=workflow)
        await view_s1.approve_button.callback(
            _make_interaction(_make_user(100, "admin"))
        )
        arr.delete_series_season.assert_awaited_once_with(15, 1)
        assert (await db.get_request(req_s1.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
        assert "removed **Severance** from Sonarr" in requester.send.await_args.args[0]
        notif_ch.send.assert_awaited_once_with(
            "**Severance** (Season 1) has been deleted."
        )

        # Failed deletion execution does NOT post to notification channel
        notif_ch.send.reset_mock()
        arr.find_in_library.return_value = None
        app_missing = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Ghost Movie",
            external_id=55555,
            arr_id=None,
        )
        view_missing = ApprovalView(approval_id=app_missing.id, workflow=workflow)
        await view_missing.approve_button.callback(
            _make_interaction(_make_user(100, "admin"))
        )
        notif_ch.send.assert_not_awaited()
    finally:
        await db.close()


async def test_approve_request_on_already_completed_movie_and_tv_season_tags_and_propagates(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        requester = _make_user(202, "bob")
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_user=MagicMock(return_value=requester),
            fetch_user=AsyncMock(return_value=requester),
            get_channel=MagicMock(return_value=None),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        # Existing PENDING movie request from Alice + new approval from Bob on completed Radarr movie
        alice_movie = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=0.0,
            status=RequestStatus.PENDING,
        )
        bob_movie = await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=0.0,
            status=RequestStatus.PENDING_APPROVAL,
        )
        app_movie = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=202,
            requester_name="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            request_id=bob_movie.id,
        )
        arr.check_duplicate.return_value = DuplicateCheckResult(
            library_item=LibraryItem(
                media_type="movie",
                arr_id=77,
                external_id=27205,
                title="Inception",
                year=2010,
                size_on_disk_gb=12.5,
                monitored=True,
                has_file=True,
            )
        )
        view_movie = ApprovalView(approval_id=app_movie.id, workflow=workflow)
        await view_movie.approve_button.callback(
            _make_interaction(_make_user(100, "admin"))
        )
        arr.tag_requester.assert_awaited_once_with("movie", 77, 202)
        arr.search_existing.assert_not_awaited()
        for req_id in (alice_movie.id, bob_movie.id):
            row = await db.get_request(req_id)
            assert row is not None
            assert row.status == RequestStatus.COMPLETED
            assert row.arr_id == 77
            assert row.size_gb == 12.5

        # Completed TV Season 1 approval -> tags Sonarr & propagates COMPLETED
        arr.tag_requester.reset_mock()
        alice_tv = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            size_gb=0.0,
            status=RequestStatus.DOWNLOADING,
            season_mode="season",
            season_number=1,
        )
        bob_tv = await db.create_request(
            user_id=202,
            username="bob",
            media_type="tv",
            title="Severance",
            external_id=371980,
            size_gb=0.0,
            status=RequestStatus.PENDING_APPROVAL,
            season_mode="season",
            season_number=1,
        )
        app_tv = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=202,
            requester_name="bob",
            media_type="tv",
            title="Severance",
            external_id=371980,
            request_id=bob_tv.id,
            season_mode="season",
            season_number=1,
        )
        arr.check_duplicate.return_value = DuplicateCheckResult(
            library_item=LibraryItem(
                media_type="tv",
                arr_id=88,
                external_id=371980,
                title="Severance",
                year=2022,
                size_on_disk_gb=18.0,
                monitored=True,
                has_file=True,
                seasons=(SeasonInfo(1, True, 9, 9, 9, 18.0),),
            )
        )
        view_tv = ApprovalView(approval_id=app_tv.id, workflow=workflow)
        await view_tv.approve_button.callback(
            _make_interaction(_make_user(100, "admin"))
        )
        arr.tag_requester.assert_awaited_once_with("tv", 88, 202)
        arr.request_series_season.assert_not_awaited()
        for req_id in (alice_tv.id, bob_tv.id):
            row = await db.get_request(req_id)
            assert row is not None
            assert row.status == RequestStatus.COMPLETED
            assert row.arr_id == 88
            assert row.size_gb == 18.0
            assert row.first_episode_notified is True
    finally:
        await db.close()
