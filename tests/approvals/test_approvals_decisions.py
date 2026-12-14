"""Tests for the admin approval workflow, persistent views, and notifications."""

from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from arrbot.approvals import ApprovalView, ApprovalWorkflow
from arrbot.arr_service import (
    ArrServiceError,
    LibraryItem,
    MediaSearchResult,
)
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    RequestStatus,
)

from .helpers import _make_config, _make_interaction, _make_mock_arr, _make_user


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
