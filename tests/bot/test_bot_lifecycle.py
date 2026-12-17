"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import discord
import pytest
from discord import app_commands

from arrbot.arr_service import (
    ArrServiceError,
)
from arrbot.bot import (
    REQUEST_DISMISS_AFTER_SECONDS,
    REQUIRED_BOT_PERMISSIONS,
    DiscordConnectionError,
    build_invite_url,
)
from arrbot.permissions import is_admin

from .helpers import _make_config, _make_interaction, _make_user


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
        "sync",
        "remove",
        "delete",
        "report",
        "resolve",
        "help",
        "library",
        "users",
    }

    req_sub = {c.name for c in top_level["request"].commands}  # type: ignore[attr-defined]
    sync_sub = {c.name for c in top_level["sync"].commands}  # type: ignore[attr-defined]
    rem_sub = {c.name for c in top_level["remove"].commands}  # type: ignore[attr-defined]
    del_sub = {c.name for c in top_level["delete"].commands}  # type: ignore[attr-defined]
    rep_sub = {c.name for c in top_level["report"].commands}  # type: ignore[attr-defined]
    assert req_sub == {"tv", "movie"}
    assert sync_sub == {"tv", "movie"}
    assert rem_sub == {"tv", "movie"}
    assert del_sub == {"tv", "movie"}
    assert rep_sub == {"tv", "movie"}

    admin_perms = discord.Permissions(administrator=True)
    for admin_cmd_name in ("sync", "delete", "users", "resolve"):
        assert top_level[admin_cmd_name].default_permissions == admin_perms
    for public_cmd_name in ("request", "remove", "report", "help", "library"):
        assert top_level[public_cmd_name].default_permissions is None

    library_cmd = top_level["library"]
    assert [c.value for c in library_cmd.parameters[0].choices] == [  # type: ignore[attr-defined]
        "pending_approval",
        "approved",
        "pending",
        "downloading",
        "completed",
        "rejected",
        "failed",
    ]

    users_cmd = top_level["users"]
    assert [p.name for p in users_cmd.parameters] == ["user", "all_time"]  # type: ignore[attr-defined]

    bot.tree.copy_global_to = MagicMock()
    bot.tree.sync = AsyncMock(return_value=[])
    await bot.setup_hook()
    bot.arr.resolve_quality_profiles.assert_awaited_once()
    bot.tree.copy_global_to.assert_called_once()
    bot.tree.sync.assert_awaited_once()
    assert bot.tree.sync.await_args.kwargs["guild"].id == 12345


async def test_bot_uses_configured_request_labels_for_commands_and_dispatch(
    make_bot,
) -> None:
    bot, arr, _, _ = await make_bot(
        radarr_request_label="4k",
        sonarr_request_label="hdtv",
    )
    top_level = {cmd.name: cmd for cmd in bot.tree.get_commands()}
    for group_name in ("request", "sync", "remove", "delete", "report"):
        sub_names = {c.name for c in top_level[group_name].commands}  # type: ignore[attr-defined]
        assert sub_names == {"4k", "hdtv"}

    user = _make_user(201, "alice")
    arr.search.return_value = []

    req_4k = top_level["request"].get_command("4k")  # type: ignore[attr-defined]
    inter_4k = _make_interaction(user, command_name="request 4k")
    inter_4k.followup.send = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    await req_4k.callback(inter_4k, name="Dune")
    arr.search.assert_awaited_with("movie", "Dune", limit=10)
    assert (
        "No 4k results found matching **Dune**."
        in inter_4k.followup.send.await_args.kwargs["content"]
    )

    req_hdtv = top_level["request"].get_command("hdtv")  # type: ignore[attr-defined]
    inter_hdtv = _make_interaction(user, command_name="request hdtv")
    inter_hdtv.followup.send = AsyncMock(
        return_value=SimpleNamespace(delete=AsyncMock())
    )
    await req_hdtv.callback(inter_hdtv, name="Severance")
    arr.search.assert_awaited_with("tv", "Severance", limit=10)
    assert (
        "No hdtv results found matching **Severance**."
        in inter_hdtv.followup.send.await_args.kwargs["content"]
    )


async def test_bot_registers_text_hint_overrides(make_bot) -> None:
    bot, _, _, _ = await make_bot(
        radarr_request_label="4k",
        sonarr_request_label="hdtv",
        text={
            "hint": {
                "request": "Solicitar contenido",
                "request_movie": "Pedir pelicula 4k",
                "request_movie_name": "Nombre de la pelicula",
                "library_status": "Filtrar por estado",
            }
        },
    )

    request_group = bot.tree.get_command("request")
    assert request_group is not None
    assert request_group.description == "Solicitar contenido"

    movie_cmd = request_group.get_command("4k")  # type: ignore[attr-defined]
    assert movie_cmd is not None
    assert movie_cmd.description == "Pedir pelicula 4k"
    assert movie_cmd.parameters[0].description == "Nombre de la pelicula"

    library_cmd = bot.tree.get_command("library")
    assert library_cmd is not None
    assert library_cmd.parameters[0].description == "Filtrar por estado"  # type: ignore[attr-defined]


