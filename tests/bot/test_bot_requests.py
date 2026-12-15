"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from arrbot.arr_service import (
    DuplicateCheckResult,
    LibraryItem,
    MediaSearchResult,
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
    RequestConfirmView,
    build_media_preview_embed,
)

from .helpers import _make_interaction, _make_user


async def test_request_movie_search_and_direct_submit(make_bot) -> None:
    bot, arr, db, dispatcher = await make_bot(require_for_requests=False)
    search_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url="https://img/inception.jpg",
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
    arr.search.return_value = [search_item]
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
    inter = _make_interaction(user, command_name="request movie")
    await bot.handle_request_command(inter, media_type="movie", name="Inception")

    arr.search.assert_awaited_once_with("movie", "Inception", limit=10)
    sent_kwargs = inter.followup.send.await_args.kwargs
    view = sent_kwargs["view"]
    embed: discord.Embed = sent_kwargs["embed"]
    assert isinstance(view, RequestConfirmView)
    assert embed.title == "Inception (2010)"
    assert embed.image.url == "https://img/inception.jpg"

    # Unauthorized user clicking select or submit is rejected
    stranger_inter = _make_interaction(_make_user(999, "stranger"))
    view.select._values = ["0"]
    await view.select.callback(stranger_inter)
    stranger_inter.response.send_message.assert_awaited_once()
    assert "Only the user" in stranger_inter.response.send_message.await_args.args[0]

    stranger_submit_inter = _make_interaction(_make_user(999, "stranger"))
    await view.submit_button.callback(stranger_submit_inter)
    stranger_submit_inter.response.send_message.assert_awaited_once()
    assert (
        "Only the user"
        in stranger_submit_inter.response.send_message.await_args.args[0]
    )

    # Requester clicks Submit to confirm the request
    submit_inter = _make_interaction(user)
    await view.submit_button.callback(submit_inter)

    arr.add_media.assert_awaited_once_with(
        "movie", search_item, skip_duplicate_check=True, requester_id=201
    )
    dispatcher.assert_not_awaited()
    reqs = await db.list_requests(user_id=201)
    assert len(reqs) == 1
    assert reqs[0].arr_id == 77
    assert reqs[0].status == RequestStatus.PENDING
    assert reqs[0].poster_url == "https://img/inception.jpg"
    edit_kwargs = submit_inter.response.edit_message.await_args.kwargs
    assert edit_kwargs["content"] == "Requested **Inception** successfully!"
    assert edit_kwargs["embed"] is None
    assert edit_kwargs["view"] is None
    assert edit_kwargs["delete_after"] == REQUEST_DISMISS_AFTER_SECONDS

    # Before downloading begins, /requests me and /status label the request as pending
    me_inter = _make_interaction(user, command_name="requests me")
    await bot.handle_my_requests_command(me_inter)
    me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
    assert "`pending`" in (me_embed.fields[0].value or "")

    status_inter = _make_interaction(user, command_name="status")
    await bot.handle_status_command(status_inter)
    status_embed: discord.Embed = status_inter.followup.send.await_args.kwargs["embed"]
    assert "`pending`" in "\n".join(f.value for f in status_embed.fields if f.value)


