"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import PropertyMock, patch

import discord

from arrbot.db import (
    RequestStatus,
)

from .helpers import _make_interaction, _make_user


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
    assert "### Library Management" in content
    assert "- `/request <movie|tv> <name>`" in content
    assert "- `/remove <movie|tv> <name>`" in content
    assert "- `/report <movie|tv> <name> <issue>`" in content
    assert "### Info" in content
    assert "- `/library [status]`" in content
    assert "- `/help`" in content
    assert "### Administrative" not in content
    assert "/users [user] [all_time]" not in content
    assert "/sync <movie|tv>" not in content
    assert "/delete <movie|tv> <name>" not in content
    assert "/resolve <report_id> [note]" not in content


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

        assert "### Administrative" in content
        admin_section = content.split("### Administrative", maxsplit=1)[1]
        assert "- `/users [user] [all_time]`" in admin_section
        assert "/sync <movie|tv>" in admin_section
        assert "/delete <movie|tv> <name>" in admin_section
        assert "/resolve <report_id> [note]" in admin_section


async def test_help_command_omits_all_time_on_users_when_window_days_disabled(
    make_bot,
) -> None:
    bot, _, _, _ = await make_bot(window_days=-1)
    admin = _make_user(100, "admin_user")
    inter = _make_interaction(admin, command_name="help")

    await bot.handle_help_command(inter)

    content = inter.response.send_message.await_args.kwargs["content"]
    admin_section = content.split("### Administrative", maxsplit=1)[1]
    assert "- `/users [user]` —" in admin_section
    assert "all_time" not in admin_section


async def test_help_command_reflects_configured_request_labels(make_bot) -> None:
    bot, _, _, _ = await make_bot(
        radarr_request_label="4k",
        sonarr_request_label="hdtv",
    )

    regular_user = _make_user(201, "alice")
    user_inter = _make_interaction(regular_user, command_name="help")
    await bot.handle_help_command(user_inter)
    user_content = user_inter.response.send_message.await_args.kwargs["content"]
    assert len(user_content) <= 2000
    assert "- `/request <4k|hdtv> <name>`" in user_content
    assert "- `/remove <4k|hdtv> <name>`" in user_content
    assert "- `/report <4k|hdtv> <name> <issue>`" in user_content
    assert "<movie|tv>" not in user_content

    admin_user = _make_user(100, "admin_user")
    admin_inter = _make_interaction(admin_user, command_name="help")
    await bot.handle_help_command(admin_inter)
    admin_content = admin_inter.response.send_message.await_args.kwargs["content"]
    assert len(admin_content) <= 2000
    admin_section = admin_content.split("### Administrative", maxsplit=1)[1]
    assert (
        "- `/sync <4k|hdtv>` — Sync media tags with tracked requests & mark unclaimed"
        in admin_section
    )
    assert "- `/delete <4k|hdtv> <name>`" in admin_section


async def test_help_command_omits_target_labels_when_single_service_configured(
    make_bot,
) -> None:
    for flags in (
        {"include_radarr": True, "include_sonarr": False},
        {"include_radarr": False, "include_sonarr": True},
    ):
        bot, _, _, _ = await make_bot(**flags)
        admin_user = _make_user(100, "admin_user")
        inter = _make_interaction(admin_user, command_name="help")
        await bot.handle_help_command(inter)

        content = inter.response.send_message.await_args.kwargs["content"]
        assert "- `/request <name>` —" in content
        assert "- `/remove <name>` —" in content
        assert "- `/report <name> <issue>` —" in content
        assert "- `/sync` —" in content
        assert "- `/delete <name>` —" in content
        assert "<movie|tv>" not in content


async def test_help_command_uses_text_help_overrides(make_bot) -> None:
    bot, _, _, _ = await make_bot(
        radarr_request_label="4k",
        sonarr_request_label="hdtv",
        text={
            "help": {
                "title": "## Custom %s Help",
                "library_section": "Media Requests",
                "info_section": "Details",
                "admin_section": "Staff",
                "request": "Request 4k or hdtv (note: 4K requires approval)",
                "library": "Check your queue and quota",
                "sync": "Sync 4k & hdtv tags",
            }
        },
    )

    admin_user = _make_user(100, "admin_user")
    inter = _make_interaction(admin_user, command_name="help")
    await bot.handle_help_command(inter)

    content = inter.response.send_message.await_args.kwargs["content"]
    assert content.startswith("## Custom arrbot Help\n")
    assert "### Media Requests" in content
    assert (
        "- `/request <4k|hdtv> <name>` — Request 4k or hdtv (note: 4K requires approval)"
        in content
    )
    assert "### Details" in content
    assert "- `/library [status]` — Check your queue and quota" in content
    assert "### Staff" in content
    assert "- `/sync <4k|hdtv>` — Sync 4k & hdtv tags" in content


