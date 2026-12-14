"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

from arrbot.arr_service import (
    LibraryItem,
    SeasonInfo,
    SeasonSelection,
)
from arrbot.bot import (
    REQUEST_DISMISS_AFTER_SECONDS,
)
from arrbot.db import (
    ApprovalActionType,
    RequestStatus,
)
from arrbot.views import (
    DeleteConfirmView,
)

from .helpers import _make_interaction, _make_user


async def test_delete_flow_confirm_and_approval_routing(make_bot) -> None:
    bot, arr, db, dispatcher = await make_bot(require_for_deletions=True)
    lib_item = LibraryItem(
        media_type="movie",
        arr_id=44,
        external_id=27205,
        title="Inception",
        year=2010,
        size_on_disk_gb=12.0,
        monitored=True,
        has_file=True,
    )
    arr.list_library.return_value = [lib_item]

    # Non-admin queues deletion for approval
    regular = _make_user(201, "alice")
    del_inter = _make_interaction(regular, command_name="delete movie")
    await bot.handle_delete_command(del_inter, media_type="movie", name="incep")

    delete_view: DeleteConfirmView = del_inter.followup.send.await_args.kwargs["view"]
    assert isinstance(delete_view, DeleteConfirmView)
    assert delete_view.season_select is None
    assert (
        del_inter.followup.send.await_args.kwargs["embed"].title == "Inception (2010)"
    )

    confirm_inter = _make_interaction(regular)
    await delete_view.delete_button.callback(confirm_inter)

    arr.delete_media.assert_not_awaited()
    dispatcher.assert_awaited_once()
    pending = await db.list_pending_approvals(action_type=ApprovalActionType.DELETE)
    assert len(pending) == 1
    assert pending[0].arr_id == 44
    assert (
        confirm_inter.response.edit_message.await_args.kwargs["delete_after"]
        == REQUEST_DISMISS_AFTER_SECONDS
    )

    # Admin executes deletion immediately and updates active request status
    req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        status=RequestStatus.COMPLETED,
    )
    admin = _make_user(100, "admin_bob")
    admin_confirm_inter = _make_interaction(admin)
    await bot._on_delete_confirmed(admin_confirm_inter, lib_item)

    arr.delete_media.assert_awaited_once_with("movie", 44, delete_files=True)
    updated_req = await db.get_request(req.id)
    assert updated_req is not None
    assert updated_req.status == RequestStatus.DELETED