async def test_request_switching_options_updates_poster_before_submit(make_bot) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    first = MediaSearchResult(
        media_type="movie",
        external_id=101,
        title="Dune",
        year=2021,
        overview="Part one.",
        poster_url="https://img/dune2021.jpg",
        estimated_size_gb=10.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 101, "title": "Dune"},
    )
    second = MediaSearchResult(
        media_type="movie",
        external_id=102,
        title="Dune",
        year=1984,
        overview="Classic.",
        poster_url="https://img/dune1984.jpg",
        estimated_size_gb=8.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 102, "title": "Dune"},
    )
    third = MediaSearchResult(
        media_type="movie",
        external_id=103,
        title="Dune Documentary",
        year=2013,
        overview="No poster.",
        poster_url=None,
        estimated_size_gb=4.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 103, "title": "Dune Documentary"},
    )
    arr.search.return_value = [first, second, third]
    arr.add_media.return_value = LibraryItem(
        media_type="movie",
        arr_id=88,
        external_id=102,
        title="Dune",
        year=1984,
        size_on_disk_gb=0.0,
        monitored=True,
        has_file=False,
    )

    user = _make_user(201, "alice")
    inter = _make_interaction(user, command_name="request movie")
    await bot.handle_request_command(inter, media_type="movie", name="Dune")

    sent_kwargs = inter.followup.send.await_args.kwargs
    view: RequestConfirmView = sent_kwargs["view"]
    initial_embed: discord.Embed = sent_kwargs["embed"]
    assert initial_embed.title == "Dune (2021)"
    assert initial_embed.image.url == "https://img/dune2021.jpg"
    assert [opt.default for opt in view.select.options] == [True, False, False]

    # Select third option (no poster) -> poster cleared
    pick3_inter = _make_interaction(user)
    view.select._values = ["2"]
    await view.select.callback(pick3_inter)
    arr.add_media.assert_not_awaited()
    pick3_embed: discord.Embed = pick3_inter.response.edit_message.await_args.kwargs[
        "embed"
    ]
    assert pick3_embed.title == "Dune Documentary (2013)"
    assert pick3_embed.image.url is None
    assert [opt.default for opt in view.select.options] == [False, False, True]

    # Select second option -> poster updated to second option's poster
    pick2_inter = _make_interaction(user)
    view.select._values = ["1"]
    await view.select.callback(pick2_inter)
    arr.add_media.assert_not_awaited()
    pick2_embed: discord.Embed = pick2_inter.response.edit_message.await_args.kwargs[
        "embed"
    ]
    assert pick2_embed.title == "Dune (1984)"
    assert pick2_embed.image.url == "https://img/dune1984.jpg"
    assert [opt.default for opt in view.select.options] == [False, True, False]
    assert not view.submit_button.disabled

    # Click Submit -> submits the newly selected second option
    submit_inter = _make_interaction(user)
    await view.submit_button.callback(submit_inter)
    arr.add_media.assert_awaited_once_with(
        "movie", second, skip_duplicate_check=True, requester_id=201
    )
    reqs = await db.list_requests(user_id=201)
    assert len(reqs) == 1
    assert reqs[0].external_id == 102


async def test_request_cancel_button_stops_without_submitting(make_bot) -> None:
    bot, arr, db, _ = await make_bot(require_for_requests=False)
    search_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url="https://img/inception.jpg",
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
    arr.search.return_value = [search_item]

    user = _make_user(201, "alice")
    inter = _make_interaction(user, command_name="request movie")
    await bot.handle_request_command(inter, media_type="movie", name="Inception")

    view: RequestConfirmView = inter.followup.send.await_args.kwargs["view"]
    cancel_inter = _make_interaction(user)
    await view.cancel_button.callback(cancel_inter)

    arr.add_media.assert_not_awaited()
    assert await db.list_requests(user_id=201) == []
    cancel_inter.response.defer.assert_awaited_once()
    cancel_inter.delete_original_response.assert_awaited_once()
    cancel_inter.response.edit_message.assert_not_awaited()
    assert view.submit_button.disabled
    assert view.cancel_button.disabled


def test_build_media_preview_embed_ignores_non_http_poster_url() -> None:
    item = MediaSearchResult(
        media_type="movie",
        external_id=1,
        title="Local Poster",
        year=None,
        overview="",
        poster_url="/MediaCover/1/poster.jpg",
        estimated_size_gb=0.0,
        in_library=False,
        arr_id=None,
        raw={},
    )
    embed = build_media_preview_embed(item)
    assert embed.title == "Local Poster"
    assert embed.image.url is None
    assert embed.description is None
    assert embed.fields == []


def test_build_media_preview_embed_truncates_description_to_280_chars() -> None:
    long_overview = "a" * 350
    long_item = MediaSearchResult(
        media_type="movie",
        external_id=2,
        title="Long Overview",
        year=2024,
        overview=long_overview,
        poster_url=None,
        estimated_size_gb=0.0,
        in_library=False,
        arr_id=None,
        raw={},
    )
    embed = build_media_preview_embed(long_item)
    assert embed.description == ("a" * 279) + "…"
    assert len(embed.description) == 280

    blank_item = MediaSearchResult(
        media_type="tv",
        external_id=3,
        title="Blank Overview",
        year=2024,
        overview="   ",
        poster_url=None,
        estimated_size_gb=0.0,
        in_library=False,
        arr_id=None,
        raw={},
    )
    assert build_media_preview_embed(blank_item).description is None


