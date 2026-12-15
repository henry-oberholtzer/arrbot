"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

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

from .helpers import _make_interaction, _make_user


async def test_multiple_users_can_request_same_item_and_safe_cancel_delete(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(max_requests=1, max_gb=50.0)
    item = MediaSearchResult(
        media_type="tv",
        external_id=371980,
        title="Severance",
        year=2022,
        overview="",
        poster_url=None,
        estimated_size_gb=15.0,
        in_library=True,
        arr_id=55,
        raw={"tvdbId": 371980, "title": "Severance"},
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="tv",
            arr_id=55,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
        ),
        queue_item=QueueItem(
            media_type="tv",
            queue_id=88,
            arr_id=55,
            external_id=371980,
            title="Severance",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=15.0,
            sizeleft_gb=7.5,
            progress_percent=50.0,
            timeleft="00:10:00",
        ),
    )

    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    # Alice and Bob both request the same show while downloading
    inter_a = _make_interaction(alice)
    await bot._on_request_selected(inter_a, media_type="tv", result=item)
    assert (
        "Added you to the active download"
        in inter_a.response.edit_message.await_args.kwargs["content"]
    )

    # Alice requesting again is rejected
    inter_a_dup = _make_interaction(alice)
    await bot._on_request_selected(inter_a_dup, media_type="tv", result=item)
    assert (
        "You already have an active request"
        in inter_a_dup.response.edit_message.await_args.kwargs["content"]
    )

    # Bob requesting succeeds
    inter_b = _make_interaction(bob)
    await bot._on_request_selected(inter_b, media_type="tv", result=item)
    assert (
        "Added you to the active download"
        in inter_b.response.edit_message.await_args.kwargs["content"]
    )

    active_reqs = await db.find_active_requests(media_type="tv", external_id=371980)
    assert [r.user_id for r in active_reqs] == [201, 202]

    # Alice cancels her incomplete request via /remove -> queue download is kept for Bob
    lib_item = arr.check_duplicate.return_value.library_item
    assert lib_item is not None
    await bot._on_remove_confirmed(_make_interaction(alice), lib_item)
    arr.remove_from_queue.assert_not_awaited()
    assert (await db.get_request(active_reqs[0].id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    assert (await db.get_request(active_reqs[1].id)).status == RequestStatus.DOWNLOADING  # type: ignore[union-attr]

    # Admin using /remove on a shared pending item ALSO keeps queue download for Bob
    admin = _make_user(100, "admin")
    admin_req = await db.create_request(
        user_id=100,
        username="admin",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=55,
        status=RequestStatus.DOWNLOADING,
    )
    await bot._on_remove_confirmed(_make_interaction(admin), lib_item)
    arr.remove_from_queue.assert_not_awaited()
    assert (await db.get_request(admin_req.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    assert (await db.get_request(active_reqs[1].id)).status == RequestStatus.DOWNLOADING  # type: ignore[union-attr]

    # Admin /delete removes the item immediately regardless of remaining requests
    await bot._on_delete_confirmed(
        _make_interaction(admin),
        LibraryItem(
            media_type="tv",
            arr_id=55,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=15.0,
            monitored=True,
            has_file=True,
        ),
    )
    arr.delete_media.assert_awaited_once_with("tv", 55, delete_files=True)
    assert (await db.get_request(active_reqs[1].id)).status == RequestStatus.DELETED  # type: ignore[union-attr]


async def test_multi_user_movie_request_tags_all_requesters_in_radarr(make_bot) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    movie = MediaSearchResult(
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

    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    # Alice submits movie -> add_media receives requester_id=201
    await bot._on_request_selected(
        _make_interaction(alice), media_type="movie", result=movie
    )
    arr.add_media.assert_awaited_once_with(
        "movie", movie, skip_duplicate_check=True, requester_id=201
    )

    # Bob requests the same movie while downloading in queue -> tag_requester("movie", 77, 202)
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=arr.add_media.return_value,
        queue_item=QueueItem(
            media_type="movie",
            queue_id=9,
            arr_id=77,
            external_id=27205,
            title="Inception",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=12.0,
            sizeleft_gb=6.0,
            progress_percent=50.0,
            timeleft="00:05:00",
        ),
    )
    await bot._on_request_selected(
        _make_interaction(bob), media_type="movie", result=movie
    )
    arr.tag_requester.assert_awaited_once_with("movie", 77, 202)
    assert (
        len(await db.find_active_requests(media_type="movie", external_id=27205)) == 2
    )


async def test_multi_user_tv_request_tags_all_requesters_in_sonarr(make_bot) -> None:
    bot, arr, _db, _ = await make_bot(require_for_requests=False)
    show = MediaSearchResult(
        media_type="tv",
        external_id=371980,
        title="Severance",
        year=2022,
        overview="Office.",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=False,
        arr_id=None,
        raw={"tvdbId": 371980, "title": "Severance"},
        seasons=(
            SeasonInfo(1, False, 9, 0, 9, 0.0),
            SeasonInfo(2, False, 10, 0, 10, 0.0),
        ),
        series_status="continuing",
    )
    arr.add_media.return_value = LibraryItem(
        media_type="tv",
        arr_id=55,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
        seasons=show.seasons,
    )

    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    # Alice submits Season 1 -> add_media receives requester_id=201
    await bot._on_request_selected(
        _make_interaction(alice),
        media_type="tv",
        result=show,
        season=SeasonSelection(season_number=1),
    )
    arr.add_media.assert_awaited_once_with(
        "tv",
        show,
        skip_duplicate_check=True,
        season=SeasonSelection(season_number=1),
        requester_id=201,
    )

    # Bob requests Season 1 while it's downloading -> tag_requester("tv", 55, 202)
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=arr.add_media.return_value,
        queue_item=QueueItem(
            media_type="tv",
            queue_id=12,
            arr_id=55,
            external_id=371980,
            title="Severance S01E01",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=1.0,
            sizeleft_gb=0.5,
            progress_percent=50.0,
            timeleft="00:05:00",
            season_number=1,
        ),
    )
    await bot._on_request_selected(
        _make_interaction(bob),
        media_type="tv",
        result=show,
        season=SeasonSelection(season_number=1),
    )
    arr.tag_requester.assert_awaited_once_with("tv", 55, 202)


async def test_attaching_to_existing_item_propagates_status_to_all_users(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    bob = _make_user(202, "bob")

    # Alice has a PENDING movie; Bob requests it while it is downloading in queue -> both become DOWNLOADING
    alice_movie = await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Dune",
        external_id=438631,
        arr_id=None,
        size_gb=0.0,
        status=RequestStatus.PENDING,
    )
    dune = MediaSearchResult(
        media_type="movie",
        external_id=438631,
        title="Dune",
        year=2021,
        overview="",
        poster_url=None,
        estimated_size_gb=14.0,
        in_library=True,
        arr_id=44,
        raw={"tmdbId": 438631, "title": "Dune"},
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="movie",
            arr_id=44,
            external_id=438631,
            title="Dune",
            year=2021,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
        ),
        queue_item=QueueItem(
            media_type="movie",
            queue_id=31,
            arr_id=44,
            external_id=438631,
            title="Dune",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=14.0,
            sizeleft_gb=7.0,
            progress_percent=50.0,
            timeleft="00:05:00",
        ),
    )
    await bot._on_request_selected(
        _make_interaction(bob), media_type="movie", result=dune
    )
    arr.tag_requester.assert_awaited_once_with("movie", 44, 202)
    alice_mid = await db.get_request(alice_movie.id)
    assert alice_mid is not None
    assert alice_mid.status == RequestStatus.DOWNLOADING
    assert alice_mid.arr_id == 44

    # Carol requests Dune after it finished downloading -> all users' rows become COMPLETED with size_gb
    carol = _make_user(203, "carol")
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="movie",
            arr_id=44,
            external_id=438631,
            title="Dune",
            year=2021,
            size_on_disk_gb=14.5,
            monitored=True,
            has_file=True,
        )
    )
    await bot._on_request_selected(
        _make_interaction(carol), media_type="movie", result=dune
    )
    for uid in (201, 202, 203):
        reqs = await db.list_requests(user_id=uid)
        assert len(reqs) == 1
        assert reqs[0].status == RequestStatus.COMPLETED
        assert reqs[0].arr_id == 44
    assert (await db.get_request(alice_movie.id)).size_gb == 14.5  # type: ignore[union-attr]


