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
    DeleteTarget,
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

    regular = _make_user(201, "alice")
    req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )

    # Non-admin queues own completed deletion for approval
    del_inter = _make_interaction(regular, command_name="delete movie")
    await bot.handle_delete_command(del_inter, media_type="movie", name="incep")

    delete_view: DeleteConfirmView = del_inter.followup.send.await_args.kwargs["view"]
    assert isinstance(delete_view, DeleteConfirmView)
    assert isinstance(delete_view.selected_item, DeleteTarget)
    assert delete_view.selected_item.is_pending is False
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
    assert (await db.get_request(req.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]
    assert (
        confirm_inter.response.edit_message.await_args.kwargs["delete_after"]
        == REQUEST_DISMISS_AFTER_SECONDS
    )

    # Recreate active request and verify admin executes deletion immediately across requests
    req2 = await db.create_request(
        user_id=202,
        username="bob",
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
    updated_req2 = await db.get_request(req2.id)
    assert updated_req2 is not None
    assert updated_req2.status == RequestStatus.DELETED


async def test_delete_constrains_non_admin_to_own_requests_and_labels_pending(
    make_bot,
) -> None:
    bot, arr, db, dispatcher = await make_bot(require_for_deletions=True)
    unclaimed_movie = LibraryItem(
        media_type="movie",
        arr_id=10,
        external_id=100,
        title="Unclaimed Movie",
        year=2026,
        size_on_disk_gb=8.0,
        monitored=True,
        has_file=True,
    )
    bob_movie = LibraryItem(
        media_type="movie",
        arr_id=11,
        external_id=101,
        title="Bob Movie",
        year=2025,
        size_on_disk_gb=9.0,
        monitored=True,
        has_file=True,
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
            SeasonInfo(3, True, 8, 8, 8, 16.0),
        ),
        series_status="continuing",
    )

    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    # Bob owns Bob Movie and Severance Season 3
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Bob Movie",
        external_id=101,
        arr_id=11,
        size_gb=9.0,
        status=RequestStatus.COMPLETED,
    )
    s3_bob = await db.create_request(
        user_id=202,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        size_gb=16.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=3,
    )

    # Alice owns Severance Season 1 (COMPLETED), Season 2 (DOWNLOADING), and Pending Movie (PENDING_APPROVAL)
    s1_alice = await db.create_request(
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
    s2_alice = await db.create_request(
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
    pending_alice = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Pending Flick",
        external_id=999,
        size_gb=5.0,
        status=RequestStatus.PENDING_APPROVAL,
    )

    # Non-admin Alice cannot see Bob's movie or unclaimed movie
    arr.list_library.return_value = [unclaimed_movie, bob_movie]
    followup_msg = SimpleNamespace(delete=AsyncMock())
    denied_inter = _make_interaction(alice, command_name="delete movie")
    denied_inter.followup.send.return_value = followup_msg
    await bot.handle_delete_command(denied_inter, media_type="movie", name="Movie")
    denied_kwargs = denied_inter.followup.send.await_args.kwargs
    assert "No active or pending movie in your requests" in denied_kwargs["content"]
    followup_msg.delete.assert_awaited_once_with(delay=REQUEST_DISMISS_AFTER_SECONDS)
    assert "view" not in denied_kwargs

    # Non-admin Alice cannot directly confirm deletion of Bob's movie
    direct_denied = _make_interaction(alice)
    await bot._on_delete_confirmed(direct_denied, bob_movie)
    assert (
        "do not have an active request"
        in direct_denied.response.edit_message.await_args.kwargs["content"]
    )
    arr.delete_media.assert_not_awaited()

    # Non-admin Alice sees her PENDING_APPROVAL movie clearly labeled [Pending] and cancels it immediately
    pending_inter = _make_interaction(alice, command_name="delete movie")
    await bot.handle_delete_command(pending_inter, media_type="movie", name="Pending")
    pending_view: DeleteConfirmView = pending_inter.followup.send.await_args.kwargs[
        "view"
    ]
    assert pending_view.select.options[0].label == "Pending Flick [Pending]"
    assert pending_inter.followup.send.await_args.kwargs["embed"].title == (
        "Pending Flick [Pending]"
    )
    cancel_pending_inter = _make_interaction(alice)
    await pending_view.delete_button.callback(cancel_pending_inter)
    assert (await db.get_request(pending_alice.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    dispatcher.assert_not_awaited()

    # Non-admin Alice running /delete tv Severance sees ONLY Season 2 [Pending] and Season 1 (NOT Bob's Season 3)
    arr.list_library.return_value = [ready_show]
    tv_inter = _make_interaction(alice, command_name="delete tv")
    await bot.handle_delete_command(tv_inter, media_type="tv", name="Severance")
    delete_view: DeleteConfirmView = tv_inter.followup.send.await_args.kwargs["view"]
    assert delete_view.season_select is not None
    assert [opt.value for opt in delete_view.season_select.options] == ["2", "1"]
    assert [opt.label for opt in delete_view.season_select.options] == [
        "Season 2 [Pending]",
        "Season 1",
    ]

    # Deleting pending Season 2 cancels immediately (no admin approval) and unmonitors Season 2
    del_s2_inter = _make_interaction(alice)
    await delete_view.delete_button.callback(del_s2_inter)
    dispatcher.assert_not_awaited()
    arr.unmonitor_series_season.assert_awaited_once_with(
        15, SeasonSelection(season_number=2)
    )
    assert (await db.get_request(s2_alice.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    assert (await db.get_request(s1_alice.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    assert (await db.get_request(s3_bob.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]

    # Deleting completed Season 1 (sole requester on Season 1) requires admin deletion approval
    tv_inter_s1 = _make_interaction(alice, command_name="delete tv")
    await bot.handle_delete_command(tv_inter_s1, media_type="tv", name="Severance")
    view_s1: DeleteConfirmView = tv_inter_s1.followup.send.await_args.kwargs["view"]
    assert view_s1.season_select is not None
    assert [opt.value for opt in view_s1.season_select.options] == ["1"]
    await view_s1.delete_button.callback(_make_interaction(alice))
    dispatcher.assert_awaited_once()
    pending_approvals = await db.list_pending_approvals(
        action_type=ApprovalActionType.DELETE
    )
    assert len(pending_approvals) == 1
    assert pending_approvals[0].season_number == 1
    assert (await db.get_request(s1_alice.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]

    # Admin CAN see unclaimed movie and Bob's Season 3, and deletes immediately
    arr.list_library.return_value = [unclaimed_movie, ready_show]
    admin = _make_user(100, "admin_bob")
    admin_tv_inter = _make_interaction(admin, command_name="delete tv")
    await bot.handle_delete_command(admin_tv_inter, media_type="tv", name="Severance")
    admin_view: DeleteConfirmView = admin_tv_inter.followup.send.await_args.kwargs[
        "view"
    ]
    assert admin_view.season_select is not None
    assert [opt.value for opt in admin_view.season_select.options] == ["3", "2", "1"]

    arr.delete_series_season.return_value = False
    await admin_view.delete_button.callback(_make_interaction(admin))
    arr.delete_series_season.assert_awaited_once_with(15, 3)
    assert (await db.get_request(s3_bob.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert bob.id != alice.id


async def test_delete_shared_completed_media_retains_without_admin_approval(
    make_bot,
) -> None:
    bot, arr, db, dispatcher = await make_bot(require_for_deletions=True)
    movie = LibraryItem(
        media_type="movie",
        arr_id=44,
        external_id=27205,
        title="Inception",
        year=2010,
        size_on_disk_gb=12.0,
        monitored=True,
        has_file=True,
    )
    arr.list_library.return_value = [movie]

    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")
    alice_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )
    bob_req = await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )

    # First requester (Alice) releases her request -> marked deleted immediately without admin approval and untagged
    alice_inter = _make_interaction(alice)
    await bot._on_delete_confirmed(alice_inter, movie)
    assert (await db.get_request(alice_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(bob_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    assert (
        "kept for other requester"
        in alice_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.untag_label.assert_awaited_once_with("movie", 44, "201")
    dispatcher.assert_not_awaited()
    arr.delete_media.assert_not_awaited()

    # Last remaining requester (Bob) deleting now requires admin approval
    bob_inter = _make_interaction(bob)
    await bot._on_delete_confirmed(bob_inter, movie)
    assert (await db.get_request(bob_req.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]
    dispatcher.assert_awaited_once()
    arr.delete_media.assert_not_awaited()


async def test_delete_approval_routes_to_admin_channel_end_to_end(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        use_real_dispatcher=True,
        notification_channel_id=8888,
        admin_channel_id=7777,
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
    admin_ch = SimpleNamespace(
        id=7777, send=AsyncMock(return_value=SimpleNamespace(id=9101))
    )
    channels = {8888: notif_ch, 7777: admin_ch}
    bot.get_channel = MagicMock(side_effect=lambda cid: channels.get(cid))  # type: ignore[method-assign]
    bot.add_view = MagicMock()  # type: ignore[method-assign]

    regular = _make_user(201, "alice")
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )
    confirm_inter = _make_interaction(regular, channel_id=8888)
    await bot._on_delete_confirmed(confirm_inter, lib_item)

    admin_ch.send.assert_awaited_once()
    notif_ch.send.assert_not_awaited()

    pending = await db.list_pending_approvals(action_type=ApprovalActionType.DELETE)
    assert len(pending) == 1
    assert pending[0].channel_id == 7777
    assert pending[0].message_id == 9101


async def test_direct_deletions_post_to_notification_channel_only_when_media_deleted(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        notification_channel_id=8888,
        require_for_deletions=False,
    )
    notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
    bot.get_channel = MagicMock(return_value=notif_ch)  # type: ignore[method-assign]

    movie = LibraryItem(
        media_type="movie",
        arr_id=44,
        external_id=27205,
        title="Inception",
        year=2010,
        size_on_disk_gb=12.0,
        monitored=True,
        has_file=True,
    )
    show = LibraryItem(
        media_type="tv",
        arr_id=15,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=18.0,
        monitored=True,
        has_file=True,
        seasons=(SeasonInfo(1, True, 9, 9, 9, 18.0),),
    )

    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    # Shared movie release -> NOT posted to notification channel
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        status=RequestStatus.COMPLETED,
    )
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        status=RequestStatus.COMPLETED,
    )
    await bot._on_delete_confirmed(_make_interaction(alice), movie)
    notif_ch.send.assert_not_awaited()

    # Pending cancellation -> NOT posted to notification channel
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Pending Flick",
        external_id=999,
        status=RequestStatus.PENDING,
    )
    await bot._on_delete_confirmed(
        _make_interaction(alice),
        DeleteTarget(
            media_type="movie",
            title="Pending Flick",
            external_id=999,
            is_pending=True,
        ),
    )
    notif_ch.send.assert_not_awaited()

    # Last requester deletes movie -> "**Inception** has been deleted."
    await bot._on_delete_confirmed(_make_interaction(bob), movie)
    notif_ch.send.assert_awaited_once_with("**Inception** has been deleted.")

    # TV season deletion -> "**Severance** (Season 1) has been deleted."
    notif_ch.send.reset_mock()
    await db.create_request(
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
    arr.delete_series_season.return_value = False
    await bot._on_delete_confirmed(
        _make_interaction(alice),
        show,
        season=SeasonSelection(season_number=1),
    )
    notif_ch.send.assert_awaited_once_with("**Severance** (Season 1) has been deleted.")
