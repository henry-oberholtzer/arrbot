"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from arrbot.arr_service import (
    ArrServiceError,
    DuplicateCheckResult,
    LibraryItem,
    MediaSearchResult,
    QueueItem,
    SeasonInfo,
    SeasonSelection,
    StatusOverview,
)
from arrbot.bot import (
    REQUEST_DISMISS_AFTER_SECONDS,
    REQUIRED_BOT_PERMISSIONS,
    ArrBot,
    DiscordConnectionError,
    build_invite_url,
)
from arrbot.config import parse_config
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    ReportStatus,
    RequestStatus,
)
from arrbot.permissions import is_admin
from arrbot.views import (
    ConfirmRemoveOldestView,
    DeleteConfirmView,
    IncompleteRequestSelectView,
    MediaSelectView,
    RequestConfirmView,
    build_media_preview_embed,
)


def _make_config(
    tmp_path: Path,
    *,
    guild_id: int | None = 999,
    notification_channel_id: int | None = None,
    alerts_channel_id: int | None = None,
    deletion_request_channel_id: int | None = None,
    admin_role_ids: tuple[int, ...] = (500,),
    require_for_requests: bool = False,
    require_for_deletions: bool = False,
    max_requests: int | None = 5,
    max_gb: float | None = 50.0,
):
    data: dict = {
        "discord": {
            "token": "discord-token",
            "application_id": 1234567890,
            "admin_user_ids": [100],
            "admin_role_ids": list(admin_role_ids),
        },
        "radarr": {
            "url": "http://radarr.local:7878",
            "api_key": "r-key",
            "root_folder": "/movies",
        },
        "sonarr": {
            "url": "http://sonarr.local:8989",
            "api_key": "s-key",
            "root_folder": "/tv",
        },
        "approvals": {
            "require_for_requests": require_for_requests,
            "require_for_deletions": require_for_deletions,
        },
        "quotas": {
            "window_days": 7,
        },
        "database": {"path": str(tmp_path / "bot_test.db")},
    }
    if guild_id is not None:
        data["discord"]["guild_id"] = guild_id
    if notification_channel_id is not None:
        data["discord"]["notification_channel_id"] = notification_channel_id
    if alerts_channel_id is not None:
        data["discord"]["alerts_channel_id"] = alerts_channel_id
    if deletion_request_channel_id is not None:
        data["discord"]["deletion_request_channel_id"] = deletion_request_channel_id
    if max_requests is not None:
        data["quotas"]["max_requests"] = max_requests
    if max_gb is not None:
        data["quotas"]["max_gb"] = max_gb
    return parse_config(data)


def _make_user(user_id: int, name: str = "tester", role_ids: tuple[int, ...] = ()):
    roles = [SimpleNamespace(id=rid) for rid in role_ids]
    user = SimpleNamespace(id=user_id, name=name, roles=roles)
    return user


def _make_interaction(
    user,
    *,
    command_name: str = "test",
    channel_id: int | None = None,
    guild: Any | None = None,
) -> SimpleNamespace:
    response = SimpleNamespace()
    response._done = False

    async def _defer(*, ephemeral: bool = False):
        response._done = True

    async def _send_message(*args, **kwargs):
        response._done = True

    async def _edit_message(*args, **kwargs):
        response._done = True

    response.is_done = lambda: response._done
    response.defer = AsyncMock(side_effect=_defer)
    response.send_message = AsyncMock(side_effect=_send_message)
    response.edit_message = AsyncMock(side_effect=_edit_message)

    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        user=user,
        channel_id=channel_id,
        guild=guild,
        response=response,
        followup=followup,
        delete_original_response=AsyncMock(),
        command=SimpleNamespace(name=command_name),
    )


def _make_mock_arr() -> SimpleNamespace:
    return SimpleNamespace(
        search=AsyncMock(return_value=[]),
        check_duplicate=AsyncMock(return_value=DuplicateCheckResult()),
        add_media=AsyncMock(),
        tag_requester=AsyncMock(),
        list_tags=AsyncMock(return_value={}),
        tag_label=AsyncMock(return_value=True),
        untag_label=AsyncMock(return_value=True),
        get_queue=AsyncMock(return_value=[]),
        request_series_season=AsyncMock(),
        unmonitor_series_season=AsyncMock(),
        search_existing=AsyncMock(),
        list_library=AsyncMock(return_value=[]),
        find_in_library=AsyncMock(return_value=None),
        delete_media=AsyncMock(),
        delete_series_season=AsyncMock(return_value=False),
        get_status_overview=AsyncMock(
            return_value=StatusOverview(incomplete=[], completed=[])
        ),
        find_in_queue=AsyncMock(return_value=None),
        remove_from_queue=AsyncMock(),
        close=AsyncMock(),
    )


@pytest.fixture
async def make_bot(tmp_path: Path):
    created_bots: list[ArrBot] = []

    async def _factory(*, use_real_dispatcher: bool = False, **cfg_kwargs):
        cfg = _make_config(tmp_path, **cfg_kwargs)
        db = Database(cfg.database.path)
        await db.initialize()
        arr = _make_mock_arr()
        dispatcher = AsyncMock()
        bot = ArrBot(
            cfg,
            db=db,
            arr=arr,
            approval_dispatcher=None if use_real_dispatcher else dispatcher,
        )
        created_bots.append(bot)
        return bot, arr, db, dispatcher

    yield _factory

    for bot in created_bots:
        await bot.db.close()