async def test_weighted_requests_bot_allows_shared_item_but_blocks_solo_item(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        max_requests=1, max_gb=50.0, weighted_requests=True
    )
    alice = _make_user(201, "alice")

    # Alice and Bob share Movie 1 (0.5 each), and Bob also has Movie 2 (1.0)
    for uid, name in ((201, "alice"), (202, "bob")):
        await db.create_request(
            user_id=uid,
            username=name,
            media_type="movie",
            title="Shared Movie",
            external_id=100,
            arr_id=10,
            size_gb=20.0,
            status=RequestStatus.COMPLETED,
        )
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Bob Film",
        external_id=200,
        arr_id=20,
        size_gb=10.0,
        status=RequestStatus.DOWNLOADING,
    )

    # Solo Movie 3 -> incoming weight 1.0 -> 0.5 + 1.0 > 1 -> blocked
    solo_movie = MediaSearchResult(
        media_type="movie",
        external_id=300,
        title="Solo Film",
        year=2024,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 300, "title": "Solo Film"},
    )
    inter_solo = _make_interaction(alice)
    await bot._on_request_selected(inter_solo, media_type="movie", result=solo_movie)
    assert (
        "Request limit reached: 0.5/1"
        in inter_solo.response.edit_message.await_args.kwargs["content"]
    )
    arr.add_media.assert_not_awaited()

    # Joining Bob's downloading Movie 2 -> incoming weight 0.5 -> 0.5 + 0.5 <= 1 -> allowed
    bob_movie = MediaSearchResult(
        media_type="movie",
        external_id=200,
        title="Bob Film",
        year=2024,
        overview="",
        poster_url=None,
        estimated_size_gb=10.0,
        in_library=True,
        arr_id=20,
        raw={"tmdbId": 200, "title": "Bob Film"},
    )
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="movie",
            arr_id=20,
            external_id=200,
            title="Bob Film",
            year=2024,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
        ),
        queue_item=QueueItem(
            media_type="movie",
            queue_id=5,
            arr_id=20,
            external_id=200,
            title="Bob Film",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=10.0,
            sizeleft_gb=5.0,
            progress_percent=50.0,
            timeleft="00:05:00",
        ),
    )
    inter_join = _make_interaction(alice)
    await bot._on_request_selected(inter_join, media_type="movie", result=bob_movie)
    assert (
        "Added you to the active download"
        in inter_join.response.edit_message.await_args.kwargs["content"]
    )
    arr.tag_requester.assert_awaited_once_with("movie", 20, 201)
