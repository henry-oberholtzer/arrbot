"""Unit tests for /remove and admin-only /delete slash commands and flows."""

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
    ApprovalStatus,
    RequestStatus,
)
from arrbot.views import (
    DeleteConfirmView,
    DeleteTarget,
    RemoveConfirmView,
)

from .helpers import _make_interaction, _make_user


async def test_remove_flow_confirm_and_admin_delete_routing(make_bot) -> None:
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

    # Non-admin queues sole completed removal for approval
    rem_inter = _make_interaction(regular, command_name="remove movie")
    await bot.handle_remove_command(rem_inter, media_type="movie", name="incep")

    remove_view: RemoveConfirmView = rem_inter.followup.send.await_args.kwargs["view"]
    assert isinstance(remove_view, RemoveConfirmView)
    assert remove_view.remove_button.label == "Remove"
    assert isinstance(remove_view.selected_item, DeleteTarget)
    assert remove_view.selected_item.is_pending is False
    assert remove_view.season_select is None
    assert (
        rem_inter.followup.send.await_args.kwargs["embed"].title == "Inception (2010)"
    )

    confirm_inter = _make_interaction(regular)
    await remove_view.remove_button.callback(confirm_inter)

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

    # Recreate active request and verify admin /delete executes deletion immediately across requests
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
    # Any open approval on that deleted item is also cancelled
    resolved_app = await db.get_approval(pending[0].id)
    assert resolved_app is not None
    assert resolved_app.status == ApprovalStatus.CANCELLED


