"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from arrbot.arr_service import (
    LibraryItem,
    MediaSearchResult,
    QueueItem,
)
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    RequestStatus,
)
from arrbot.views import (
    ConfirmRemoveOldestView,
    IncompleteRequestSelectView,
)

from .helpers import _make_interaction, _make_user


async def test_remove_incomplete_command_cancels_queue_db_and_approval(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot()
    req_incomplete = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Pending Flick",
        external_id=555,
        arr_id=88,
        status=RequestStatus.PENDING_APPROVAL,
    )
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Done Flick",
        external_id=556,
        status=RequestStatus.COMPLETED,
    )
    approval = await db.create_approval(
        action_type=ApprovalActionType.REQUEST,
        requester_id=201,
        requester_name="alice",
        media_type="movie",
        title="Pending Flick",
        external_id=555,
        request_id=req_incomplete.id,
    )
    arr.find_in_queue.return_value = QueueItem(
        media_type="movie",
        queue_id=901,
        arr_id=88,
        external_id=555,
        title="Pending Flick",
        status="queued",
        tracked_download_status=None,
        tracked_download_state=None,
        size_gb=5.0,
        sizeleft_gb=5.0,
        progress_percent=0.0,
        timeleft=None,
    )

    user = _make_user(201, "alice")
    inter = _make_interaction(user, command_name="request remove")
    await bot.handle_remove_incomplete_command(inter)

    view: IncompleteRequestSelectView = inter.followup.send.await_args.kwargs["view"]
    assert [r.id for r in view.requests] == [req_incomplete.id]

    pick_inter = _make_interaction(user)
    view.select._values = [str(req_incomplete.id)]
    await view.select.callback(pick_inter)

    arr.remove_from_queue.assert_awaited_once_with(
        "movie", 901, remove_from_client=True
    )
    updated_req = await db.get_request(req_incomplete.id)
    assert updated_req is not None
    assert updated_req.status == RequestStatus.CANCELLED
    updated_app = await db.get_approval(approval.id)
    assert updated_app is not None
    assert updated_app.status == ApprovalStatus.CANCELLED