async def test_request_ui_omits_estimated_gb_from_options_and_preview_embed() -> None:
    items = [
        MediaSearchResult(
            media_type="movie",
            external_id=1,
            title="New Movie",
            year=2024,
            overview="A brand new movie.",
            poster_url=None,
            estimated_size_gb=0.0,
            in_library=False,
            arr_id=None,
            raw={},
        ),
        MediaSearchResult(
            media_type="movie",
            external_id=2,
            title="No Overview",
            year=2023,
            overview="",
            poster_url=None,
            estimated_size_gb=12.5,
            in_library=False,
            arr_id=None,
            raw={},
        ),
        MediaSearchResult(
            media_type="movie",
            external_id=3,
            title="Existing Movie",
            year=2020,
            overview="Already added.",
            poster_url=None,
            estimated_size_gb=15.0,
            in_library=True,
            arr_id=42,
            raw={},
        ),
        MediaSearchResult(
            media_type="movie",
            external_id=4,
            title="Existing No Overview",
            year=2019,
            overview="",
            poster_url=None,
            estimated_size_gb=0.0,
            in_library=True,
            arr_id=43,
            raw={},
        ),
    ]

    async def _noop(
        interaction: discord.Interaction,
        item: MediaSearchResult,
        season: SeasonSelection | None = None,
    ) -> None:
        return None

    view = RequestConfirmView(requester_id=1, items=items, on_submit=_noop)
    descriptions = [opt.description for opt in view.select.options]
    assert descriptions == [
        "A brand new movie.",
        None,
        "In library • Already added.",
        "In library",
    ]
    for desc in descriptions:
        if desc is not None:
            assert "GB" not in desc
            assert "Est." not in desc

    for item in items:
        embed = build_media_preview_embed(item)
        assert embed.fields == []


async def test_request_queues_for_admin_approval_when_enabled(make_bot) -> None:
    bot, arr, db, dispatcher = await make_bot(require_for_requests=True)
    search_item = MediaSearchResult(
        media_type="tv",
        external_id=371980,
        title="Severance",
        year=2022,
        overview="Office.",
        poster_url="https://img/sev.jpg",
        estimated_size_gb=15.0,
        in_library=False,
        arr_id=None,
        raw={"tvdbId": 371980, "title": "Severance"},
    )
    arr.search.return_value = [search_item]

    user = _make_user(201, "alice")
    inter = _make_interaction(user)
    await bot.handle_request_command(inter, media_type="tv", name="Severance")

    view: RequestConfirmView = inter.followup.send.await_args.kwargs["view"]
    embed: discord.Embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.image.url == "https://img/sev.jpg"
    submit_inter = _make_interaction(user)
    await view.submit_button.callback(submit_inter)

    arr.add_media.assert_not_awaited()
    dispatcher.assert_awaited_once()
    pending = await db.list_pending_approvals(action_type=ApprovalActionType.REQUEST)
    assert len(pending) == 1
    assert pending[0].title == "Severance"
    reqs = await db.list_requests(user_id=201)
    assert reqs[0].status == RequestStatus.PENDING_APPROVAL
    assert (
        "admin approval"
        in submit_inter.response.edit_message.await_args.kwargs["content"]
    )