async def test_help_command_reflects_custom_text_command_names(make_bot) -> None:
    bot, _, _, _ = await make_bot(
        text={
            "commands": {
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
        }
    )

    admin_user = _make_user(100, "admin_user")
    inter = _make_interaction(admin_user, command_name="ayuda")
    await bot.handle_help_command(inter)

    content = inter.response.send_message.await_args.kwargs["content"]
    assert "- `/pedir <movie|tv> <name>` —" in content
    assert "- `/quitar <movie|tv> <name>` —" in content
    assert "- `/reportar <movie|tv> <name> <issue>` —" in content
    assert "- `/biblioteca [status]` —" in content
    assert "- `/ayuda` —" in content
    assert "- `/usuarios [user] [all_time]` —" in content
    assert "- `/sincronizar <movie|tv>` —" in content
    assert "- `/eliminar <movie|tv> <name>` —" in content
    assert "- `/resolver <report_id> [note]` —" in content


async def test_help_command_uses_server_display_name_with_user_fallback(
    make_bot,
) -> None:
    bot, _, _, _ = await make_bot()
    regular_user = _make_user(201, "alice")
    guild = SimpleNamespace(me=SimpleNamespace(display_name="CinemaBot"))

    with patch.object(
        type(bot),
        "user",
        new_callable=PropertyMock,
        return_value=SimpleNamespace(display_name="AppBot"),
    ):
        guild_inter = _make_interaction(regular_user, command_name="help", guild=guild)
        await bot.handle_help_command(guild_inter)
        guild_content = guild_inter.response.send_message.await_args.kwargs["content"]
        assert guild_content.startswith("## CinemaBot Commands\n")

        dm_inter = _make_interaction(regular_user, command_name="help", guild=None)
        await bot.handle_help_command(dm_inter)
        dm_content = dm_inter.response.send_message.await_args.kwargs["content"]
        assert dm_content.startswith("## AppBot Commands\n")


async def test_library_excludes_deleted_cancelled_and_pending_deletion_but_shows_rejected(
    make_bot,
) -> None:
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
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Rejected Movie",
        external_id=27206,
        size_gb=8.0,
        status=RequestStatus.REJECTED,
    )
    for title, ext_id, st in (
        ("Cancelled Movie", 900, RequestStatus.CANCELLED),
        ("Pending Deletion Movie", 901, RequestStatus.PENDING_DELETION),
    ):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title=title,
            external_id=ext_id,
            size_gb=5.0,
            status=st,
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

    lib_inter = _make_interaction(user, command_name="library")
    await bot.handle_library_command(lib_inter)
    embed: discord.Embed = lib_inter.followup.send.await_args.kwargs["embed"]
    assert embed.title == "Your Library"
    assert embed.fields == []
    desc_text = embed.description or ""
    assert "Kept Movie" in desc_text
    assert "Rejected Movie" in desc_text
    assert "Cancelled Movie" not in desc_text
    assert "Pending Deletion Movie" not in desc_text
    assert "Deleted Movie" not in desc_text

    deleted_filter_inter = _make_interaction(user, command_name="library")
    await bot.handle_library_command(deleted_filter_inter, status="deleted")
    filtered_embed: discord.Embed = (
        deleted_filter_inter.followup.send.await_args.kwargs["embed"]
    )
    assert filtered_embed.title == "Your Library"
    assert filtered_embed.fields == []
    assert filtered_embed.description == "No matching requests found."