def test_is_admin_checks_user_and_role_ids(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    assert is_admin(_make_user(100), cfg) is True
    assert is_admin(_make_user(200, role_ids=(500,)), cfg) is True
    assert is_admin(_make_user(200, role_ids=(999,)), cfg) is False


async def test_bot_registers_expected_commands_and_syncs_guild(make_bot) -> None:
    bot, _, _, _ = await make_bot(guild_id=12345)
    top_level = {cmd.name: cmd for cmd in bot.tree.get_commands()}
    assert set(top_level) == {
        "request",
        "delete",
        "report",
        "resolve",
        "status",
        "help",
        "requests",
    }

    req_sub = {c.name for c in top_level["request"].commands}  # type: ignore[attr-defined]
    del_sub = {c.name for c in top_level["delete"].commands}  # type: ignore[attr-defined]
    rep_sub = {c.name for c in top_level["report"].commands}  # type: ignore[attr-defined]
    reqs_sub = {c.name for c in top_level["requests"].commands}  # type: ignore[attr-defined]
    assert req_sub == {"tv", "movie", "remove", "sync"}
    sync_group = {c.name: c for c in top_level["request"].commands}["sync"]  # type: ignore[attr-defined]
    assert {c.name for c in sync_group.commands} == {"tv", "movie"}
    assert del_sub == {"tv", "movie"}
    assert rep_sub == {"tv", "movie"}
    assert reqs_sub == {"me", "users"}

    bot.tree.copy_global_to = MagicMock()
    bot.tree.sync = AsyncMock(return_value=[])
    await bot.setup_hook()
    bot.tree.copy_global_to.assert_called_once()
    bot.tree.sync.assert_awaited_once()
    assert bot.tree.sync.await_args.kwargs["guild"].id == 12345


async def test_setup_hook_syncs_globally_when_no_guild_id(make_bot) -> None:
    bot, _, _, _ = await make_bot(guild_id=None)
    bot.tree.copy_global_to = MagicMock()
    bot.tree.sync = AsyncMock(return_value=[])
    await bot.setup_hook()
    bot.tree.copy_global_to.assert_not_called()
    bot.tree.sync.assert_awaited_once_with()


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


async def test_request_rejects_duplicate_and_quota_exceeded(make_bot) -> None:
    bot, arr, db, _ = await make_bot(max_requests=1, max_gb=20.0)
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Existing",
        external_id=1,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
    )

    # Duplicate in library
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
    dup_inter = _make_interaction(user)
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
    await bot._on_request_selected(dup_inter, media_type="movie", result=item)
    assert (
        "already in the library"
        in dup_inter.response.edit_message.await_args.kwargs["content"]
    )

    # Quota exceeded (already 1/1 requests)
    arr.check_duplicate.return_value = DuplicateCheckResult()
    quota_inter = _make_interaction(user)
    await bot._on_request_selected(quota_inter, media_type="movie", result=item)
    assert (
        "Request limit reached"
        in quota_inter.response.edit_message.await_args.kwargs["content"]
    )
    arr.add_media.assert_not_awaited()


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


async def test_status_command_builds_embed(make_bot) -> None:
    bot, arr, db, _ = await make_bot()
    arr.get_status_overview.return_value = StatusOverview(
        incomplete=[
            QueueItem(
                media_type="movie",
                queue_id=1,
                arr_id=10,
                external_id=100,
                title="Dune",
                status="downloading",
                tracked_download_status="ok",
                tracked_download_state="downloading",
                size_gb=10.0,
                sizeleft_gb=4.0,
                progress_percent=60.0,
                timeleft="00:05:00",
            )
        ],
        completed=[
            LibraryItem(
                media_type="tv",
                arr_id=20,
                external_id=200,
                title="Severance",
                year=2022,
                size_on_disk_gb=20.0,
                monitored=True,
                has_file=True,
            )
        ],
    )
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Dune",
        external_id=100,
        size_gb=10.0,
        status=RequestStatus.DOWNLOADING,
    )

    inter = _make_interaction(_make_user(201, "alice"), command_name="status")
    await bot.handle_status_command(inter)

    embed: discord.Embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Media Status Overview"
    field_values = "\n".join(f.value for f in embed.fields if f.value)
    assert "Dune" in field_values
    assert "Severance" in field_values
    assert "1/5 requests" in (embed.footer.text or "")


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


async def test_global_app_command_error_handler(make_bot) -> None:
    bot, _, _, _ = await make_bot()

    inter1 = _make_interaction(_make_user(201))
    await bot.on_app_command_error(inter1, app_commands.CheckFailure("denied"))
    assert "permission" in inter1.response.send_message.await_args.kwargs["content"]

    inter2 = _make_interaction(_make_user(201))
    err = app_commands.CommandInvokeError(
        MagicMock(), ArrServiceError("radarr", "lookup", "boom")
    )
    await bot.on_app_command_error(inter2, err)
    assert "radarr" in inter2.response.send_message.await_args.kwargs["content"]

    inter3 = _make_interaction(_make_user(201), command_name="status")
    unexpected = app_commands.CommandInvokeError(
        MagicMock(), RuntimeError("unexpected")
    )
    await bot.on_app_command_error(inter3, unexpected)
    assert (
        "unexpected error" in inter3.response.send_message.await_args.kwargs["content"]
    )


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


def test_build_invite_url_includes_required_permissions_and_optional_guild() -> None:
    url_global = build_invite_url(1234567890)
    assert "client_id=1234567890" in url_global
    assert "scope=bot+applications.commands" in url_global
    assert f"permissions={REQUIRED_BOT_PERMISSIONS.value}" in url_global
    assert "guild_id=" not in url_global

    url_guild = build_invite_url(1234567890, guild_id=999888)
    assert "guild_id=999888" in url_guild


async def test_arrbot_sets_application_id_and_logs_invite_url_on_ready(
    make_bot, caplog: pytest.LogCaptureFixture
) -> None:
    bot, _, _, _ = await make_bot(guild_id=999)
    try:
        assert bot.application_id == 1234567890
        with caplog.at_level("INFO", logger="arrbot"):
            await bot.on_ready()

        messages = [rec.getMessage() for rec in caplog.records]
        expected_url = bot.get_invite_url()
        assert any(expected_url in m for m in messages)
        assert any("application_id=1234567890" in m for m in messages)
    finally:
        await bot.close()


