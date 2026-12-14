"""Tests for the admin approval workflow, persistent views, and notifications."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest

from arrbot.approvals import ApprovalView, ApprovalWorkflow, build_approval_embed
from arrbot.arr_service import (
    ArrServiceError,
    DuplicateCheckResult,
    LibraryItem,
    MediaSearchResult,
    SeasonInfo,
    SeasonSelection,
)
from arrbot.bot import ArrBot
from arrbot.config import parse_config
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    RequestStatus,
)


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


async def test_dispatch_sends_to_notification_channel_and_persists_message_ids(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=8888)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        channel = SimpleNamespace(
            id=8888,
            send=AsyncMock(
                return_value=SimpleNamespace(id=77777, channel=SimpleNamespace(id=8888))
            ),
        )
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_channel=MagicMock(return_value=channel),
            fetch_channel=AsyncMock(),
            get_user=MagicMock(return_value=None),
            fetch_user=AsyncMock(),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            status=RequestStatus.PENDING_APPROVAL,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            request_id=req.id,
        )

        await workflow.dispatch(approval)

        channel.send.assert_awaited_once()
        send_kwargs = channel.send.await_args.kwargs
        assert "<@&500>" in send_kwargs["content"]
        assert isinstance(send_kwargs["view"], ApprovalView)
        bot.add_view.assert_called_once()

        stored = await db.get_approval(approval.id)
        assert stored is not None
        assert stored.message_id == 77777
        assert stored.channel_id == 8888
    finally:
        await db.close()


async def test_dispatch_falls_back_to_admin_dm_when_no_channel(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, notification_channel_id=None)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        admin_user = _make_user(100, "admin")
        admin_user.send.return_value = SimpleNamespace(
            id=44444, channel=SimpleNamespace(id=55555)
        )
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_channel=MagicMock(return_value=None),
            get_user=MagicMock(return_value=admin_user),
            fetch_user=AsyncMock(return_value=admin_user),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Dark",
            external_id=332179,
            arr_id=45,
        )
        await workflow.dispatch(approval)

        admin_user.send.assert_awaited_once()
        stored = await db.get_approval(approval.id)
        assert stored is not None
        assert stored.message_id == 44444
    finally:
        await db.close()


async def test_dispatch_delete_uses_deletion_request_channel_before_fallbacks(
    tmp_path: Path,
) -> None:
    cfg = _make_config(
        tmp_path,
        notification_channel_id=8888,
        alerts_channel_id=7777,
        deletion_request_channel_id=6666,
    )
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        notif_ch = SimpleNamespace(
            id=8888,
            send=AsyncMock(
                return_value=SimpleNamespace(id=1001, channel=SimpleNamespace(id=8888))
            ),
        )
        alerts_ch = SimpleNamespace(
            id=7777,
            send=AsyncMock(
                return_value=SimpleNamespace(id=1002, channel=SimpleNamespace(id=7777))
            ),
        )
        del_ch = SimpleNamespace(
            id=6666,
            send=AsyncMock(
                return_value=SimpleNamespace(id=1003, channel=SimpleNamespace(id=6666))
            ),
        )
        channels = {8888: notif_ch, 7777: alerts_ch, 6666: del_ch}
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_channel=MagicMock(side_effect=lambda cid: channels.get(cid)),
            fetch_channel=AsyncMock(),
            get_user=MagicMock(return_value=None),
            fetch_user=AsyncMock(),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        del_approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            arr_id=12,
        )
        await workflow.dispatch(del_approval)

        del_ch.send.assert_awaited_once()
        alerts_ch.send.assert_not_awaited()
        notif_ch.send.assert_not_awaited()
        stored_del = await db.get_approval(del_approval.id)
        assert stored_del is not None
        assert stored_del.message_id == 1003
        assert stored_del.channel_id == 6666

        req_approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Dune",
            external_id=438631,
        )
        await workflow.dispatch(req_approval)
        notif_ch.send.assert_awaited_once()
        del_ch.send.assert_awaited_once()
        alerts_ch.send.assert_not_awaited()
    finally:
        await db.close()


async def test_dispatch_delete_falls_back_to_alerts_channel_then_admin_dm(
    tmp_path: Path,
) -> None:
    cfg = _make_config(
        tmp_path,
        notification_channel_id=8888,
        alerts_channel_id=7777,
        deletion_request_channel_id=None,
    )
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
        alerts_ch = SimpleNamespace(
            id=7777,
            send=AsyncMock(
                return_value=SimpleNamespace(id=2002, channel=SimpleNamespace(id=7777))
            ),
        )
        channels = {8888: notif_ch, 7777: alerts_ch}
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_channel=MagicMock(side_effect=lambda cid: channels.get(cid)),
            fetch_channel=AsyncMock(),
            get_user=MagicMock(return_value=None),
            fetch_user=AsyncMock(),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Dark",
            external_id=332179,
            arr_id=45,
        )
        await workflow.dispatch(approval)

        alerts_ch.send.assert_awaited_once()
        notif_ch.send.assert_not_awaited()
        stored = await db.get_approval(approval.id)
        assert stored is not None
        assert stored.message_id == 2002
        assert stored.channel_id == 7777

        # When deletion_request_channel_id and alerts_channel_id both fail/unset,
        # deletion approvals must fall back to admin DM and NEVER notification_channel_id.
        cfg_fail = _make_config(
            tmp_path,
            notification_channel_id=8888,
            alerts_channel_id=7777,
            deletion_request_channel_id=6666,
        )
        failing_del = SimpleNamespace(
            id=6666,
            send=AsyncMock(
                side_effect=discord.HTTPException(MagicMock(status=403), "Forbidden")
            ),
        )
        failing_alerts = SimpleNamespace(
            id=7777,
            send=AsyncMock(
                side_effect=discord.HTTPException(MagicMock(status=403), "Forbidden")
            ),
        )
        admin_user = _make_user(100, "admin")
        admin_user.send.return_value = SimpleNamespace(
            id=3003, channel=SimpleNamespace(id=4004)
        )
        fail_channels = {8888: notif_ch, 7777: failing_alerts, 6666: failing_del}
        bot_fail = SimpleNamespace(
            add_view=MagicMock(),
            get_channel=MagicMock(side_effect=lambda cid: fail_channels.get(cid)),
            fetch_channel=AsyncMock(return_value=None),
            get_user=MagicMock(return_value=admin_user),
            fetch_user=AsyncMock(return_value=admin_user),
        )
        workflow_fail = ApprovalWorkflow(bot=bot_fail, config=cfg_fail, db=db, arr=arr)  # type: ignore[arg-type]

        approval2 = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Interstellar",
            external_id=157336,
            arr_id=88,
        )
        await workflow_fail.dispatch(approval2)

        failing_del.send.assert_awaited_once()
        failing_alerts.send.assert_awaited_once()
        notif_ch.send.assert_not_awaited()
        admin_user.send.assert_awaited_once()
        stored2 = await db.get_approval(approval2.id)
        assert stored2 is not None
        assert stored2.message_id == 3003
        assert stored2.channel_id == 4004
    finally:
        await db.close()


async def test_dispatch_delete_without_deletion_or_alerts_channel_skips_notification_channel(
    tmp_path: Path,
) -> None:
    cfg = _make_config(
        tmp_path,
        notification_channel_id=8888,
        alerts_channel_id=None,
        deletion_request_channel_id=None,
    )
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
        admin_user = _make_user(100, "admin")
        admin_user.send.return_value = SimpleNamespace(
            id=5005, channel=SimpleNamespace(id=6006)
        )
        bot = SimpleNamespace(
            add_view=MagicMock(),
            get_channel=MagicMock(return_value=notif_ch),
            fetch_channel=AsyncMock(return_value=notif_ch),
            get_user=MagicMock(return_value=admin_user),
            fetch_user=AsyncMock(return_value=admin_user),
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Tenet",
            external_id=577922,
            arr_id=99,
        )
        await workflow.dispatch(approval)

        notif_ch.send.assert_not_awaited()
        admin_user.send.assert_awaited_once()
    finally:
        await db.close()


async def test_unauthorized_user_cannot_approve_or_deny(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        bot = SimpleNamespace(add_view=MagicMock())
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Dune",
            external_id=438631,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        non_admin_inter = _make_interaction(_make_user(999, "intruder"))
        await view.approve_button.callback(non_admin_inter)

        non_admin_inter.response.send_message.assert_awaited_once()
        assert (
            "Only designated admins"
            in non_admin_inter.response.send_message.await_args.args[0]
        )
        arr.add_media.assert_not_awaited()

        still_pending = await db.get_approval(approval.id)
        assert still_pending is not None
        assert still_pending.status == ApprovalStatus.PENDING
    finally:
        await db.close()


async def test_approve_request_executes_add_updates_db_logs_and_notifies(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        arr.search.return_value = [
            MediaSearchResult(
                media_type="movie",
                external_id=27205,
                title="Inception",
                year=2010,
                overview="",
                poster_url=None,
                estimated_size_gb=12.0,
                in_library=False,
                arr_id=None,
                raw={"tmdbId": 27205, "title": "Inception", "year": 2010},
            )
        ]
        arr.add_media.return_value = LibraryItem(
            media_type="movie",
            arr_id=77,
            external_id=27205,
            title="Inception",
            year=2010,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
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
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            status=RequestStatus.PENDING_APPROVAL,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            request_id=req.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        admin_inter = _make_interaction(_make_user(100, "admin_bob"))
        with caplog.at_level(logging.INFO, logger="arrbot"):
            await view.approve_button.callback(admin_inter)

        arr.add_media.assert_awaited_once_with(
            "movie",
            {"tmdbId": 27205, "title": "Inception", "year": 2010},
            requester_id=201,
        )
        updated_req = await db.get_request(req.id)
        assert updated_req is not None
        assert updated_req.status == RequestStatus.PENDING
        assert updated_req.arr_id == 77

        updated_app = await db.get_approval(approval.id)
        assert updated_app is not None
        assert updated_app.status == ApprovalStatus.APPROVED
        assert updated_app.decided_by == 100

        assert view.approve_button.disabled is True
        assert view.deny_button.disabled is True
        requester.send.assert_awaited_once()
        assert "approved" in requester.send.await_args.args[0]
        assert any("approval_decision" in r.getMessage() for r in caplog.records)
    finally:
        await db.close()


async def test_deny_request_marks_rejected_and_skips_service(tmp_path: Path) -> None:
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
        )
        workflow = ApprovalWorkflow(bot=bot, config=cfg, db=db, arr=arr)  # type: ignore[arg-type]

        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            status=RequestStatus.PENDING_APPROVAL,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            request_id=req.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        role_admin_inter = _make_interaction(_make_user(300, "mod", role_ids=(500,)))
        await view.deny_button.callback(role_admin_inter)

        arr.add_media.assert_not_awaited()
        updated_req = await db.get_request(req.id)
        assert updated_req is not None
        assert updated_req.status == RequestStatus.REJECTED

        updated_app = await db.get_approval(approval.id)
        assert updated_app is not None
        assert updated_app.status == ApprovalStatus.DENIED
        requester.send.assert_awaited_once()
        assert "denied" in requester.send.await_args.args[0]
    finally:
        await db.close()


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
        channel.send.assert_awaited_once()
        assert "<@201>" in channel.send.await_args.args[0]
    finally:
        await db.close()


async def test_restore_pending_views_survives_bot_restart(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)

    # First session creates and persists a pending approval with message_id
    db1 = Database(cfg.database.path)
    await db1.initialize()
    req = await db1.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Arrival",
        external_id=329865,
        status=RequestStatus.PENDING_APPROVAL,
    )
    app = await db1.create_approval(
        action_type=ApprovalActionType.REQUEST,
        requester_id=201,
        requester_name="alice",
        media_type="movie",
        title="Arrival",
        external_id=329865,
        request_id=req.id,
        message_id=98765,
        channel_id=8888,
    )
    await db1.close()

    # Simulated restart: new ArrBot instance pointing to same DB file
    arr2 = _make_mock_arr()
    arr2.add_media.return_value = LibraryItem(
        media_type="movie",
        arr_id=99,
        external_id=329865,
        title="Arrival",
        year=2016,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
    )
    bot2 = ArrBot(cfg, arr=arr2)
    bot2.add_view = MagicMock()
    bot2.tree.copy_global_to = MagicMock()
    bot2.tree.sync = AsyncMock(return_value=[])
    bot2.get_user = MagicMock(return_value=_make_user(201, "alice"))

    try:
        await bot2.setup_hook()
        bot2.add_view.assert_called_once()
        restored_view: ApprovalView = bot2.add_view.call_args.args[0]
        assert isinstance(restored_view, ApprovalView)
        assert bot2.add_view.call_args.kwargs["message_id"] == 98765

        # Clicking approve on the restored view works after restart
        admin_inter = _make_interaction(_make_user(100, "admin"))
        await restored_view.approve_button.callback(admin_inter)

        arr2.add_media.assert_awaited_once()
        resolved = await bot2.db.get_approval(app.id)
        assert resolved is not None
        assert resolved.status == ApprovalStatus.APPROVED
    finally:
        await bot2.db.close()


async def test_double_resolution_and_arr_failure_handling(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    db = Database(cfg.database.path)
    await db.initialize()
    try:
        arr = _make_mock_arr()
        arr.add_media.side_effect = ArrServiceError("radarr", "add_movie", "timeout")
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
            media_type="movie",
            title="Tenet",
            external_id=577922,
            status=RequestStatus.PENDING_APPROVAL,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.REQUEST,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Tenet",
            external_id=577922,
            request_id=req.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        admin_inter1 = _make_interaction(_make_user(100, "admin"))
        await view.approve_button.callback(admin_inter1)

        failed_req = await db.get_request(req.id)
        assert failed_req is not None
        assert failed_req.status == RequestStatus.FAILED

        # Second click on already-resolved approval is handled gracefully
        admin_inter2 = _make_interaction(_make_user(100, "admin"))
        await view.deny_button.callback(admin_inter2)
        admin_inter2.followup.send.assert_awaited_once()
        assert "already been resolved" in admin_inter2.followup.send.await_args.args[0]
    finally:
        await db.close()


async def test_deny_pending_deletion_marks_retained(tmp_path: Path) -> None:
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

        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Arrival",
            external_id=329865,
            arr_id=12,
            status=RequestStatus.PENDING_DELETION,
        )
        approval = await db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=201,
            requester_name="alice",
            media_type="movie",
            title="Arrival",
            external_id=329865,
            arr_id=12,
            request_id=req.id,
        )
        view = ApprovalView(approval_id=approval.id, workflow=workflow)

        admin_inter = _make_interaction(_make_user(100, "admin"))
        await view.deny_button.callback(admin_inter)

        arr.delete_media.assert_not_awaited()
        updated_req = await db.get_request(req.id)
        assert updated_req is not None
        assert updated_req.status == RequestStatus.RETAINED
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

        # Full series delete when deleting final season (Season 1)
        arr.delete_series_season.reset_mock()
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
    finally:
        await db.close()