async def test_library_shows_all_requests_and_fits_in_description(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(max_requests=20, max_gb=500.0)
    user = _make_user(201, "alice")

    # 25 non-deleted requests fit in a single description embed with no Tracked Requests headers
    for idx in range(25):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title=f"Requested Movie Number {idx:02d} With Long Title",
            external_id=2000 + idx,
            size_gb=10.0,
            status=RequestStatus.COMPLETED if idx < 20 else RequestStatus.REJECTED,
        )

    lib_inter = _make_interaction(user, command_name="library")
    await bot.handle_library_command(lib_inter)

    sent_embeds = [
        call.kwargs["embed"] for call in lib_inter.followup.send.await_args_list
    ]
    assert len(sent_embeds) == 1
    embed = sent_embeds[0]
    assert embed.title == "Your Library"
    assert embed.fields == []
    assert len(embed.description or "") <= 4096
    assert "Tracked Requests" not in (embed.description or "")
    for idx in range(25):
        assert f"Requested Movie Number {idx:02d} With Long Title" in (
            embed.description or ""
        )
    assert embed.footer.text == "7d quota: 20/20 requests • 200.0/500.0 GB"


async def test_library_paginates_across_multiple_embeds_when_very_large(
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

    lib_inter = _make_interaction(user, command_name="library")
    await bot.handle_library_command(lib_inter)

    sent_embeds = [
        call.kwargs["embed"] for call in lib_inter.followup.send.await_args_list
    ]
    assert len(sent_embeds) >= 2
    assert sent_embeds[0].title == "Your Library"
    assert sent_embeds[-1].title == "Your Library (cont.)"
    assert sent_embeds[-1].footer.text == "7d quota: 110 requests • 110.0 GB"

    combined_lines = []
    for emb in sent_embeds:
        assert len(emb) <= 6000
        assert emb.fields == []
        assert len(emb.description or "") <= 4096
        assert "Tracked Requests" not in (emb.description or "")
        combined_lines.append(emb.description or "")
    combined = "\n".join(combined_lines)
    for idx in range(110):
        assert f"Long Series Title Entry {idx:03d} Extended Name" in combined


async def test_requests_users_target_renders_in_description_and_paginates_within_discord_limits(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot(max_requests=-1, max_gb=-1)
    admin = _make_user(100, "admin_bob")
    target = _make_user(201, "alice")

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

    inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(inter, target_user=target)

    sent_embeds = [call.kwargs["embed"] for call in inter.followup.send.await_args_list]
    assert len(sent_embeds) == 1
    embed = sent_embeds[0]
    assert embed.fields == []
    desc = embed.description or ""
    assert desc.startswith("**Rolling Window Usage:** 15 requests, 75.0 GB over 7d\n\n")
    assert "Tracked Requests" not in desc
    assert len(desc) <= 4096
    assert (
        "1 — **Very Long Series Title Entry Number 14 For Admin Inspection (Future Seasons)** [TV, `completed`, 5.0 GB]"
        in desc
    )
    for idx in range(15):
        assert f"Very Long Series Title Entry Number {idx:02d}" in desc

    # Very large history paginates cleanly across multiple embeds without exceeding Discord limits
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

    large_inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(large_inter, target_user=target)

    large_embeds = [
        call.kwargs["embed"] for call in large_inter.followup.send.await_args_list
    ]
    assert len(large_embeds) >= 2
    assert large_embeds[0].title == f"Request Summary for {target}"
    assert large_embeds[-1].title == f"Request Summary for {target} (cont.)"
    for emb in large_embeds:
        assert len(emb.title or "") <= 256
        assert len(emb) <= 6000
        assert emb.fields == []
        assert len(emb.description or "") <= 4096
        assert "Tracked Requests" not in (emb.description or "")
    large_combined = "\n".join(emb.description or "" for emb in large_embeds)
    assert "Extended Movie Request Entry 114 Long Title" in large_combined


async def test_requests_users_target_handles_empty_history_and_long_username(
    make_bot,
) -> None:
    bot, _, db, _ = await make_bot()
    admin = _make_user(100, "admin_bob")
    long_target = _make_user(299, "x" * 300)

    # Empty all-users totals produces clean empty-state message
    empty_all_inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(empty_all_inter)
    empty_all_embed: discord.Embed = empty_all_inter.followup.send.await_args.kwargs[
        "embed"
    ]
    assert empty_all_embed.description == "No counted user requests in this window."

    inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(inter, target_user=long_target)

    sent_embeds = [call.kwargs["embed"] for call in inter.followup.send.await_args_list]
    assert len(sent_embeds) == 1
    embed = sent_embeds[0]
    assert len(embed.title or "") == 256
    assert embed.fields == []
    assert embed.description == "**Rolling Window Usage:** 0 requests, 0.0 GB over 7d"

    # Single request exceeding description budget is truncated cleanly within Discord limits
    await db.create_request(
        user_id=299,
        username="long_user",
        media_type="movie",
        title="A" * 4500,
        external_id=7999,
        size_gb=1.0,
        status=RequestStatus.COMPLETED,
    )
    long_title_inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(
        long_title_inter, target_user=long_target
    )
    long_title_embed: discord.Embed = long_title_inter.followup.send.await_args.kwargs[
        "embed"
    ]
    assert long_title_embed.fields == []
    assert len(long_title_embed.description or "") <= 4096
    assert (long_title_embed.description or "").endswith("…")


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

    inter = _make_interaction(admin, command_name="users")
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


async def test_library_and_users_show_other_quota_counted_requesters(
    make_bot,
) -> None:
    # Works regardless of weighted_requests (default False)
    bot, _, db, _ = await make_bot(weighted_requests=False)
    alice = _make_user(201, "alice")
    admin = _make_user(100, "admin_bob")

    # Barbarella: alice (COMPLETED) + 2 other quota-counted users (bob COMPLETED, charlie DOWNLOADING)
    # + 1 other PENDING (excluded from count)
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.COMPLETED,
    )
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.COMPLETED,
    )
    await db.create_request(
        user_id=203,
        username="charlie",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.DOWNLOADING,
    )
    await db.create_request(
        user_id=204,
        username="dave",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.PENDING,
    )

    # Rejected Movie: alice (REJECTED) + 1 other quota-counted user (bob COMPLETED) -> shows 1 other user
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Rejected Shared",
        external_id=126,
        size_gb=4.0,
        status=RequestStatus.REJECTED,
    )
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Rejected Shared",
        external_id=126,
        size_gb=4.0,
        status=RequestStatus.COMPLETED,
    )

    # Solo Show S1 for alice; bob only requested S2 -> 0 other users for alice's S1
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        size_gb=10.0,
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
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=2,
    )

    # Cancelled request for alice (also shared with bob): hidden in /library, shown without suffix in /users
    await db.create_request(
        user_id=201,
        username="alice",
        media_type="movie",
        title="Cancelled Shared",
        external_id=127,
        size_gb=3.0,
        status=RequestStatus.CANCELLED,
    )
    await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Cancelled Shared",
        external_id=127,
        size_gb=3.0,
        status=RequestStatus.COMPLETED,
    )

    lib_inter = _make_interaction(alice, command_name="library")
    await bot.handle_library_command(lib_inter)
    lib_embed: discord.Embed = lib_inter.followup.send.await_args.kwargs["embed"]
    lib_text = lib_embed.description or ""
    assert (
        "**Barbarella** [MOVIE, `completed`, 6.9 GB, requested by 2 other users]"
        in lib_text
    )
    assert (
        "**Rejected Shared** [MOVIE, `rejected`, 4.0 GB, requested by 1 other user]"
        in lib_text
    )
    assert "**Severance (Season 1)** [TV, `completed`, 10.0 GB]" in lib_text
    assert "Cancelled Shared" not in lib_text

    admin_inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(admin_inter, target_user=alice)
    admin_embed: discord.Embed = admin_inter.followup.send.await_args.kwargs["embed"]
    admin_text = admin_embed.description or ""
    assert (
        "**Barbarella** [MOVIE, `completed`, 6.9 GB, requested by 2 other users]"
        in admin_text
    )
    assert (
        "**Rejected Shared** [MOVIE, `rejected`, 4.0 GB, requested by 1 other user]"
        in admin_text
    )
    assert "**Severance (Season 1)** [TV, `completed`, 10.0 GB]" in admin_text
    assert "**Cancelled Shared** [MOVIE, `cancelled`, 3.0 GB]" in admin_text

    # Invoking the /library app command directly with a Choice filters by that status
    library_cmd = bot.tree.get_command("library")
    assert library_cmd is not None
    choice_inter = _make_interaction(alice, command_name="library")
    await library_cmd.callback(
        choice_inter,  # type: ignore[arg-type]
        status=discord.app_commands.Choice(name="Rejected", value="rejected"),
    )
    choice_embed: discord.Embed = choice_inter.followup.send.await_args.kwargs["embed"]
    choice_text = choice_embed.description or ""
    assert "Rejected Shared" in choice_text
    assert "Barbarella" not in choice_text