async def test_bot_flattens_commands_when_only_radarr_is_configured(
    make_bot,
) -> None:
    bot, arr, _, _ = await make_bot(include_radarr=True, include_sonarr=False)
    top_level = {cmd.name: cmd for cmd in bot.tree.get_commands()}
    admin_perms = discord.Permissions(administrator=True)

    for cmd_name in ("request", "remove", "report", "sync", "delete"):
        cmd = top_level[cmd_name]
        assert isinstance(cmd, app_commands.Command)
    assert top_level["sync"].default_permissions == admin_perms
    assert top_level["delete"].default_permissions == admin_perms
    assert top_level["request"].description == "Request media"
    assert top_level["request"].parameters[0].description == "Movie title to search for"  # type: ignore[attr-defined]

    user = _make_user(201, "alice")
    arr.search.return_value = []
    inter = _make_interaction(user, command_name="request")
    inter.followup.send = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    await top_level["request"].callback(inter, name="Dune")  # type: ignore[attr-defined]
    arr.search.assert_awaited_once_with("movie", "Dune", limit=10)


async def test_bot_flattens_commands_when_only_sonarr_is_configured(
    make_bot,
) -> None:
    bot, arr, _, _ = await make_bot(include_radarr=False, include_sonarr=True)
    top_level = {cmd.name: cmd for cmd in bot.tree.get_commands()}

    for cmd_name in ("request", "remove", "report", "sync", "delete"):
        cmd = top_level[cmd_name]
        assert isinstance(cmd, app_commands.Command)
    assert top_level["request"].description == "Request media"
    assert (
        top_level["request"].parameters[0].description
        == "TV series title to search for"
    )  # type: ignore[attr-defined]

    user = _make_user(201, "alice")
    arr.search.return_value = []
    inter = _make_interaction(user, command_name="request")
    inter.followup.send = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    await top_level["request"].callback(inter, name="Severance")  # type: ignore[attr-defined]
    arr.search.assert_awaited_once_with("tv", "Severance", limit=10)


async def test_bot_registers_custom_text_command_names(make_bot) -> None:
    custom_commands = {
        "request": "pedir",
        "remove": "quitar",
        "report": "reportar",
        "library": "biblioteca",
        "help": "ayuda",
        "users": "usuarios",
        "sync": "sincronizar",
        "delete": "eliminar",
        "resolve": "resolver",
    }
    bot, arr, _, _ = await make_bot(text={"commands": custom_commands})
    top_level = {cmd.name: cmd for cmd in bot.tree.get_commands()}
    assert set(top_level) == set(custom_commands.values())

    admin_perms = discord.Permissions(administrator=True)
    for admin_key in ("sync", "delete", "users", "resolve"):
        assert top_level[custom_commands[admin_key]].default_permissions == admin_perms

    user = _make_user(201, "alice")
    arr.search.return_value = []
    pedir_movie = top_level["pedir"].get_command("movie")  # type: ignore[attr-defined]
    inter = _make_interaction(user, command_name="pedir movie")
    inter.followup.send = AsyncMock(return_value=SimpleNamespace(delete=AsyncMock()))
    await pedir_movie.callback(inter, name="Dune")
    arr.search.assert_awaited_once_with("movie", "Dune", limit=10)

    # Also verify flattened single-service registration with custom command names
    single_bot, single_arr, _, _ = await make_bot(
        include_sonarr=False,
        text={"commands": {"request": "solicitar", "delete": "borrar"}},
    )
    single_top = {cmd.name: cmd for cmd in single_bot.tree.get_commands()}
    assert isinstance(single_top["solicitar"], app_commands.Command)
    assert isinstance(single_top["borrar"], app_commands.Command)
    assert single_top["borrar"].default_permissions == admin_perms
    single_arr.search.return_value = []
    single_inter = _make_interaction(user, command_name="solicitar")
    single_inter.followup.send = AsyncMock(
        return_value=SimpleNamespace(delete=AsyncMock())
    )
    await single_top["solicitar"].callback(single_inter, name="Arrival")  # type: ignore[attr-defined]
    single_arr.search.assert_awaited_once_with("movie", "Arrival", limit=10)