async def test_request_attaches_existing_library_item_blocks_same_user_and_quota(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(max_requests=2, max_gb=30.0)
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Existing",
        external_id=1,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
    )

    # Already-downloaded movie in library -> tags requester & records COMPLETED without re-downloading
    arr.check_duplicate.return_value = DuplicateCheckResult(
        library_item=LibraryItem(
            media_type="movie",
            arr_id=5,
            external_id=27205,
            title="Inception",
            year=2010,
            size_on_disk_gb=10.0,
            monitored=True,
            has_file=True,
        )
    )
    user = _make_user(201, "alice")
    attach_inter = _make_interaction(user)
    item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="",
        poster_url=None,
        estimated_size_gb=5.0,
        in_library=True,
        arr_id=5,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
    await bot._on_request_selected(attach_inter, media_type="movie", result=item)
    assert (
        "Added you to **Inception** (already in library)!"
        in attach_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.tag_requester.assert_awaited_once_with("movie", 5, 201)
    arr.add_media.assert_not_awaited()
    arr.search_existing.assert_not_awaited()
    alice_reqs = await db.list_requests(user_id=201)
    inc_req = next(r for r in alice_reqs if r.external_id == 27205)
    assert inc_req.status == RequestStatus.COMPLETED
    assert inc_req.size_gb == 10.0

    # Same user requesting the same item again is still blocked
    dup_inter = _make_interaction(user)
    await bot._on_request_selected(dup_inter, media_type="movie", result=item)
    assert (
        "You already have an active request for **Inception**"
        in dup_inter.response.edit_message.await_args.kwargs["content"]
    )

    # Quota exceeded (already 2/2 requests) on a new item
    arr.check_duplicate.return_value = DuplicateCheckResult()
    other_item = MediaSearchResult(
        media_type="movie",
        external_id=99999,
        title="Dune",
        year=2021,
        overview="",
        poster_url=None,
        estimated_size_gb=5.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 99999, "title": "Dune"},
    )
    quota_inter = _make_interaction(user)
    await bot._on_request_selected(quota_inter, media_type="movie", result=other_item)
    assert (
        "Request limit reached"
        in quota_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.add_media.assert_not_awaited()


async def test_request_cancel_and_timeout_dismiss_while_stats_stay_manual(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot()
    search_item = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url="https://img/inception.jpg",
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )
    arr.search.return_value = [search_item]

    user = _make_user(201, "alice")
    req_inter = _make_interaction(user, command_name="request movie")
    prompt_msg = SimpleNamespace(delete=AsyncMock())
    req_inter.followup.send = AsyncMock(return_value=prompt_msg)
    await bot.handle_request_command(req_inter, media_type="movie", name="Inception")

    view: RequestConfirmView = req_inter.followup.send.await_args.kwargs["view"]
    assert view.message is prompt_msg
    prompt_msg.delete.assert_not_awaited()

    # View timeout cleans up unanswered search prompt
    await view.on_timeout()
    prompt_msg.delete.assert_awaited_once()

    # Cancel button dismisses the ephemeral message immediately
    cancel_inter = _make_interaction(user)
    await view.cancel_button.callback(cancel_inter)
    cancel_inter.response.defer.assert_awaited_once()
    cancel_inter.delete_original_response.assert_awaited_once()
    cancel_inter.response.edit_message.assert_not_awaited()

    # Fallback to message.delete() when delete_original_response is unavailable
    fallback_inter = _make_interaction(user)
    del fallback_inter.delete_original_response
    await view.cancel_button.callback(fallback_inter)
    assert prompt_msg.delete.await_count == 2

    # Stats commands (/status, /requests me, /requests users) must remain manual-dismiss
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        status=RequestStatus.COMPLETED,
    )
    status_inter = _make_interaction(user, command_name="status")
    status_msg = SimpleNamespace(delete=AsyncMock())
    status_inter.followup.send = AsyncMock(return_value=status_msg)
    await bot.handle_status_command(status_inter)
    assert "delete_after" not in status_inter.followup.send.await_args.kwargs
    status_msg.delete.assert_not_awaited()

    me_inter = _make_interaction(user, command_name="requests me")
    me_msg = SimpleNamespace(delete=AsyncMock())
    me_inter.followup.send = AsyncMock(return_value=me_msg)
    await bot.handle_my_requests_command(me_inter)
    assert "delete_after" not in me_inter.followup.send.await_args.kwargs
    me_msg.delete.assert_not_awaited()

    admin_inter = _make_interaction(
        _make_user(100, "admin_bob"), command_name="requests users"
    )
    admin_msg = SimpleNamespace(delete=AsyncMock())
    admin_inter.followup.send = AsyncMock(return_value=admin_msg)
    await bot.handle_admin_user_requests_command(admin_inter)
    assert "delete_after" not in admin_inter.followup.send.await_args.kwargs
    admin_msg.delete.assert_not_awaited()
