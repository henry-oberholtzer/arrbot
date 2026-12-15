"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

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
    DeleteConfirmView,
    DeleteTarget,
)

from .helpers import _make_interaction, _make_user


async def test_delete_cancels_pending_request_queue_db_and_approval(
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
    inter = _make_interaction(user, command_name="remove movie")
    await bot.handle_remove_command(inter, media_type="movie", name="Pending")

    view: DeleteConfirmView = inter.followup.send.await_args.kwargs["view"]
    assert isinstance(view.selected_item, DeleteTarget)
    assert view.selected_item.is_pending is True
    assert view.select.options[0].label == "Pending Flick [Pending]"

    confirm_inter = _make_interaction(user)
    await view.delete_button.callback(confirm_inter)

    arr.remove_from_queue.assert_awaited_once_with(
        "movie", 901, remove_from_client=True
    )
    updated_req = await db.get_request(req_incomplete.id)
    assert updated_req is not None
    assert updated_req.status == RequestStatus.CANCELLED
    updated_app = await db.get_approval(approval.id)
    assert updated_app is not None
    assert updated_app.status == ApprovalStatus.CANCELLED


async def test_max_requests_blocks_without_prompt_until_user_deletes(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        max_requests=1, max_gb=-1, require_for_deletions=False
    )
    now = datetime.now(UTC)
    existing = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Old Flick",
        external_id=10,
        arr_id=50,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=1),
    )
    # Incomplete request cancelled via /delete does NOT satisfy deletion requirement
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Pending Flick",
        external_id=11,
        size_gb=5.0,
        status=RequestStatus.PENDING_APPROVAL,
        created_at=now - timedelta(hours=2),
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

    edit_kwargs = inter.response.edit_message.await_args.kwargs
    assert "Request limit reached: 1/1" in edit_kwargs["content"]
    assert "remove a request with `/remove` before submitting" in edit_kwargs["content"]
    assert edit_kwargs["view"] is None
    arr.add_media.assert_not_awaited()

    # Cancelling incomplete request via /remove still leaves user blocked
    await bot._on_remove_confirmed(
        _make_interaction(user),
        DeleteTarget(
            media_type="movie",
            title="Pending Flick",
            external_id=11,
            is_pending=True,
        ),
    )
    inter_after_cancel = _make_interaction(user)
    await bot._on_request_selected(
        inter_after_cancel, media_type="movie", result=new_item
    )
    assert (
        "Request limit reached"
        in inter_after_cancel.response.edit_message.await_args.kwargs["content"]
    )
    arr.add_media.assert_not_awaited()

    # Removing the completed item via /remove allows the new request to proceed
    await bot._on_remove_confirmed(
        _make_interaction(user),
        LibraryItem(
            media_type="movie",
            arr_id=50,
            external_id=10,
            title="Old Flick",
            year=2020,
            size_on_disk_gb=10.0,
            monitored=True,
            has_file=True,
        ),
    )
    assert (await db.get_request(existing.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]

    inter_ok = _make_interaction(user)
    await bot._on_request_selected(inter_ok, media_type="movie", result=new_item)
    arr.add_media.assert_awaited_once_with(
        "movie", new_item, skip_duplicate_check=True, requester_id=201
    )
    assert (
        "Requested **Inception**"
        in inter_ok.response.edit_message.await_args.kwargs["content"]
    )


async def test_max_requests_with_out_of_window_deletion_and_pending_deletion_approval(
    make_bot,
) -> None:
    bot, arr, db, dispatcher = await make_bot(
        max_requests=1, max_gb=-1, require_for_deletions=True
    )
    now = datetime.now(UTC)
    # Out-of-window item (15 days ago) plus 1 in-window item (1 day ago)
    old_show = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Old Show",
        external_id=100,
        arr_id=55,
        size_gb=15.0,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=15),
    )
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Recent Movie",
        external_id=101,
        arr_id=56,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=1),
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
    # Nominate out-of-window show for deletion -> PENDING_DELETION counts as deleted
    await bot._on_remove_confirmed(
        _make_interaction(user),
        LibraryItem(
            media_type="tv",
            arr_id=55,
            external_id=100,
            title="Old Show",
            year=2020,
            size_on_disk_gb=15.0,
            monitored=True,
            has_file=True,
        ),
    )
    dispatcher.assert_awaited_once()
    assert (await db.get_request(old_show.id)).status == RequestStatus.PENDING_DELETION  # type: ignore[union-attr]

    # In-window count is still 1/1, but deletion since last request lets Inception proceed
    inter_ok = _make_interaction(user)
    await bot._on_request_selected(inter_ok, media_type="movie", result=new_item)
    arr.add_media.assert_awaited_once_with(
        "movie", new_item, skip_duplicate_check=True, requester_id=201
    )

    # Second request right away is blocked even if Recent Movie wasn't touched
    second_item = MediaSearchResult(
        media_type="movie",
        external_id=27206,
        title="Dune",
        year=2021,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27206, "title": "Dune"},
    )
    inter_blocked = _make_interaction(user)
    await bot._on_request_selected(
        inter_blocked, media_type="movie", result=second_item
    )
    assert (
        "Request limit reached"
        in inter_blocked.response.edit_message.await_args.kwargs["content"]
    )


async def test_max_gb_allows_pushing_over_limit_then_blocks_until_below(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        max_requests=-1, max_gb=20.0, require_for_deletions=False
    )
    first_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Existing Film",
        external_id=10,
        arr_id=50,
        size_gb=15.0,
        status=RequestStatus.COMPLETED,
    )
    big_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Big 4K",
        year=2024,
        overview="",
        poster_url=None,
        estimated_size_gb=20.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Big 4K"},
    )
    arr.add_media.return_value = LibraryItem(
        media_type="movie",
        arr_id=77,
        external_id=27205,
        title="Big 4K",
        year=2024,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
    )

    user = _make_user(201, "alice")
    # 15.0 GB < 20.0 GB -> allowed even though 15 + 20 > 20
    inter_push = _make_interaction(user)
    await bot._on_request_selected(inter_push, media_type="movie", result=big_item)
    arr.add_media.assert_awaited_once()

    # Mark Big 4K as downloading with 10.0 GB -> total is now 25.0 GB (>= 20.0 GB)
    big_req = next(
        r for r in await db.list_requests(user_id=201) if r.title == "Big 4K"
    )
    await db.update_request_status(big_req.id, RequestStatus.DOWNLOADING, size_gb=10.0)

    next_item = MediaSearchResult(
        media_type="movie",
        external_id=27206,
        title="Another Film",
        year=2024,
        overview="",
        poster_url=None,
        estimated_size_gb=1.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27206, "title": "Another Film"},
    )
    inter_over = _make_interaction(user)
    await bot._on_request_selected(inter_over, media_type="movie", result=next_item)
    over_msg = inter_over.response.edit_message.await_args.kwargs["content"]
    assert "Storage quota exceeded: 25.0 GB used (limit: 20.0 GB" in over_msg
    assert "below the limit" in over_msg

    # Remove Existing Film (15.0 GB) -> remaining usage is 10.0 GB (< 20.0 GB) -> allowed again
    await bot._on_remove_confirmed(
        _make_interaction(user),
        LibraryItem(
            media_type="movie",
            arr_id=50,
            external_id=10,
            title="Existing Film",
            year=2020,
            size_on_disk_gb=15.0,
            monitored=True,
            has_file=True,
        ),
    )
    assert (await db.get_request(first_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]

    inter_recovered = _make_interaction(user)
    await bot._on_request_selected(
        inter_recovered, media_type="movie", result=next_item
    )
    assert arr.add_media.await_count == 2