async def test_delete_excludes_pending_media_and_handles_tv_season_deletion(
    make_bot,
) -> None:
    bot, arr, db, dispatcher = await make_bot(require_for_deletions=True)
    pending_movie = LibraryItem(
        media_type="movie",
        arr_id=10,
        external_id=100,
        title="Pending Movie",
        year=2026,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
    )
    pending_show = LibraryItem(
        media_type="tv",
        arr_id=11,
        external_id=101,
        title="Pending Show",
        year=2026,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
        seasons=(SeasonInfo(1, True, 0, 0, 8, 0.0),),
    )
    ready_show = LibraryItem(
        media_type="tv",
        arr_id=15,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=24.0,
        monitored=True,
        has_file=True,
        poster_url="https://img/sev.jpg",
        seasons=(
            SeasonInfo(1, True, 9, 9, 9, 18.0),
            SeasonInfo(2, True, 4, 2, 10, 6.0),
            SeasonInfo(3, True, 0, 0, 10, 0.0),
        ),
        series_status="continuing",
    )

    user = _make_user(201, "alice")
    arr.list_library.return_value = [pending_movie]
    followup_msg = SimpleNamespace(delete=AsyncMock())
    pending_movie_inter = _make_interaction(user, command_name="delete movie")
    pending_movie_inter.followup.send.return_value = followup_msg
    await bot.handle_delete_command(
        pending_movie_inter, media_type="movie", name="Pending"
    )
    pending_movie_kwargs = pending_movie_inter.followup.send.await_args.kwargs
    assert "Pending or incomplete items" in pending_movie_kwargs["content"]
    followup_msg.delete.assert_awaited_once_with(delay=REQUEST_DISMISS_AFTER_SECONDS)
    assert "view" not in pending_movie_kwargs

    arr.list_library.return_value = [pending_show, ready_show]
    tv_inter = _make_interaction(user, command_name="delete tv")
    await bot.handle_delete_command(tv_inter, media_type="tv", name="e")

    delete_view: DeleteConfirmView = tv_inter.followup.send.await_args.kwargs["view"]
    assert isinstance(delete_view, DeleteConfirmView)
    # Pending show is excluded; only ready_show appears
    assert delete_view.items == [ready_show]
    assert delete_view.season_select is not None
    # Only downloaded (S1) and in-progress (S2) seasons appear; S3 (0 files) & future do not
    assert [opt.value for opt in delete_view.season_select.options] == ["2", "1"]

    # Non-admin submits Season 2 for deletion approval -> records season and Season 2 size
    s1_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        size_gb=18.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
    )
    s2_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        size_gb=6.0,
        status=RequestStatus.DOWNLOADING,
        season_mode="season",
        season_number=2,
    )
    del_s2_inter = _make_interaction(user)
    await delete_view.delete_button.callback(del_s2_inter)
    dispatcher.assert_awaited_once()
    pending_approvals = await db.list_pending_approvals(
        action_type=ApprovalActionType.DELETE
    )
    assert len(pending_approvals) == 1
    assert pending_approvals[0].season_mode == "season"
    assert pending_approvals[0].season_number == 2
    assert pending_approvals[0].size_gb == 6.0
    assert (await db.get_request(s2_req.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]
    assert (await db.get_request(s1_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]

    # Cancel button dismisses prompt immediately without deleting
    tv_inter_cancel = _make_interaction(user, command_name="delete tv")
    await bot.handle_delete_command(tv_inter_cancel, media_type="tv", name="Severance")
    cancel_view: DeleteConfirmView = tv_inter_cancel.followup.send.await_args.kwargs[
        "view"
    ]
    cancel_inter = _make_interaction(user)
    await cancel_view.cancel_button.callback(cancel_inter)
    cancel_inter.delete_original_response.assert_awaited_once()

    # Admin deletes Season 2 -> keeps series, marks only Season 2 requests DELETED
    admin = _make_user(100, "admin_bob")
    arr.delete_series_season.return_value = False
    admin_s2_inter = _make_interaction(admin)
    await bot._on_delete_confirmed(
        admin_s2_inter, ready_show, season=SeasonSelection(season_number=2)
    )
    arr.delete_series_season.assert_awaited_once_with(15, 2)
    arr.delete_media.assert_not_awaited()
    assert (await db.get_request(s2_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(s1_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]

    # Admin deletes final Season 1 -> series_deleted=True, marks remaining active requests DELETED
    arr.delete_series_season.reset_mock()
    arr.delete_series_season.return_value = True
    admin_s1_inter = _make_interaction(admin)
    await bot._on_delete_confirmed(
        admin_s1_inter, ready_show, season=SeasonSelection(season_number=1)
    )
    arr.delete_series_season.assert_awaited_once_with(15, 1)
    assert (await db.get_request(s1_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]


async def test_delete_approval_routes_to_deletion_request_channel_end_to_end(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        use_real_dispatcher=True,
        notification_channel_id=8888,
        alerts_channel_id=7777,
        deletion_request_channel_id=6666,
        require_for_deletions=True,
    )
    lib_item = LibraryItem(
        media_type="movie",
        arr_id=44,
        external_id=27205,
        title="Inception",
        year=2010,
        size_on_disk_gb=12.0,
        monitored=True,
        has_file=True,
    )
    arr.list_library.return_value = [lib_item]

    notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
    alerts_ch = SimpleNamespace(id=7777, send=AsyncMock())
    del_ch = SimpleNamespace(
        id=6666, send=AsyncMock(return_value=SimpleNamespace(id=9101))
    )
    channels = {8888: notif_ch, 7777: alerts_ch, 6666: del_ch}
    bot.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))  # type: ignore[method-assign]
    bot.add_view = MagicMock()  # type: ignore[method-assign]

    regular = _make_user(201, "alice")
    confirm_inter = _make_interaction(regular, channel_id=8888)
    await bot._on_delete_confirmed(confirm_inter, lib_item)

    del_ch.send.assert_awaited_once()
    alerts_ch.send.assert_not_awaited()
    notif_ch.send.assert_not_awaited()

    pending = await db.list_pending_approvals(action_type=ApprovalActionType.DELETE)
    assert len(pending) == 1
    assert pending[0].channel_id == 6666
    assert pending[0].message_id == 9101