async def test_users_command_omits_all_time_option_when_window_days_disabled(
    make_bot,
) -> None:
    bot, _, _, _ = await make_bot(window_days=-1)
    users_cmd = bot.tree.get_command("users")
    assert users_cmd is not None
    assert users_cmd.default_permissions == discord.Permissions(administrator=True)
    assert [p.name for p in users_cmd.parameters] == ["user"]  # type: ignore[attr-defined]

    admin = _make_user(100, "admin_user")
    inter = _make_interaction(admin, command_name="users")
    await users_cmd.callback(inter)  # type: ignore[attr-defined]
    embed: discord.Embed = inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "User Request Totals (All Time)"


async def test_setup_hook_syncs_globally_when_no_guild_id(make_bot) -> None:
    bot, _, _, _ = await make_bot(guild_id=None)
    bot.tree.copy_global_to = MagicMock()
    bot.tree.sync = AsyncMock(return_value=[])
    await bot.setup_hook()
    bot.tree.copy_global_to.assert_not_called()
    bot.tree.sync.assert_awaited_once_with()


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

    inter3 = _make_interaction(_make_user(201), command_name="library")
    unexpected = app_commands.CommandInvokeError(
        MagicMock(), RuntimeError("unexpected")
    )
    await bot.on_app_command_error(inter3, unexpected)
    assert (
        "unexpected error" in inter3.response.send_message.await_args.kwargs["content"]
    )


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


async def test_setup_hook_propagates_quality_profile_resolution_error(
    make_bot,
) -> None:
    bot, arr, _, _ = await make_bot(guild_id=999)
    arr.resolve_quality_profiles.side_effect = ArrServiceError(
        "radarr",
        "resolve_quality_profile",
        "Quality profile 'Missing' not found in radarr.",
    )

    with pytest.raises(ArrServiceError, match="not found in radarr"):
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


async def test_request_commands_allowed_in_any_channel_when_notification_channel_set(
    make_bot,
) -> None:
    bot, arr, _, _ = await make_bot(notification_channel_id=8888)
    user = _make_user(201, "alice")

    # /request works outside notification_channel_id and still auto-dismisses empty search results
    arr.search.return_value = []
    other_ch_inter = _make_interaction(user, command_name="request tv", channel_id=1111)
    followup_msg = SimpleNamespace(delete=AsyncMock())
    other_ch_inter.followup.send = AsyncMock(return_value=followup_msg)
    await bot.handle_request_command(other_ch_inter, media_type="tv", name="Severance")
    arr.search.assert_awaited_once_with("tv", "Severance", limit=10)
    followup_msg.delete.assert_awaited_once_with(delay=REQUEST_DISMISS_AFTER_SECONDS)

    # /remove also works outside notification_channel_id
    remove_inter = _make_interaction(user, command_name="remove tv", channel_id=1111)
    await bot.handle_remove_command(remove_inter, media_type="tv", name="Severance")
    assert (
        "No active or pending tv in your requests"
        in remove_inter.followup.send.await_args.kwargs["content"]
    )


async def test_warn_missing_channel_permissions_checks_all_configured_channels(
    make_bot, caplog: pytest.LogCaptureFixture
) -> None:
    bot, _, _, _ = await make_bot(
        notification_channel_id=8888,
        admin_channel_id=7777,
    )
    notif_ch = SimpleNamespace(
        permissions_for=lambda _me: SimpleNamespace(
            view_channel=True, send_messages=True, embed_links=True
        )
    )
    admin_ch = SimpleNamespace(
        permissions_for=lambda _me: SimpleNamespace(
            view_channel=True, send_messages=False, embed_links=False
        )
    )
    channels = {8888: notif_ch, 7777: admin_ch}
    guild = SimpleNamespace(
        id=999,
        me=SimpleNamespace(id=123),
        get_channel=lambda cid: channels.get(cid),
    )

    with caplog.at_level("WARNING", logger="arrbot"):
        bot._warn_missing_channel_permissions(guild)  # type: ignore[arg-type]

    messages = [rec.getMessage() for rec in caplog.records]
    assert any(
        "admin_channel_id=7777" in m and "send_messages, embed_links" in m
        for m in messages
    )
    assert not any("notification_channel_id=8888" in m for m in messages)

    # Also warn when a configured channel is missing from the guild
    bot_missing, _, _, _ = await make_bot(admin_channel_id=7777)
    guild_missing = SimpleNamespace(
        id=999, me=SimpleNamespace(id=123), get_channel=lambda _cid: None
    )
    caplog.clear()
    with caplog.at_level("WARNING", logger="arrbot"):
        bot_missing._warn_missing_channel_permissions(guild_missing)  # type: ignore[arg-type]
    assert any(
        "admin_channel_id=7777" in rec.getMessage() and "not found" in rec.getMessage()
        for rec in caplog.records
    )
