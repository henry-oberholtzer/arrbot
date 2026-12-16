"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

import discord

from arrbot.arr_service import (
    DuplicateCheckResult,
    LibraryItem,
    MediaSearchResult,
    QueueItem,
    SeasonInfo,
    SeasonSelection,
)
from arrbot.db import (
    RequestStatus,
)
from arrbot.views import (
    RequestConfirmView,
)

from .helpers import _make_interaction, _make_user


async def test_completed_request_double_checked_against_arr_reconciles_stale_db(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(max_requests=1, max_gb=50.0)
    stale = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=5,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )
    item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="",
        poster_url=None,
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
    # Not in Radarr library anymore (deleted externally)
    arr.check_duplicate.return_value = DuplicateCheckResult()
    arr.find_in_library.return_value = None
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

    alice = _make_user(201, "alice")
    inter = _make_interaction(alice)
    await bot._on_request_selected(inter, media_type="movie", result=item)

    arr.find_in_library.assert_awaited_once_with("movie", 27205)
    arr.add_media.assert_awaited_once_with(
        "movie", item, skip_duplicate_check=True, requester_id=201
    )
    stale_after = await db.get_request(stale.id)
    assert stale_after is not None
    assert stale_after.status == RequestStatus.DELETED
    assert (
        "Requested **Inception** successfully!"
        in inter.response.edit_message.await_args.kwargs["content"]
    )

    # If Radarr confirms it IS present with has_file=True, Carol attaches (tags + COMPLETED) without re-adding
    arr.add_media.reset_mock()
    arr.find_in_library.reset_mock()
    completed = await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=77,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="movie",
            arr_id=77,
            external_id=27205,
            title="Inception",
            year=2010,
            size_on_disk_gb=12.0,
            monitored=True,
            has_file=True,
        )
    )
    inter2 = _make_interaction(_make_user(203, "carol"))
    await bot._on_request_selected(inter2, media_type="movie", result=item)
    assert (
        "Added you to **Inception** (already in library)!"
        in inter2.response.edit_message.await_args.kwargs["content"]
    )
    arr.tag_requester.assert_awaited_once_with("movie", 77, 203)
    arr.add_media.assert_not_awaited()
    arr.search_existing.assert_not_awaited()
    assert (await db.get_request(completed.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    carol_reqs = await db.list_requests(user_id=203)
    assert len(carol_reqs) == 1
    assert carol_reqs[0].status == RequestStatus.COMPLETED
    assert carol_reqs[0].arr_id == 77


async def test_existing_library_item_without_file_triggers_search_option_b(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot()
    stale = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Dune",
        external_id=438631,
        arr_id=19,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
    )
    item = MediaSearchResult(
        media_type="movie",
        external_id=438631,
        title="Dune",
        year=2021,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=True,
        arr_id=19,
        raw={"tmdbId": 438631, "title": "Dune"},
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="movie",
            arr_id=19,
            external_id=438631,
            title="Dune",
            year=2021,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
        )
    )

    bob = _make_user(202, "bob")
    inter = _make_interaction(bob)
    await bot._on_request_selected(inter, media_type="movie", result=item)

    arr.add_media.assert_not_awaited()
    arr.search_existing.assert_awaited_once_with("movie", 19)
    assert (
        "Triggered search for **Dune**"
        in inter.response.edit_message.await_args.kwargs["content"]
    )
    assert (await db.get_request(stale.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    bob_reqs = await db.list_requests(user_id=202)
    assert len(bob_reqs) == 1
    assert bob_reqs[0].arr_id == 19
    assert bob_reqs[0].status == RequestStatus.PENDING


async def test_request_tv_allows_selecting_season_and_future_even_when_show_in_library(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    show = MediaSearchResult(
        media_type="tv",
        external_id=371980,
        title="Severance",
        year=2022,
        overview="Office mystery.",
        poster_url="https://img/sev.jpg",
        estimated_size_gb=10.0,
        in_library=True,
        arr_id=15,
        raw={"tvdbId": 371980, "title": "Severance", "status": "continuing"},
        seasons=(
            SeasonInfo(1, True, 9, 9, 9, 18.0),
            SeasonInfo(2, False, 10, 0, 10, 0.0),
        ),
        series_status="continuing",
    )
    lib_show = LibraryItem(
        media_type="tv",
        arr_id=15,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=18.0,
        monitored=True,
        has_file=True,
        seasons=show.seasons,
        series_status="continuing",
    )
    arr.search.return_value = [show]
    arr.check_duplicate.return_value = DuplicateCheckResult(library_item=lib_show)
    arr.find_in_library.return_value = lib_show

    user = _make_user(201, "alice")
    inter = _make_interaction(user, command_name="request tv")
    await bot.handle_request_command(inter, media_type="tv", name="Severance")

    view: RequestConfirmView = inter.followup.send.await_args.kwargs["view"]
    assert view.season_select is not None
    assert [opt.value for opt in view.season_select.options] == ["future", "2", "1"]
    assert all(opt.description is None for opt in view.season_select.options)
    assert view.selected_season == SeasonSelection(season_number=2)

    # Choosing Season 1 (already downloaded) attaches user with tag + COMPLETED without re-searching
    s1_inter = _make_interaction(user)
    await bot._on_request_selected(
        s1_inter,
        media_type="tv",
        result=show,
        season=SeasonSelection(season_number=1),
    )
    assert (
        "Added you to **Severance (Season 1)** (already in library)!"
        in s1_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.tag_requester.assert_awaited_once_with("tv", 15, 201)
    arr.request_series_season.assert_not_awaited()

    # Submitting Season 2 on existing library series calls request_series_season
    submit_inter = _make_interaction(user)
    await view.submit_button.callback(submit_inter)
    arr.request_series_season.assert_awaited_once_with(
        15, SeasonSelection(season_number=2), requester_id=201
    )
    assert "Season 2" in submit_inter.response.edit_message.await_args.kwargs["content"]

    # Requesting Future Seasons also succeeds with baseline_season_number=2
    fut_inter = _make_interaction(user)
    await bot._on_request_selected(
        fut_inter,
        media_type="tv",
        result=show,
        season=SeasonSelection(future_seasons=True),
    )
    assert arr.request_series_season.await_count == 2
    reqs = await db.list_requests(user_id=201)
    assert [
        (r.season_mode, r.season_number, r.baseline_season_number, r.status)
        for r in reqs
    ] == [
        ("future", None, 2, RequestStatus.PENDING),
        ("season", 2, None, RequestStatus.PENDING),
        ("season", 1, None, RequestStatus.COMPLETED),
    ]

    # /library displays season labels
    lib_inter = _make_interaction(user, command_name="library")
    await bot.handle_library_command(lib_inter)
    lib_embed: discord.Embed = lib_inter.followup.send.await_args.kwargs["embed"]
    lib_text = lib_embed.description or ""
    assert "Severance (Season 2)" in lib_text
    assert "Severance (Future Seasons)" in lib_text


async def test_tv_season_reconcile_cancel_and_quota_release_preserve_other_seasons(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(max_requests=2, require_for_requests=False)
    user = _make_user(201, "alice")

    # Stale COMPLETED request for Season 1 where Sonarr no longer has files for Season 1
    stale_s1 = await db.create_request(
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
    s2_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.DOWNLOADING,
        season_mode="season",
        season_number=2,
    )

    # Cancelling Season 2 when Season 1 is still active unmonitors Season 2 instead of deleting series
    arr.find_in_queue.return_value = QueueItem(
        media_type="tv",
        queue_id=701,
        arr_id=15,
        external_id=371980,
        title="Severance S02E01",
        status="downloading",
        tracked_download_status="ok",
        tracked_download_state="downloading",
        size_gb=1.0,
        sizeleft_gb=0.5,
        progress_percent=50.0,
        timeleft="00:02:00",
        season_number=2,
    )
    cancel_inter = _make_interaction(user)
    await bot._on_remove_confirmed(
        cancel_inter,
        LibraryItem(
            media_type="tv",
            arr_id=15,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
        ),
        season=SeasonSelection(season_number=2),
    )
    arr.remove_from_queue.assert_awaited_once_with("tv", 701, remove_from_client=True)
    arr.unmonitor_series_season.assert_awaited_once_with(
        15, SeasonSelection(season_number=2)
    )
    arr.delete_media.assert_not_awaited()
    assert (await db.get_request(s2_req.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]

    # Re-requesting Season 1 when files are gone clears stale COMPLETED row and re-requests
    show = MediaSearchResult(
        media_type="tv",
        external_id=371980,
        title="Severance",
        year=2022,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=True,
        arr_id=15,
        raw={"tvdbId": 371980, "title": "Severance"},
        seasons=(SeasonInfo(1, False, 9, 0, 9, 0.0),),
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="tv",
            arr_id=15,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
            seasons=(SeasonInfo(1, False, 9, 0, 9, 0.0),),
        )
    )
    req_s1_again = _make_interaction(user)
    await bot._on_request_selected(
        req_s1_again,
        media_type="tv",
        result=show,
        season=SeasonSelection(season_number=1),
    )
    assert (await db.get_request(stale_s1.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    arr.request_series_season.assert_awaited_with(
        15, SeasonSelection(season_number=1), requester_id=201
    )


async def test_tv_season_pack_completed_request_with_partial_episodes_not_marked_deleted(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    user = _make_user(201, "alice")
    pack_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        size_gb=16.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=2,
        first_episode_notified=True,
    )
    show = MediaSearchResult(
        media_type="tv",
        external_id=371980,
        title="Severance",
        year=2022,
        overview="",
        poster_url=None,
        estimated_size_gb=16.0,
        in_library=True,
        arr_id=15,
        raw={"tvdbId": 371980, "title": "Severance"},
        seasons=(SeasonInfo(2, True, 10, 8, 10, 16.0),),
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="tv",
            arr_id=15,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=16.0,
            monitored=True,
            has_file=True,
            seasons=(SeasonInfo(2, True, 10, 8, 10, 16.0),),
        )
    )
    inter = _make_interaction(user)
    await bot._on_request_selected(
        inter,
        media_type="tv",
        result=show,
        season=SeasonSelection(season_number=2),
    )
    row = await db.get_request(pack_req.id)
    assert row is not None
    assert row.status == RequestStatus.COMPLETED
    assert (
        "already have an active request"
        in inter.response.edit_message.await_args.kwargs["content"]
    )


async def test_future_seasons_request_rejected_for_ended_series(make_bot) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    user = _make_user(201, "alice")

    ended_show = MediaSearchResult(
        media_type="tv",
        external_id=9001,
        title="Ended Show",
        year=2015,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=False,
        arr_id=None,
        raw={"tvdbId": 9001, "title": "Ended Show", "status": "ended"},
        seasons=(SeasonInfo(1, False, 10, 0, 10, 0.0),),
        series_status="ended",
    )
    inter1 = _make_interaction(user)
    await bot._on_request_selected(
        inter1,
        media_type="tv",
        result=ended_show,
        season=SeasonSelection(future_seasons=True),
    )
    assert (
        "has ended and is not eligible for future season requests"
        in inter1.response.edit_message.await_args.kwargs["content"]
    )
    arr.add_media.assert_not_awaited()
    assert await db.list_requests(user_id=201) == []

    # Also rejected when search result appeared continuing but library item is ended
    stale_result = MediaSearchResult(
        media_type="tv",
        external_id=9002,
        title="Recently Ended Show",
        year=2020,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=True,
        arr_id=77,
        raw={"tvdbId": 9002, "title": "Recently Ended Show", "status": "continuing"},
        seasons=(SeasonInfo(1, True, 10, 10, 10, 10.0),),
        series_status="continuing",
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="tv",
            arr_id=77,
            external_id=9002,
            title="Recently Ended Show",
            year=2020,
            size_on_disk_gb=10.0,
            monitored=True,
            has_file=True,
            seasons=(SeasonInfo(1, True, 10, 10, 10, 10.0),),
            series_status="ended",
        )
    )
    inter2 = _make_interaction(user)
    await bot._on_request_selected(
        inter2,
        media_type="tv",
        result=stale_result,
        season=SeasonSelection(future_seasons=True),
    )
    assert (
        "has ended and is not eligible for future season requests"
        in inter2.response.edit_message.await_args.kwargs["content"]
    )
    arr.request_series_season.assert_not_awaited()
    assert await db.list_requests(user_id=201) == []
