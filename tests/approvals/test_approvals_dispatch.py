"""Tests for the admin approval workflow, persistent views, and notifications."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from arrbot.approvals import ApprovalView, ApprovalWorkflow
from arrbot.arr_service import (
    LibraryItem,
)
from arrbot.bot import ArrBot
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    RequestStatus,
)

from .helpers import _make_config, _make_interaction, _make_mock_arr, _make_user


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