async def test_remove_constrains_all_callers_to_own_requests_and_labels_pending(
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
    admin = _make_user(100, "admin_bob")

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

    # Neither Alice nor Admin can see Bob's movie or unclaimed movie via /remove
    arr.list_library.return_value = [unclaimed_movie, bob_movie]
    for caller in (alice, admin):
        followup_msg = SimpleNamespace(delete=AsyncMock())
        denied_inter = _make_interaction(caller, command_name="remove movie")
        denied_inter.followup.send.return_value = followup_msg
        await bot.handle_remove_command(denied_inter, media_type="movie", name="Movie")
        denied_kwargs = denied_inter.followup.send.await_args.kwargs
        assert "No active or pending movie in your requests" in denied_kwargs["content"]
        followup_msg.delete.assert_awaited_once_with(
            delay=REQUEST_DISMISS_AFTER_SECONDS
        )
        assert "view" not in denied_kwargs

        direct_denied = _make_interaction(caller)
        await bot._on_remove_confirmed(direct_denied, bob_movie)
        assert (
            "do not have an active request"
            in direct_denied.response.edit_message.await_args.kwargs["content"]
        )
    arr.delete_media.assert_not_awaited()

    # Non-admin Alice sees her PENDING_APPROVAL movie clearly labeled [Pending] and cancels it immediately
    pending_inter = _make_interaction(alice, command_name="remove movie")
    await bot.handle_remove_command(pending_inter, media_type="movie", name="Pending")
    pending_view: RemoveConfirmView = pending_inter.followup.send.await_args.kwargs[
        "view"
    ]
    assert pending_view.select.options[0].label == "Pending Flick [Pending]"
    assert pending_inter.followup.send.await_args.kwargs["embed"].title == (
        "Pending Flick [Pending]"
    )
    cancel_pending_inter = _make_interaction(alice)
    await pending_view.remove_button.callback(cancel_pending_inter)
    assert (await db.get_request(pending_alice.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    dispatcher.assert_not_awaited()

    # Alice running /remove tv Severance sees ONLY Season 2 [Pending] and Season 1 (NOT Bob's Season 3)
    arr.list_library.return_value = [ready_show]
    tv_inter = _make_interaction(alice, command_name="remove tv")
    await bot.handle_remove_command(tv_inter, media_type="tv", name="Severance")
    remove_view: RemoveConfirmView = tv_inter.followup.send.await_args.kwargs["view"]
    assert remove_view.season_select is not None
    assert [opt.value for opt in remove_view.season_select.options] == ["2", "1"]
    assert [opt.label for opt in remove_view.season_select.options] == [
        "Season 2 [Pending]",
        "Season 1",
    ]

    # Removing pending Season 2 cancels immediately (no admin approval) and unmonitors Season 2
    del_s2_inter = _make_interaction(alice)
    await remove_view.remove_button.callback(del_s2_inter)
    dispatcher.assert_not_awaited()
    arr.unmonitor_series_season.assert_awaited_once_with(
        15, SeasonSelection(season_number=2)
    )
    assert (await db.get_request(s2_alice.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    assert (await db.get_request(s1_alice.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    assert (await db.get_request(s3_bob.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]

    # Removing completed Season 1 (sole requester on Season 1) requires admin deletion approval for non-admin
    tv_inter_s1 = _make_interaction(alice, command_name="remove tv")
    await bot.handle_remove_command(tv_inter_s1, media_type="tv", name="Severance")
    view_s1: RemoveConfirmView = tv_inter_s1.followup.send.await_args.kwargs["view"]
    assert view_s1.season_select is not None
    assert [opt.value for opt in view_s1.season_select.options] == ["1"]
    await view_s1.remove_button.callback(_make_interaction(alice))
    dispatcher.assert_awaited_once()
    pending_approvals = await db.list_pending_approvals(
        action_type=ApprovalActionType.DELETE
    )
    assert len(pending_approvals) == 1
    assert pending_approvals[0].season_number == 1
    assert (await db.get_request(s1_alice.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]

    # Admin running /remove on their own sole request deletes immediately without self-approval
    admin_movie = LibraryItem(
        media_type="movie",
        arr_id=22,
        external_id=222,
        title="Admin Solo Film",
        year=2024,
        size_on_disk_gb=7.0,
        monitored=True,
        has_file=True,
    )
    arr.list_library.return_value = [admin_movie]
    admin_req = await db.create_request(
        user_id=100,
        username="admin_bob",
        media_type="movie",
        title="Admin Solo Film",
        external_id=222,
        arr_id=22,
        size_gb=7.0,
        status=RequestStatus.COMPLETED,
    )
    dispatcher.reset_mock()
    admin_rem_inter = _make_interaction(admin, command_name="remove movie")
    await bot.handle_remove_command(
        admin_rem_inter, media_type="movie", name="Admin Solo"
    )
    admin_rem_view: RemoveConfirmView = admin_rem_inter.followup.send.await_args.kwargs[
        "view"
    ]
    await admin_rem_view.remove_button.callback(_make_interaction(admin))
    dispatcher.assert_not_awaited()
    arr.delete_media.assert_awaited_once_with("movie", 22, delete_files=True)
    assert (await db.get_request(admin_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]


async def test_remove_shared_completed_media_retains_for_both_users_and_admins(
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

    admin = _make_user(100, "admin_bob")
    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")
    admin_req = await db.create_request(
        user_id=100,
        username="admin_bob",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=44,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )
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

    # Admin using /remove releases ONLY their own request -> kept for Alice & Bob
    admin_inter = _make_interaction(admin)
    await bot._on_remove_confirmed(admin_inter, movie)
    assert (await db.get_request(admin_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(alice_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    assert (await db.get_request(bob_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    assert (
        "kept for other requester"
        in admin_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.untag_label.assert_awaited_once_with("movie", 44, "100")
    arr.delete_media.assert_not_awaited()
    dispatcher.assert_not_awaited()

    # Next requester (Alice) releases her request -> marked deleted immediately without admin approval
    arr.untag_label.reset_mock()
    alice_inter = _make_interaction(alice)
    await bot._on_remove_confirmed(alice_inter, movie)
    assert (await db.get_request(alice_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(bob_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    arr.untag_label.assert_awaited_once_with("movie", 44, "201")
    dispatcher.assert_not_awaited()
    arr.delete_media.assert_not_awaited()

    # Last remaining requester (Bob) removing now requires admin approval
    bob_inter = _make_interaction(bob)
    await bot._on_remove_confirmed(bob_inter, movie)
    assert (await db.get_request(bob_req.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]
    dispatcher.assert_awaited_once()
    arr.delete_media.assert_not_awaited()


async def test_remove_approval_routes_to_admin_channel_end_to_end(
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
    await bot._on_remove_confirmed(confirm_inter, lib_item)

    admin_ch.send.assert_awaited_once()
    notif_ch.send.assert_not_awaited()

    pending = await db.list_pending_approvals(action_type=ApprovalActionType.DELETE)
    assert len(pending) == 1
    assert pending[0].channel_id == 7777
    assert pending[0].message_id == 9101


async def test_deletions_post_to_notification_channel_only_when_media_deleted(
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

    admin = _make_user(100, "admin_bob")
    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    # Shared movie release via /remove -> NOT posted to notification channel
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
    await bot._on_remove_confirmed(_make_interaction(alice), movie)
    notif_ch.send.assert_not_awaited()

    # Pending cancellation via /remove -> NOT posted to notification channel
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Pending Flick",
        external_id=999,
        status=RequestStatus.PENDING,
    )
    await bot._on_remove_confirmed(
        _make_interaction(alice),
        DeleteTarget(
            media_type="movie",
            title="Pending Flick",
            external_id=999,
            is_pending=True,
        ),
    )
    notif_ch.send.assert_not_awaited()

    # Last requester removes movie -> "**Inception** has been deleted."
    await bot._on_remove_confirmed(_make_interaction(bob), movie)
    notif_ch.send.assert_awaited_once_with("**Inception** has been deleted.")

    # Admin /delete movie while multiple requests exist -> "**Inception** has been deleted."
    notif_ch.send.reset_mock()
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
    await bot._on_delete_confirmed(_make_interaction(admin), movie)
    notif_ch.send.assert_awaited_once_with("**Inception** has been deleted.")

    # TV season deletion via /remove -> "**Severance** (Season 1) has been deleted."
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
    await bot._on_remove_confirmed(
        _make_interaction(alice),
        show,
        season=SeasonSelection(season_number=1),
    )
    notif_ch.send.assert_awaited_once_with("**Severance** (Season 1) has been deleted.")

    # TV season deletion via admin /delete with multiple requests -> "**Severance** (Season 1) has been deleted."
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
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
    )
    await bot._on_delete_confirmed(
        _make_interaction(admin),
        show,
        season=SeasonSelection(season_number=1),
    )
    notif_ch.send.assert_awaited_once_with("**Severance** (Season 1) has been deleted.")


async def test_admin_delete_command_enforces_admin_and_removes_regardless_of_requests(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        notification_channel_id=8888,
        require_for_deletions=True,
    )
    notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
    bot.get_channel = MagicMock(return_value=notif_ch)  # type: ignore[method-assign]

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
    show = LibraryItem(
        media_type="tv",
        arr_id=15,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=24.0,
        monitored=True,
        has_file=True,
        seasons=(
            SeasonInfo(1, True, 9, 9, 9, 18.0),
            SeasonInfo(2, True, 4, 2, 10, 6.0),
        ),
        series_status="continuing",
    )

    alice = _make_user(201, "alice")
    admin = _make_user(100, "admin_bob")

    # Non-admin is rejected from /delete command and confirmation callback
    non_admin_inter = _make_interaction(alice, command_name="delete movie")
    await bot.handle_delete_command(non_admin_inter, media_type="movie", name="Movie")
    assert (
        "Only designated admins"
        in non_admin_inter.response.send_message.await_args.kwargs["content"]
    )
    non_admin_confirm = _make_interaction(alice)
    await bot._on_delete_confirmed(non_admin_confirm, unclaimed_movie)
    assert (
        "Only designated admins"
        in non_admin_confirm.response.edit_message.await_args.kwargs["content"]
    )
    arr.delete_media.assert_not_awaited()

    # Multiple users have requests on Season 1, Season 2, and Future Seasons
    s1_alice = await db.create_request(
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
    s1_bob = await db.create_request(
        user_id=202,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
    )
    s2_bob = await db.create_request(
        user_id=202,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.DOWNLOADING,
        season_mode="season",
        season_number=2,
    )
    future_alice = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.PENDING,
        season_mode="future",
    )

    arr.list_library.return_value = [show]
    admin_tv_inter = _make_interaction(admin, command_name="delete tv")
    await bot.handle_delete_command(admin_tv_inter, media_type="tv", name="Severance")
    delete_view: DeleteConfirmView = admin_tv_inter.followup.send.await_args.kwargs[
        "view"
    ]
    assert isinstance(delete_view, DeleteConfirmView)
    assert delete_view.delete_button.label == "Delete"
    assert delete_view.season_select is not None
    assert [opt.value for opt in delete_view.season_select.options] == [
        "future",
        "2",
        "1",
    ]

    # Admin selects Season 1 -> removes Season 1 regardless of Alice & Bob's requests
    delete_view.select_season(SeasonSelection(season_number=1))
    arr.delete_series_season.return_value = False
    await delete_view.delete_button.callback(_make_interaction(admin))
    arr.delete_series_season.assert_awaited_once_with(15, 1)
    assert (await db.get_request(s1_alice.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(s1_bob.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(s2_bob.id)).status == RequestStatus.DOWNLOADING  # type: ignore[union-attr]
    notif_ch.send.assert_awaited_once_with("**Severance** (Season 1) has been deleted.")

    # Admin deletes Future Seasons -> unmonitors future seasons and cancels future request
    notif_ch.send.reset_mock()
    await bot._on_delete_confirmed(
        _make_interaction(admin),
        show,
        season=SeasonSelection(future_seasons=True),
    )
    arr.unmonitor_series_season.assert_awaited_once_with(
        15, SeasonSelection(future_seasons=True)
    )
    assert (await db.get_request(future_alice.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    notif_ch.send.assert_not_awaited()

    # Admin deletes unclaimed movie immediately
    arr.list_library.return_value = [unclaimed_movie]
    admin_mov_inter = _make_interaction(admin, command_name="delete movie")
    await bot.handle_delete_command(
        admin_mov_inter, media_type="movie", name="Unclaimed"
    )
    mov_view: DeleteConfirmView = admin_mov_inter.followup.send.await_args.kwargs[
        "view"
    ]
    await mov_view.delete_button.callback(_make_interaction(admin))
    arr.delete_media.assert_awaited_once_with("movie", 10, delete_files=True)
    notif_ch.send.assert_awaited_once_with("**Unclaimed Movie** has been deleted.")


async def test_remove_and_delete_edge_cases(make_bot) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    notif_ch = SimpleNamespace(id=8888, send=AsyncMock())
    bot.get_channel = MagicMock(return_value=notif_ch)  # type: ignore[method-assign]

    alice = _make_user(201, "alice")
    admin = _make_user(100, "admin_bob")

    # Empty queries return immediate ephemeral errors
    empty_rem = _make_interaction(alice, command_name="remove movie")
    await bot.handle_remove_command(empty_rem, media_type="movie", name="   ")
    assert (
        "non-empty title"
        in empty_rem.response.send_message.await_args.kwargs["content"]
    )

    empty_del = _make_interaction(admin, command_name="delete movie")
    await bot.handle_delete_command(empty_del, media_type="movie", name="   ")
    assert (
        "non-empty title"
        in empty_del.response.send_message.await_args.kwargs["content"]
    )

    # Admin /delete with no library match
    arr.list_library.return_value = []
    no_match_del = _make_interaction(admin, command_name="delete movie")
    await bot.handle_delete_command(no_match_del, media_type="movie", name="Missing")
    assert (
        "No movie in the library matches"
        in no_match_del.followup.send.await_args.kwargs["content"]
    )

    # Admin /delete when last season removal removes entire series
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
    pending_s2 = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.PENDING_APPROVAL,
        season_mode="season",
        season_number=2,
    )
    arr.delete_series_season.return_value = True
    full_del_inter = _make_interaction(admin)
    await bot._on_delete_confirmed(
        full_del_inter,
        show,
        season=SeasonSelection(season_number=1),
    )
    assert (
        "no remaining seasons"
        in full_del_inter.response.edit_message.await_args.kwargs["content"]
    )
    assert (await db.get_request(pending_s2.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    notif_ch.send.assert_awaited_once_with("**Severance** (Season 1) has been deleted.")

    # Admin /delete when item is no longer in library (arr_id=None)
    orphan_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Gone Movie",
        external_id=777,
        arr_id=None,
        status=RequestStatus.COMPLETED,
    )
    arr.find_in_library.return_value = None
    orphan_inter = _make_interaction(admin)
    await bot._on_delete_confirmed(
        orphan_inter,
        DeleteTarget(
            media_type="movie",
            title="Gone Movie",
            external_id=777,
            arr_id=None,
        ),
    )
    assert (
        "not found in library"
        in orphan_inter.response.edit_message.await_args.kwargs["content"]
    )
    assert (await db.get_request(orphan_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