async def test_setup_hook_rejects_mismatched_application_id(
    make_bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await make_bot(guild_id=999)
    monkeypatch.setattr(
        type(bot),
        "application",
        property(lambda self: SimpleNamespace(id=9999999999)),
    )

    with pytest.raises(DiscordConnectionError, match="does not match"):
        await bot.setup_hook()


async def test_setup_hook_verifies_gateway_when_logged_in(
    make_bot, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot, _, _, _ = await make_bot(guild_id=None)
    monkeypatch.setattr(
        type(bot),
        "application",
        property(lambda self: SimpleNamespace(id=1234567890)),
    )
    bot.http.get_bot_gateway = AsyncMock(
        return_value=(1, "wss://gateway.discord.gg", {})
    )
    bot.tree.sync = AsyncMock(return_value=[])

    await bot.setup_hook()

    bot.http.get_bot_gateway.assert_awaited_once()
    bot.tree.sync.assert_awaited_once_with()


async def test_setup_hook_defers_guild_sync_on_forbidden_and_syncs_on_join(
    make_bot, caplog: pytest.LogCaptureFixture
) -> None:
    bot, _, _, _ = await make_bot(guild_id=55555)
    bot.tree.copy_global_to = MagicMock()
    forbidden = discord.Forbidden(
        SimpleNamespace(status=403, reason="Forbidden"),  # type: ignore[arg-type]
        {"code": 50001, "message": "Missing Access"},
    )
    bot.tree.sync = AsyncMock(side_effect=[forbidden, []])

    with caplog.at_level("WARNING", logger="arrbot"):
        await bot.setup_hook()

    assert bot._pending_guild_sync is True
    assert any("55555" in rec.getMessage() for rec in caplog.records)

    fake_guild = SimpleNamespace(id=55555, name="Test Server")
    await bot.on_guild_join(fake_guild)  # type: ignore[arg-type]

    assert bot._pending_guild_sync is False
    assert bot.tree.sync.await_count == 2
    assert bot.tree.sync.await_args_list[1].kwargs["guild"].id == 55555


async def test_request_commands_restricted_to_notification_channel(make_bot) -> None:
    bot, arr, _, _ = await make_bot(notification_channel_id=8888)
    user = _make_user(201, "alice")

    # Wrong channel -> rejected ephemerally with channel mention and auto-dismiss
    wrong_movie_inter = _make_interaction(
        user, command_name="request movie", channel_id=1111
    )
    await bot.handle_request_command(
        wrong_movie_inter, media_type="movie", name="Inception"
    )
    wrong_kwargs = wrong_movie_inter.response.send_message.await_args.kwargs
    assert "<#8888>" in wrong_kwargs["content"]
    assert wrong_kwargs["ephemeral"] is True
    assert wrong_kwargs["delete_after"] == REQUEST_DISMISS_AFTER_SECONDS
    arr.search.assert_not_awaited()

    wrong_remove_inter = _make_interaction(
        user, command_name="request remove", channel_id=1111
    )
    await bot.handle_remove_incomplete_command(wrong_remove_inter)
    assert (
        "<#8888>"
        in wrong_remove_inter.response.send_message.await_args.kwargs["content"]
    )

    # Correct channel -> allowed
    arr.search.return_value = []
    ok_inter = _make_interaction(user, command_name="request tv", channel_id=8888)
    followup_msg = SimpleNamespace(delete=AsyncMock())
    ok_inter.followup.send = AsyncMock(return_value=followup_msg)
    await bot.handle_request_command(ok_inter, media_type="tv", name="Severance")
    arr.search.assert_awaited_once_with("tv", "Severance", limit=10)
    followup_msg.delete.assert_awaited_once_with(delay=REQUEST_DISMISS_AFTER_SECONDS)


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

    # If Radarr confirms it IS present with has_file=True, request is blocked and DB stays COMPLETED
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
        "already in the library"
        in inter2.response.edit_message.await_args.kwargs["content"]
    )
    arr.add_media.assert_not_awaited()
    assert (await db.get_request(completed.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]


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

    # Alice cancels her incomplete request -> queue download is kept for Bob
    await bot._on_incomplete_request_selected(_make_interaction(alice), active_reqs[0])
    arr.remove_from_queue.assert_not_awaited()
    assert (await db.get_request(active_reqs[0].id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]
    assert (await db.get_request(active_reqs[1].id)).status == RequestStatus.DOWNLOADING  # type: ignore[union-attr]

    # Re-add Alice so both hold active requests, then test oldest release retains media for Bob
    alice_req2 = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=55,
        size_gb=15.0,
        status=RequestStatus.DOWNLOADING,
    )
    msg = await bot._remove_oldest_request(_make_interaction(alice), alice_req2)
    assert "kept for other requester" in msg
    arr.delete_media.assert_not_awaited()
    assert (await db.get_request(alice_req2.id)).status == RequestStatus.RETAINED  # type: ignore[union-attr]

    # Admin deleting the item marks all remaining active requests as DELETED
    await bot._on_delete_confirmed(
        _make_interaction(_make_user(100, "admin")),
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


async def test_help_command_hides_admin_commands_for_non_admins(make_bot) -> None:
    bot, _, _, _ = await make_bot(
        notification_channel_id=8888,
        require_for_deletions=True,
    )
    regular_user = _make_user(201, "alice")
    inter = _make_interaction(regular_user, command_name="help")

    help_cmd = bot.tree.get_command("help")
    assert help_cmd is not None
    await help_cmd.callback(inter)  # type: ignore[arg-type]

    send_kwargs = inter.response.send_message.await_args.kwargs
    assert send_kwargs["ephemeral"] is True
    assert "embed" not in send_kwargs
    content = send_kwargs["content"]
    assert isinstance(content, str)
    assert len(content) <= 2000

    assert "## arrbot Commands" in content
    assert "### Requests" in content
    assert "### Library Management" in content
    assert "### Reports" in content
    assert "### Status & Info" in content
    assert "### Admin Commands" not in content
    assert "- `/request movie <name>`" in content
    assert "- `/request tv <name>`" in content
    assert "- `/request remove`" in content
    assert "<#8888>" in content
    assert "- `/delete movie <name>`" in content
    assert "- `/delete tv <name>`" in content
    assert "- `/report movie <name> <issue>`" in content
    assert "- `/report tv <name> <issue>`" in content
    assert "requires admin approval" in content
    assert "- `/status`" in content
    assert "- `/requests me [status]`" in content
    assert "- `/help`" in content
    assert "/requests users" not in content
    assert "/request sync" not in content
    assert "/resolve" not in content


async def test_help_command_shows_admin_commands_for_admin_user_and_role(
    make_bot,
) -> None:
    bot, _, _, _ = await make_bot(require_for_deletions=True)

    for admin in (
        _make_user(100, "admin_user"),
        _make_user(301, "role_admin", role_ids=(500,)),
    ):
        inter = _make_interaction(admin, command_name="help")
        await bot.handle_help_command(inter)

        send_kwargs = inter.response.send_message.await_args.kwargs
        assert send_kwargs["ephemeral"] is True
        assert "embed" not in send_kwargs
        content = send_kwargs["content"]
        assert isinstance(content, str)
        assert len(content) <= 2000

        assert "### Admin Commands" in content
        admin_section = content.split("### Admin Commands", maxsplit=1)[1]
        assert "- `/requests users [user] [all_time]`" in admin_section
        assert "- `/request sync movie`" in admin_section
        assert "- `/request sync tv`" in admin_section
        assert "- `/resolve <report_id> [note]`" in admin_section
        assert "requires admin approval" not in content


async def test_requests_me_excludes_deleted_requests(make_bot) -> None:
    bot, _, db, _ = await make_bot()
    user = _make_user(201, "alice")

    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Kept Movie",
        external_id=27205,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
    )
    for idx in range(16):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title=f"Deleted Movie {idx}",
            external_id=1000 + idx,
            size_gb=5.0,
            status=RequestStatus.DELETED,
        )

    me_inter = _make_interaction(user, command_name="requests me")
    await bot.handle_my_requests_command(me_inter)
    embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
    assert embed.fields[0].name == "Tracked Requests (1)"
    assert "Kept Movie" in (embed.fields[0].value or "")
    assert "Deleted Movie" not in (embed.fields[0].value or "")

    deleted_filter_inter = _make_interaction(user, command_name="requests me")
    await bot.handle_my_requests_command(deleted_filter_inter, status="deleted")
    filtered_embed: discord.Embed = (
        deleted_filter_inter.followup.send.await_args.kwargs["embed"]
    )
    assert filtered_embed.fields[0].name == "Tracked Requests (0)"
    assert filtered_embed.fields[0].value == "No matching requests found."


async def test_requests_me_shows_all_requests_and_chunks_for_discord_limits(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(max_requests=20, max_gb=500.0)
    user = _make_user(201, "alice")

    # 25 non-deleted requests (> old limit of 15 and > 1024-char single field limit)
    for idx in range(25):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title=f"Requested Movie Number {idx:02d} With Long Title",
            external_id=2000 + idx,
            size_gb=10.0,
            status=RequestStatus.COMPLETED if idx < 20 else RequestStatus.CANCELLED,
        )

    me_inter = _make_interaction(user, command_name="requests me")
    await bot.handle_my_requests_command(me_inter)

    sent_embeds = [
        call.kwargs["embed"] for call in me_inter.followup.send.await_args_list
    ]
    assert len(sent_embeds) == 1
    embed = sent_embeds[0]
    assert embed.fields[0].name == "Tracked Requests (25)"
    assert len(embed.fields) >= 2
    assert all(len(f.value or "") <= 1024 for f in embed.fields)
    combined = "\n".join(f.value or "" for f in embed.fields)
    for idx in range(25):
        assert f"Requested Movie Number {idx:02d} With Long Title" in combined
    assert embed.footer.text == "7d quota: 20/20 requests • 200.0/500.0 GB"


async def test_requests_me_paginates_across_multiple_embeds_when_very_large(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(max_requests=-1, max_gb=-1)
    user = _make_user(201, "alice")

    for idx in range(110):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title=f"Long Series Title Entry {idx:03d} Extended Name",
            external_id=5000 + idx,
            size_gb=1.0,
            status=RequestStatus.COMPLETED,
        )

    me_inter = _make_interaction(user, command_name="requests me")
    await bot.handle_my_requests_command(me_inter)

    sent_embeds = [
        call.kwargs["embed"] for call in me_inter.followup.send.await_args_list
    ]
    assert len(sent_embeds) >= 2
    assert sent_embeds[0].title == "Your Requests"
    assert sent_embeds[0].fields[0].name == "Tracked Requests (110)"
    assert sent_embeds[-1].title == "Your Requests (cont.)"
    assert sent_embeds[-1].footer.text == "7d quota: 110 requests • 110.0 GB"

    combined_lines = []
    for emb in sent_embeds:
        assert len(emb) <= 6000
        assert len(emb.fields) <= 25
        for field in emb.fields:
            assert len(field.value or "") <= 1024
            combined_lines.append(field.value or "")
    combined = "\n".join(combined_lines)
    for idx in range(110):
        assert f"Long Series Title Entry {idx:03d} Extended Name" in combined


async def test_requests_users_target_chunks_fields_and_paginates_within_discord_limits(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(max_requests=-1, max_gb=-1)
    admin = _make_user(100, "admin_bob")
    target = _make_user(201, "alice")

    # 15 requests with long titles previously overflowed embeds.0.fields.1.value (>1024 chars)
    for idx in range(15):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title=f"Very Long Series Title Entry Number {idx:02d} For Admin Inspection",
            external_id=6000 + idx,
            size_gb=5.0,
            status=RequestStatus.COMPLETED,
            season_mode="future",
        )

    inter = _make_interaction(admin, command_name="requests users")
    await bot.handle_admin_user_requests_command(inter, target_user=target)

    sent_embeds = [call.kwargs["embed"] for call in inter.followup.send.await_args_list]
    assert len(sent_embeds) == 1
    embed = sent_embeds[0]
    assert embed.fields[0].name == "Rolling Window Usage"
    assert embed.fields[0].value == "15 requests, 75.0 GB over 7d"
    assert embed.fields[1].name == "Tracked Requests (15)"
    assert len(embed.fields) >= 3
    for field in embed.fields:
        assert len(field.value or "") <= 1024
    combined = "\n".join(f.value or "" for f in embed.fields[1:])
    assert (
        "1 — **Very Long Series Title Entry Number 14 For Admin Inspection (Future Seasons)** [TV, `completed`, 5.0 GB]"
        in combined
    )
    for idx in range(15):
        assert f"Very Long Series Title Entry Number {idx:02d}" in combined

    # Very large history paginates cleanly across multiple embeds without exceeding 6000 chars
    for idx in range(15, 115):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title=f"Extended Movie Request Entry {idx:03d} Long Title",
            external_id=6000 + idx,
            size_gb=2.0,
            status=RequestStatus.COMPLETED,
        )

    large_inter = _make_interaction(admin, command_name="requests users")
    await bot.handle_admin_user_requests_command(large_inter, target_user=target)

    large_embeds = [
        call.kwargs["embed"] for call in large_inter.followup.send.await_args_list
    ]
    assert len(large_embeds) >= 2
    assert large_embeds[0].title == f"Request Summary for {target}"
    assert large_embeds[0].fields[1].name == "Tracked Requests (115)"
    assert large_embeds[-1].title == f"Request Summary for {target} (cont.)"
    for emb in large_embeds:
        assert len(emb.title or "") <= 256
        assert len(emb) <= 6000
        assert len(emb.fields) <= 25
        for field in emb.fields:
            assert len(field.value or "") <= 1024
    large_combined = "\n".join(
        f.value or "" for emb in large_embeds for f in emb.fields
    )
    assert "Extended Movie Request Entry 114 Long Title" in large_combined


