"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord

from arrbot.arr_service import (
    LibraryItem,
    SeasonInfo,
)
from arrbot.db import (
    ReportStatus,
)
from arrbot.views import (
    MediaSelectView,
)

from .helpers import _make_interaction, _make_user


async def test_report_allowed_from_any_channel(make_bot) -> None:
    bot, arr, _, _ = await make_bot(
        notification_channel_id=8888, alerts_channel_id=7777
    )
    arr.list_library.return_value = []
    user = _make_user(201, "alice")
    other_channel = _make_interaction(user, command_name="report", channel_id=1234)

    await bot.handle_report_command(
        other_channel, media_type="movie", name="Inception", issue="No subtitles"
    )
    arr.list_library.assert_awaited_once_with("movie")
    assert (
        "No movie in your library"
        in other_channel.followup.send.await_args.kwargs["content"]
    )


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