async def test_max_requests_prompts_remove_oldest_and_cancel_keeps_state(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(max_requests=1, max_gb=50.0)
    oldest = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Old Flick",
        external_id=10,
        arr_id=50,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
    )
    new_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url=None,
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )

    user = _make_user(201, "alice")
    inter = _make_interaction(user)
    await bot._on_request_selected(inter, media_type="movie", result=new_item)

    edit_kwargs = inter.response.edit_message.await_args.kwargs
    assert "Request limit reached: 1/1" in edit_kwargs["content"]
    assert "Old Flick" in edit_kwargs["content"]
    view = edit_kwargs["view"]
    assert isinstance(view, ConfirmRemoveOldestView)

    # Unauthorized user cannot confirm removal
    stranger_inter = _make_interaction(_make_user(999, "stranger"))
    await view.confirm_button.callback(stranger_inter)
    assert "Only the user" in stranger_inter.response.send_message.await_args.args[0]

    # Cancel keeps oldest intact and does not submit new item
    cancel_inter = _make_interaction(user)
    await view.cancel_button.callback(cancel_inter)
    assert (
        "left unchanged"
        in cancel_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.delete_media.assert_not_awaited()
    arr.add_media.assert_not_awaited()
    assert (await db.get_request(oldest.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]


async def test_max_requests_confirm_immediate_removal_auto_submits(make_bot) -> None:
    bot, arr, db, _ = await make_bot(
        max_requests=1, max_gb=50.0, require_for_deletions=False
    )
    oldest = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Old Flick",
        external_id=10,
        arr_id=50,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
    )
    new_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url=None,
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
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

    user = _make_user(201, "alice")
    inter = _make_interaction(user)
    await bot._on_request_selected(inter, media_type="movie", result=new_item)
    view: ConfirmRemoveOldestView = inter.response.edit_message.await_args.kwargs[
        "view"
    ]

    confirm_inter = _make_interaction(user)
    await view.confirm_button.callback(confirm_inter)

    arr.delete_media.assert_awaited_once_with("movie", 50, delete_files=True)
    arr.add_media.assert_awaited_once_with(
        "movie", new_item, skip_duplicate_check=True, requester_id=201
    )
    assert (await db.get_request(oldest.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]

    alice_reqs = await db.list_requests(user_id=201)
    assert any(
        r.title == "Inception" and r.status == RequestStatus.PENDING for r in alice_reqs
    )
    msg = confirm_inter.response.edit_message.await_args.kwargs["content"]
    assert "Deleted your oldest request **Old Flick**" in msg
    assert "Requested **Inception**" in msg


async def test_max_requests_deletion_approval_releases_ownership_and_auto_submits(
    make_bot,
) -> None:
    bot, arr, db, dispatcher = await make_bot(
        max_requests=1, max_gb=50.0, require_for_deletions=True
    )
    oldest = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Old Show",
        external_id=100,
        arr_id=55,
        size_gb=15.0,
        status=RequestStatus.COMPLETED,
    )
    new_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url=None,
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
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

    user = _make_user(201, "alice")
    inter = _make_interaction(user)
    await bot._on_request_selected(inter, media_type="movie", result=new_item)
    view: ConfirmRemoveOldestView = inter.response.edit_message.await_args.kwargs[
        "view"
    ]

    confirm_inter = _make_interaction(user)
    await view.confirm_button.callback(confirm_inter)

    # Deletion goes to admin approval, NOT executed immediately
    arr.delete_media.assert_not_awaited()
    dispatcher.assert_awaited_once()
    pending_del = await db.list_pending_approvals(action_type=ApprovalActionType.DELETE)
    assert len(pending_del) == 1
    assert pending_del[0].request_id == oldest.id

    # Ownership released immediately -> oldest is PENDING_DELETION and new request is auto-submitted
    updated_oldest = await db.get_request(oldest.id)
    assert updated_oldest is not None
    assert updated_oldest.status == RequestStatus.PENDING_DELETION
    arr.add_media.assert_awaited_once_with(
        "movie", new_item, skip_duplicate_check=True, requester_id=201
    )
    # New request is still PENDING (not yet downloading), so it does not count toward quota yet
    usage_pending = await db.get_user_quota_usage(201, window_days=7)
    assert usage_pending.request_count == 0
    assert usage_pending.total_gb == pytest.approx(0.0)

    # Once it starts downloading or completes, it counts toward quota
    await db.update_request_status(request_id=2, status=RequestStatus.COMPLETED)
    usage = await db.get_user_quota_usage(201, window_days=7)
    assert usage.request_count == 1
    assert usage.total_gb == pytest.approx(12.0)

    msg = confirm_inter.response.edit_message.await_args.kwargs["content"]
    assert "no longer its owner" in msg
    assert "Requested **Inception**" in msg


async def test_max_requests_remove_oldest_still_enforces_gb_limit(make_bot) -> None:
    bot, arr, db, _ = await make_bot(
        max_requests=1, max_gb=20.0, require_for_deletions=False
    )
    oldest = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Old Download",
        external_id=10,
        size_gb=5.0,
        status=RequestStatus.DOWNLOADING,
    )
    huge_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Huge 4K",
        year=2024,
        overview="",
        poster_url=None,
        estimated_size_gb=30.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Huge 4K"},
    )

    user = _make_user(201, "alice")
    inter = _make_interaction(user)
    await bot._on_request_selected(inter, media_type="movie", result=huge_item)
    view: ConfirmRemoveOldestView = inter.response.edit_message.await_args.kwargs[
        "view"
    ]

    confirm_inter = _make_interaction(user)
    await view.confirm_button.callback(confirm_inter)

    assert (await db.get_request(oldest.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    arr.add_media.assert_not_awaited()
    msg = confirm_inter.response.edit_message.await_args.kwargs["content"]
    assert "Removed your oldest request **Old Download**" in msg
    assert "Storage quota exceeded" in msg


async def test_quota_removal_and_request_approvals_route_to_respective_channels(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(
        use_real_dispatcher=True,
        notification_channel_id=8888,
        alerts_channel_id=7777,
        deletion_request_channel_id=None,
        max_requests=1,
        max_gb=50.0,
        require_for_requests=True,
        require_for_deletions=True,
    )
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Old Show",
        external_id=100,
        arr_id=55,
        size_gb=15.0,
        status=RequestStatus.COMPLETED,
    )
    new_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url=None,
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )

    notif_ch = SimpleNamespace(
        id=8888, send=AsyncMock(return_value=SimpleNamespace(id=9201))
    )
    alerts_ch = SimpleNamespace(
        id=7777, send=AsyncMock(return_value=SimpleNamespace(id=9202))
    )
    channels = {8888: notif_ch, 7777: alerts_ch}
    bot.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))  # type: ignore[method-assign]
    bot.add_view = MagicMock()  # type: ignore[method-assign]

    user = _make_user(201, "alice")
    inter = _make_interaction(user, channel_id=8888)
    await bot._on_request_selected(inter, media_type="movie", result=new_item)
    view: ConfirmRemoveOldestView = inter.response.edit_message.await_args.kwargs[
        "view"
    ]

    confirm_inter = _make_interaction(user, channel_id=8888)
    await view.confirm_button.callback(confirm_inter)

    # Deletion approval falls back to alerts_channel_id (7777); request approval goes to notification_channel_id (8888)
    alerts_ch.send.assert_awaited_once()
    notif_ch.send.assert_awaited_once()

    del_approvals = await db.list_pending_approvals(
        action_type=ApprovalActionType.DELETE
    )
    req_approvals = await db.list_pending_approvals(
        action_type=ApprovalActionType.REQUEST
    )
    assert len(del_approvals) == 1
    assert del_approvals[0].channel_id == 7777
    assert len(req_approvals) == 1
    assert req_approvals[0].channel_id == 8888