async def test_requests_users_target_handles_empty_history_and_long_username(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot()
    admin = _make_user(100, "admin_bob")
    long_target = _make_user(299, "x" * 300)

    # Empty all-users totals produces clean empty-state message
    empty_all_inter = _make_interaction(admin, command_name="requests users")
    await bot.handle_admin_user_requests_command(empty_all_inter)
    empty_all_embed: discord.Embed = empty_all_inter.followup.send.await_args.kwargs[
        "embed"
    ]
    assert empty_all_embed.description == "No counted user requests in this window."

    inter = _make_interaction(admin, command_name="requests users")
    await bot.handle_admin_user_requests_command(inter, target_user=long_target)

    sent_embeds = [call.kwargs["embed"] for call in inter.followup.send.await_args_list]
    assert len(sent_embeds) == 1
    embed = sent_embeds[0]
    assert len(embed.title or "") == 256
    assert len(embed.fields) == 1
    assert embed.fields[0].value == "0 requests, 0.0 GB over 7d"

    # Single request with title exceeding 1024 chars is truncated cleanly to <= 1024
    await db.create_request(
        user_id=299,
        username="long_user",
        media_type="movie",
        title="A" * 1200,
        external_id=7999,
        size_gb=1.0,
        status=RequestStatus.COMPLETED,
    )
    long_title_inter = _make_interaction(admin, command_name="requests users")
    await bot.handle_admin_user_requests_command(
        long_title_inter, target_user=long_target
    )
    long_title_embed: discord.Embed = long_title_inter.followup.send.await_args.kwargs[
        "embed"
    ]
    assert len(long_title_embed.fields[1].value or "") == 1024
    assert (long_title_embed.fields[1].value or "").endswith("…")


async def test_requests_users_all_users_paginates_past_25_and_description_limit(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot()
    admin = _make_user(100, "admin_bob")

    # 120 users exceeds both the old [:25] slice and Discord's 4096-char description limit
    for idx in range(120):
        uid = 10_000_000_000_000_000 + idx
        await db.create_request(
            user_id=uid,
            username=f"user_{idx:03d}",
            media_type="movie",
            title=f"Movie {idx}",
            external_id=8000 + idx,
            size_gb=1.5,
            status=RequestStatus.COMPLETED,
        )

    inter = _make_interaction(admin, command_name="requests users")
    await bot.handle_admin_user_requests_command(inter, all_time=True)

    sent_embeds = [call.kwargs["embed"] for call in inter.followup.send.await_args_list]
    assert len(sent_embeds) >= 2
    assert sent_embeds[0].title == "User Request Totals (All Time)"
    assert sent_embeds[-1].title == "User Request Totals (All Time) (cont.)"
    for emb in sent_embeds:
        assert len(emb.description or "") <= 4096
        assert len(emb) <= 6000
    combined = "\n".join(emb.description or "" for emb in sent_embeds)
    assert "• <@10000000000000000>: **1** request, **1.5 GB**" in combined
    assert "(`10000000000000000`)" not in combined
    for idx in range(120):
        uid = 10_000_000_000_000_000 + idx
        assert f"<@{uid}>" in combined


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

    # Choosing Season 1 (already downloaded) is blocked
    await bot._on_request_selected(
        _make_interaction(user),
        media_type="tv",
        result=show,
        season=SeasonSelection(season_number=1),
    )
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
        (r.season_mode, r.season_number, r.baseline_season_number) for r in reqs
    ] == [
        ("future", None, 2),
        ("season", 2, None),
    ]

    # /requests me displays season labels
    me_inter = _make_interaction(user, command_name="requests me")
    await bot.handle_my_requests_command(me_inter)
    me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
    me_text = me_embed.fields[0].value or ""
    assert "Severance (Season 2)" in me_text
    assert "Severance (Future Seasons)" in me_text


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
    await bot._on_incomplete_request_selected(cancel_inter, s2_req)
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

    # Releasing an oldest season request when another season is active retains the series
    s3_req = await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        status=RequestStatus.PENDING,
        season_mode="season",
        season_number=3,
    )
    arr.find_in_queue.return_value = None
    release_msg = await bot._remove_oldest_request(_make_interaction(user), s3_req)
    assert "kept for other requester" in release_msg
    arr.delete_media.assert_not_awaited()
    assert (await db.get_request(s3_req.id)).status == RequestStatus.RETAINED  # type: ignore[union-attr]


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


async def test_request_sync_movie_permissions_channel_reconcile_and_unclaimed(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    admin = _make_user(100, "admin_bob")
    regular = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    async def _fetch_member(uid: int):
        if uid == 202:
            return bob
        raise discord.NotFound(
            SimpleNamespace(status=404, reason="Not Found"), "unknown"
        )

    guild = SimpleNamespace(
        id=999,
        get_member=MagicMock(side_effect=lambda uid: regular if uid == 201 else None),
        fetch_member=AsyncMock(side_effect=_fetch_member),
    )

    # Non-admin rejected
    non_admin_inter = _make_interaction(regular, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(non_admin_inter, media_type="movie")
    assert (
        "Only designated admins"
        in non_admin_inter.response.send_message.await_args.kwargs["content"]
    )

    # Admin in wrong channel rejected by _enforce_request_channel
    wrong_chan_inter = _make_interaction(admin, channel_id=1234, guild=guild)
    await bot.handle_request_sync_command(wrong_chan_inter, media_type="movie")
    assert (
        "<#8888>" in wrong_chan_inter.response.send_message.await_args.kwargs["content"]
    )

    arr.list_tags.return_value = {
        1: "201",
        2: "202",
        3: "4k",
        4: "999",
        5: "unclaimed",
    }
    arr.list_library.return_value = [
        # Mixed valid member (201), unrelated tag (4k), and stale unclaimed -> untags unclaimed, creates COMPLETED
        LibraryItem(
            media_type="movie",
            arr_id=10,
            external_id=1000,
            title="Inception",
            year=2010,
            size_on_disk_gb=12.0,
            monitored=True,
            has_file=True,
            tags=(1, 3, 5),
        ),
        # Fetched member (202) downloading in queue -> DOWNLOADING
        LibraryItem(
            media_type="movie",
            arr_id=11,
            external_id=1001,
            title="Dune",
            year=2021,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
            tags=(2,),
        ),
        # Second item for 202 uses cached lookup (no extra fetch_member call) -> PENDING
        LibraryItem(
            media_type="movie",
            arr_id=12,
            external_id=1002,
            title="Tenet",
            year=2020,
            size_on_disk_gb=0.0,
            monitored=True,
            has_file=False,
            tags=(2,),
        ),
        # Untagged -> gets 'unclaimed'
        LibraryItem(
            media_type="movie",
            arr_id=13,
            external_id=1003,
            title="Untagged Movie",
            year=2019,
            size_on_disk_gb=8.0,
            monitored=True,
            has_file=True,
            tags=(),
        ),
        # Non-member ID + non-ID tag -> gets 'unclaimed'
        LibraryItem(
            media_type="movie",
            arr_id=14,
            external_id=1004,
            title="Former Member Movie",
            year=2018,
            size_on_disk_gb=8.0,
            monitored=True,
            has_file=True,
            tags=(3, 4),
        ),
        # Already unclaimed -> does not re-tag
        LibraryItem(
            media_type="movie",
            arr_id=15,
            external_id=1005,
            title="Already Unclaimed",
            year=2017,
            size_on_disk_gb=8.0,
            monitored=True,
            has_file=True,
            tags=(5,),
        ),
    ]
    arr.get_queue.return_value = [
        QueueItem(
            media_type="movie",
            queue_id=50,
            arr_id=11,
            external_id=1001,
            title="Dune",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=15.0,
            sizeleft_gb=5.0,
            progress_percent=66.0,
            timeleft="00:05:00",
        )
    ]

    sync_inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(sync_inter, media_type="movie")

    # Member 202 fetched only once (cached for Tenet); 999 fetched once
    assert guild.fetch_member.await_count == 2
    arr.untag_label.assert_awaited_once_with("movie", 10, "unclaimed")
    assert arr.tag_label.await_args_list == [
        (("movie", 13, "unclaimed"), {}),
        (("movie", 14, "unclaimed"), {}),
    ]

    alice_reqs = await db.list_requests(user_id=201)
    assert [(r.title, r.status, r.size_gb) for r in alice_reqs] == [
        ("Inception", RequestStatus.COMPLETED, 12.0)
    ]
    bob_reqs = await db.list_requests(user_id=202)
    assert {(r.title, r.status) for r in bob_reqs} == {
        ("Dune", RequestStatus.DOWNLOADING),
        ("Tenet", RequestStatus.PENDING),
    }

    # Counts toward user's rolling quota
    usage = await db.get_user_quota_usage(201, window_days=7)
    assert usage.request_count == 1
    assert usage.total_gb == pytest.approx(12.0)

    summary_embed: discord.Embed = sync_inter.followup.send.await_args.kwargs["embed"]
    assert summary_embed.title == "Radarr Library Sync Complete"
    fields = {f.name: f.value for f in summary_embed.fields}
    assert fields["Scanned"] == "6 item(s)"
    assert fields["Requests Created"] == "3 (1 completed, 1 downloading, 1 pending)"
    assert fields["Unclaimed Tags"] == "+2 added, -1 removed"

    # Re-running sync is idempotent (0 new requests created)
    arr.untag_label.reset_mock()
    arr.tag_label.reset_mock()
    arr.list_library.return_value = arr.list_library.return_value[:3]
    rerun_inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(rerun_inter, media_type="movie")
    rerun_fields = {
        f.name: f.value
        for f in rerun_inter.followup.send.await_args.kwargs["embed"].fields
    }
    assert (
        rerun_fields["Requests Created"] == "0 (0 completed, 0 downloading, 0 pending)"
    )
    assert rerun_fields["Existing Requests Skipped"] == "3"


async def test_request_sync_tv_creates_per_season_and_future_requests(make_bot) -> None:
    bot, arr, db, _ = await make_bot(notification_channel_id=8888)
    admin = _make_user(100, "admin_bob")
    alice = _make_user(201, "alice")
    bob = _make_user(202, "bob")

    guild = SimpleNamespace(
        id=999,
        get_member=MagicMock(side_effect=lambda uid: {201: alice, 202: bob}.get(uid)),
        fetch_member=AsyncMock(),
    )
    arr.list_tags.return_value = {10: "201", 11: "202"}
    arr.list_library.return_value = [
        LibraryItem(
            media_type="tv",
            arr_id=55,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=20.0,
            monitored=True,
            has_file=True,
            seasons=(
                SeasonInfo(1, True, 9, 9, 9, 18.0),
                SeasonInfo(2, True, 2, 2, 10, 4.0),
                SeasonInfo(3, False, 0, 0, 8, 0.0),
            ),
            series_status="continuing",
            monitor_new_items="all",
            tags=(10, 11),
        ),
        LibraryItem(
            media_type="tv",
            arr_id=56,
            external_id=999111,
            title="Orphan Show",
            year=2020,
            size_on_disk_gb=5.0,
            monitored=True,
            has_file=True,
            seasons=(SeasonInfo(1, True, 8, 8, 8, 5.0),),
            tags=(),
        ),
    ]
    arr.get_queue.return_value = [
        QueueItem(
            media_type="tv",
            queue_id=88,
            arr_id=55,
            external_id=371980,
            title="Severance S02E03",
            status="downloading",
            tracked_download_status="ok",
            tracked_download_state="downloading",
            size_gb=1.0,
            sizeleft_gb=0.5,
            progress_percent=50.0,
            timeleft="00:05:00",
            season_number=2,
        )
    ]

    inter = _make_interaction(admin, channel_id=8888, guild=guild)
    await bot.handle_request_sync_command(inter, media_type="tv")

    arr.tag_label.assert_awaited_once_with("tv", 56, "unclaimed")

    for uid in (201, 202):
        reqs = await db.list_requests(user_id=uid)
        by_key = {(r.season_mode, r.season_number): r for r in reqs}
        assert set(by_key) == {("season", 1), ("season", 2), ("future", None)}
        assert by_key[("season", 1)].status == RequestStatus.COMPLETED
        assert by_key[("season", 1)].first_episode_notified is True
        assert by_key[("season", 2)].status == RequestStatus.DOWNLOADING
        assert by_key[("season", 2)].first_episode_notified is True
        assert by_key[("future", None)].status == RequestStatus.PENDING
        assert by_key[("future", None)].baseline_season_number == 2

    embed: discord.Embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Sonarr Library Sync Complete"
    fields = {f.name: f.value for f in embed.fields}
    assert fields["Scanned"] == "2 item(s)"
    assert fields["Requests Created"] == "6 (2 completed, 2 downloading, 2 pending)"
    assert fields["Unclaimed Tags"] == "+1 added, -0 removed"


async def test_report_enforces_notification_channel(make_bot) -> None:
    bot, arr, _, _ = await make_bot(
        notification_channel_id=8888, alerts_channel_id=7777
    )
    user = _make_user(201, "alice")
    wrong_channel = _make_interaction(user, command_name="report", channel_id=1234)

    await bot.handle_report_command(
        wrong_channel, media_type="movie", name="Inception", issue="No subtitles"
    )
    arr.list_library.assert_not_awaited()
    assert "<#8888>" in wrong_channel.response.send_message.await_args.kwargs["content"]


async def test_report_single_match_dispatches_alert_and_persists_message(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        notification_channel_id=8888,
        alerts_channel_id=7777,
    )
    arr.list_library.return_value = [
        LibraryItem(
            media_type="movie",
            arr_id=12,
            external_id=27205,
            title="Inception",
            year=2010,
            size_on_disk_gb=8.5,
            monitored=True,
            has_file=True,
        )
    ]

    sent_msg = SimpleNamespace(id=55001)
    alerts_channel = SimpleNamespace(id=7777, send=AsyncMock(return_value=sent_msg))
    bot.get_channel = MagicMock(return_value=alerts_channel)  # type: ignore[method-assign]

    user = _make_user(201, "alice")
    inter = _make_interaction(user, command_name="report", channel_id=8888)
    await bot.handle_report_command(
        inter, media_type="movie", name="Inception", issue="Missing English subtitles"
    )

    arr.list_library.assert_awaited_once_with("movie")
    view: MediaSelectView = inter.followup.send.await_args.kwargs["view"]
    assert isinstance(view, MediaSelectView)
    submit_inter = _make_interaction(user, command_name="report", channel_id=8888)
    await view.submit_button.callback(submit_inter)

    alerts_channel.send.assert_awaited_once()
    send_kwargs = alerts_channel.send.await_args.kwargs
    assert send_kwargs["content"] == "<@&500>"
    alert_embed: discord.Embed = send_kwargs["embed"]
    assert alert_embed.title == "Media Report #1 — Open"
    fields = {f.name: f.value for f in alert_embed.fields}
    assert fields["Media"] == "[MOVIE] Inception"
    assert fields["Reported By"] == "alice (<@201>)"
    assert fields["Issue"] == "Missing English subtitles"

    report = await db.get_report(1)
    assert report is not None
    assert report.status == ReportStatus.OPEN
    assert report.message_id == 55001
    assert report.channel_id == 7777

    confirm = submit_inter.response.edit_message.await_args.kwargs["content"]
    assert "#1" in confirm
    assert "Inception" in confirm


async def test_report_validation_zero_and_multiple_library_matches(make_bot) -> None:
    bot, arr, db, _ = await make_bot(
        notification_channel_id=8888,
        alerts_channel_id=7777,
        admin_role_ids=(),
    )
    user = _make_user(201, "alice")

    empty_name = _make_interaction(user, channel_id=8888)
    await bot.handle_report_command(
        empty_name, media_type="tv", name="   ", issue="Bad audio"
    )
    assert (
        "non-empty title"
        in empty_name.response.send_message.await_args.kwargs["content"]
    )

    empty_issue = _make_interaction(user, channel_id=8888)
    await bot.handle_report_command(
        empty_issue, media_type="tv", name="Severance", issue="   "
    )
    assert (
        "non-empty description"
        in empty_issue.response.send_message.await_args.kwargs["content"]
    )

    long_issue = _make_interaction(user, channel_id=8888)
    await bot.handle_report_command(
        long_issue, media_type="tv", name="Severance", issue="x" * 1025
    )
    assert (
        "1024 characters"
        in long_issue.response.send_message.await_args.kwargs["content"]
    )

    arr.list_library.return_value = []
    no_match = _make_interaction(user, channel_id=8888)
    await bot.handle_report_command(
        no_match, media_type="tv", name="Unknown Show", issue="Missing episode 2"
    )
    assert (
        "No tv in your library matches"
        in no_match.followup.send.await_args.kwargs["content"]
    )

    arr.list_library.return_value = [
        LibraryItem(
            media_type="tv",
            arr_id=10,
            external_id=101,
            title="Dune Prophecy",
            year=2024,
            size_on_disk_gb=12.0,
            monitored=True,
            has_file=True,
        ),
        LibraryItem(
            media_type="tv",
            arr_id=11,
            external_id=102,
            title="Dune Chronicles",
            year=2000,
            size_on_disk_gb=9.0,
            monitored=True,
            has_file=True,
        ),
    ]
    alerts_channel = SimpleNamespace(
        id=7777, send=AsyncMock(return_value=SimpleNamespace(id=55002))
    )
    bot.get_channel = MagicMock(return_value=alerts_channel)  # type: ignore[method-assign]

    multi = _make_interaction(user, channel_id=8888)
    await bot.handle_report_command(
        multi, media_type="tv", name="Dune", issue="Episode order is swapped"
    )
    view = multi.followup.send.await_args.kwargs["view"]
    assert isinstance(view, MediaSelectView)

    select_inter = _make_interaction(user, channel_id=8888)
    view.select._values = ["1"]
    await view.select.callback(select_inter)
    submit_inter = _make_interaction(user, channel_id=8888)
    await view.submit_button.callback(submit_inter)

    # No admin roles configured -> falls back to admin user mention
    assert alerts_channel.send.await_args.kwargs["content"] == "<@100>"
    saved = await db.get_report(1)
    assert saved is not None
    assert saved.title == "Dune Chronicles"
    assert saved.media_type == "tv"
    assert "#1" in submit_inter.response.edit_message.await_args.kwargs["content"]


async def test_report_tv_season_selection_persists_and_shows_in_alert_and_resolve(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        notification_channel_id=8888,
        alerts_channel_id=7777,
    )
    arr.list_library.return_value = [
        LibraryItem(
            media_type="tv",
            arr_id=15,
            external_id=371980,
            title="Severance",
            year=2022,
            size_on_disk_gb=18.0,
            monitored=True,
            has_file=True,
            seasons=(
                SeasonInfo(1, True, 9, 9, 9, 18.0),
                SeasonInfo(2, True, 2, 0, 10, 0.0),
            ),
        )
    ]
    alerts_channel = SimpleNamespace(
        id=7777,
        send=AsyncMock(return_value=SimpleNamespace(id=55010)),
        fetch_message=AsyncMock(return_value=SimpleNamespace(edit=AsyncMock())),
    )
    bot.get_channel = MagicMock(return_value=alerts_channel)  # type: ignore[method-assign]

    user = _make_user(201, "alice")
    inter = _make_interaction(user, command_name="report tv", channel_id=8888)
    await bot.handle_report_command(
        inter, media_type="tv", name="Severance", issue="Missing episode 2"
    )
    view: MediaSelectView = inter.followup.send.await_args.kwargs["view"]
    assert view.season_select is not None
    view.season_select._values = ["2"]
    await view.season_select.callback(_make_interaction(user, channel_id=8888))

    submit_inter = _make_interaction(user, channel_id=8888)
    await view.submit_button.callback(submit_inter)

    saved = await db.get_report(1)
    assert saved is not None
    assert saved.season_mode == "season"
    assert saved.season_number == 2
    assert (
        "Severance (Season 2)"
        in submit_inter.response.edit_message.await_args.kwargs["content"]
    )
    alert_embed: discord.Embed = alerts_channel.send.await_args.kwargs["embed"]
    fields = {f.name: f.value for f in alert_embed.fields}
    assert fields["Season"] == "Season 2"

    reporter_user = SimpleNamespace(id=201, send=AsyncMock())
    bot.get_user = MagicMock(return_value=reporter_user)  # type: ignore[method-assign]
    admin = _make_user(100, "admin_user")
    resolve_inter = _make_interaction(admin, command_name="resolve")
    await bot.handle_resolve_command(resolve_inter, report_id=saved.id)
    assert "Severance (Season 2)" in reporter_user.send.await_args.args[0]
    assert (
        "Severance (Season 2)"
        in resolve_inter.followup.send.await_args.kwargs["content"]
    )


async def test_report_alert_falls_back_to_admin_dm_when_channel_unavailable(
    make_bot,
) -> None:
    bot, arr, db, _ = await make_bot(
        notification_channel_id=8888,
        alerts_channel_id=7777,
    )
    arr.list_library.return_value = [
        LibraryItem(
            media_type="movie",
            arr_id=12,
            external_id=27205,
            title="Inception",
            year=2010,
            size_on_disk_gb=8.5,
            monitored=True,
            has_file=True,
        )
    ]

    failing_channel = SimpleNamespace(
        id=7777,
        send=AsyncMock(
            side_effect=discord.HTTPException(MagicMock(status=403), "Forbidden")
        ),
    )
    bot.get_channel = MagicMock(return_value=failing_channel)  # type: ignore[method-assign]

    dm_msg = SimpleNamespace(id=66001, channel=SimpleNamespace(id=44001))
    admin_user = SimpleNamespace(id=100, send=AsyncMock(return_value=dm_msg))
    bot.get_user = MagicMock(return_value=admin_user)  # type: ignore[method-assign]

    user = _make_user(201, "alice")
    inter = _make_interaction(user, channel_id=8888)
    await bot.handle_report_command(
        inter, media_type="movie", name="Inception", issue="Stutters at 45m"
    )
    view: MediaSelectView = inter.followup.send.await_args.kwargs["view"]
    await view.submit_button.callback(_make_interaction(user, channel_id=8888))

    failing_channel.send.assert_awaited_once()
    admin_user.send.assert_awaited_once()
    saved = await db.get_report(1)
    assert saved is not None
    assert saved.message_id == 66001
    assert saved.channel_id == 44001


async def test_resolve_report_updates_alert_and_notifies_reporter_dm_first(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(
        notification_channel_id=8888,
        alerts_channel_id=7777,
    )
    report = await db.create_report(
        reporter_id=201,
        reporter_name="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=12,
        issue="Missing subtitles",
        message_id=55001,
        channel_id=7777,
    )

    non_admin = _make_user(201, "alice")
    denied = _make_interaction(non_admin, command_name="resolve")
    await bot.handle_resolve_command(denied, report_id=report.id)
    assert (
        "permission"
        in denied.response.send_message.await_args.kwargs["content"].lower()
    )

    admin = _make_user(100, "admin_user")
    bad_id = _make_interaction(admin, command_name="resolve")
    await bot.handle_resolve_command(bad_id, report_id=0)
    assert (
        "positive report ID"
        in bad_id.response.send_message.await_args.kwargs["content"]
    )

    missing = _make_interaction(admin, command_name="resolve")
    await bot.handle_resolve_command(missing, report_id=999)
    assert "was not found" in missing.followup.send.await_args.kwargs["content"]

    alert_msg = SimpleNamespace(edit=AsyncMock())
    alerts_channel = SimpleNamespace(
        id=7777,
        fetch_message=AsyncMock(return_value=alert_msg),
        send=AsyncMock(),
    )
    notif_channel = SimpleNamespace(id=8888, send=AsyncMock())
    bot.get_channel = MagicMock(  # type: ignore[method-assign]
        side_effect=lambda cid: alerts_channel if cid == 7777 else notif_channel
    )

    reporter_user = SimpleNamespace(id=201, send=AsyncMock())
    bot.get_user = MagicMock(return_value=reporter_user)  # type: ignore[method-assign]

    resolve_inter = _make_interaction(admin, command_name="resolve")
    await bot.handle_resolve_command(
        resolve_inter, report_id=report.id, note="Downloaded proper release"
    )

    resolved = await db.get_report(report.id)
    assert resolved is not None
    assert resolved.status == ReportStatus.RESOLVED
    assert resolved.resolved_by == 100
    assert resolved.resolution_note == "Downloaded proper release"

    alert_msg.edit.assert_awaited_once()
    edited_embed: discord.Embed = alert_msg.edit.await_args.kwargs["embed"]
    assert edited_embed.title == "Media Report #1 — Resolved"
    assert edited_embed.color == discord.Color.green()
    edited_fields = {f.name: f.value for f in edited_embed.fields}
    assert edited_fields["Resolved By"] == "admin_user (<@100>)"
    assert edited_fields["Note"] == "Downloaded proper release"

    reporter_user.send.assert_awaited_once()
    dm_text = reporter_user.send.await_args.args[0]
    assert "#1" in dm_text
    assert "Inception" in dm_text
    assert "Missing subtitles" in dm_text
    assert "Downloaded proper release" in dm_text
    notif_channel.send.assert_not_awaited()

    admin_reply = resolve_inter.followup.send.await_args.kwargs["content"]
    assert "Resolved report **#1**" in admin_reply

    again = _make_interaction(admin, command_name="resolve")
    await bot.handle_resolve_command(again, report_id=report.id)
    assert "already resolved" in again.followup.send.await_args.kwargs["content"]


async def test_resolve_report_falls_back_to_channel_when_reporter_dm_fails(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(notification_channel_id=8888)
    report = await db.create_report(
        reporter_id=201,
        reporter_name="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=55,
        issue="Corrupt episode 4",
    )

    reporter_user = SimpleNamespace(
        id=201,
        send=AsyncMock(
            side_effect=discord.Forbidden(MagicMock(status=403), "DMs closed")
        ),
    )
    bot.get_user = MagicMock(return_value=reporter_user)  # type: ignore[method-assign]
    notif_channel = SimpleNamespace(id=8888, send=AsyncMock())
    bot.get_channel = MagicMock(return_value=notif_channel)  # type: ignore[method-assign]

    admin = _make_user(100, "admin_user")
    inter = _make_interaction(admin, command_name="resolve")
    await bot.handle_resolve_command(inter, report_id=report.id)

    reporter_user.send.assert_awaited_once()
    notif_channel.send.assert_awaited_once()
    sent_text = notif_channel.send.await_args.args[0]
    assert "#1" in sent_text
    assert "Severance" in sent_text
    assert "Corrupt episode 4" in sent_text
    assert "<@201>" in sent_text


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


async def test_warn_missing_channel_permissions_checks_all_configured_channels(
    make_bot, caplog: pytest.LogCaptureFixture
) -> None:
    bot, _, _, _ = await make_bot(
        notification_channel_id=8888,
        alerts_channel_id=7777,
        deletion_request_channel_id=6666,
    )
    notif_ch = SimpleNamespace(
        permissions_for=lambda _me: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=True
        )
    )
    del_ch = SimpleNamespace(
        permissions_for=lambda _me: SimpleNamespace(
            view_channel=True, send_messages=False, embed_links=False
        )
    )
    channels = {8888: notif_ch, 6666: del_ch}
    guild = SimpleNamespace(
        id=999,
        me=SimpleNamespace(id=123),
        get_channel=lambda cid: channels.get(cid),
    )

    with caplog.at_level("WARNING", logger="arrbot"):
        bot._warn_missing_channel_permissions(guild)  # type: ignore[arg-type]

    messages = [rec.getMessage() for rec in caplog.records]
    assert any("alerts_channel_id=7777" in m and "not found" in m for m in messages)
    assert any(
        "deletion_request_channel_id=6666" in m and "send_messages, embed_links" in m
        for m in messages
    )
    assert not any("notification_channel_id=8888" in m for m in messages)
