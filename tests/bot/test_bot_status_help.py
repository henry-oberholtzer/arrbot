"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

import discord

from arrbot.arr_service import (
    LibraryItem,
    QueueItem,
    StatusOverview,
)
from arrbot.db import (
    RequestStatus,
)

from .helpers import _make_interaction, _make_user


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
    assert "/request remove" not in content
    assert "<#8888>" not in content
    assert "- `/remove movie <name>`" in content
    assert "- `/remove tv <name>`" in content
    assert "/delete" not in content
    assert "- `/report movie <name> <issue>`" in content
    assert "- `/report tv <name> <issue>`" in content
    assert "downloaded media requires admin approval" in content
    assert "- `/status`" in content
    assert "- `/me [status]`" in content
    assert "- `/help`" in content
    assert "/users" not in content
    assert "/sync" not in content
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
        assert "- `/users [user] [all_time]`" in admin_section
        assert "- `/sync movie`" in admin_section
        assert "- `/sync tv`" in admin_section
        assert "- `/delete movie <name>`" in admin_section
        assert "- `/delete tv <name>`" in admin_section
        assert "- `/resolve <report_id> [note]`" in admin_section
        assert "requires admin approval" not in content


async def test_requests_me_excludes_deleted_cancelled_and_pending_deletion_but_shows_rejected(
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

    me_inter = _make_interaction(user, command_name="me")
    await bot.handle_my_requests_command(me_inter)
    embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
    assert embed.fields[0].name == "Tracked Requests (2)"
    field_text = embed.fields[0].value or ""
    assert "Kept Movie" in field_text
    assert "Rejected Movie" in field_text
    assert "Cancelled Movie" not in field_text
    assert "Pending Deletion Movie" not in field_text
    assert "Deleted Movie" not in field_text

    deleted_filter_inter = _make_interaction(user, command_name="me")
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
            status=RequestStatus.COMPLETED if idx < 20 else RequestStatus.REJECTED,
        )

    me_inter = _make_interaction(user, command_name="me")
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

    me_inter = _make_interaction(user, command_name="me")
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

    inter = _make_interaction(admin, command_name="users")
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

    large_inter = _make_interaction(admin, command_name="users")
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
    long_title_inter = _make_interaction(admin, command_name="users")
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


async def test_requests_me_and_users_show_other_quota_counted_requesters(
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

    # Cancelled request for alice (also shared with bob): hidden in /me, shown without suffix in /users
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

    me_inter = _make_interaction(alice, command_name="me")
    await bot.handle_my_requests_command(me_inter)
    me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
    me_text = "\n".join(f.value or "" for f in me_embed.fields)
    assert (
        "**Barbarella** [MOVIE, `completed`, 6.9 GB, requested by 2 other users]"
        in me_text
    )
    assert (
        "**Rejected Shared** [MOVIE, `rejected`, 4.0 GB, requested by 1 other user]"
        in me_text
    )
    assert "**Severance (Season 1)** [TV, `completed`, 10.0 GB]" in me_text
    assert "Cancelled Shared" not in me_text

    admin_inter = _make_interaction(admin, command_name="users")
    await bot.handle_admin_user_requests_command(admin_inter, target_user=alice)
    admin_embed: discord.Embed = admin_inter.followup.send.await_args.kwargs["embed"]
    admin_text = "\n".join(f.value or "" for f in admin_embed.fields[1:])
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

    # Invoking the /me app command directly with a Choice filters by that status
    me_cmd = bot.tree.get_command("me")
    assert me_cmd is not None
    choice_inter = _make_interaction(alice, command_name="me")
    await me_cmd.callback(
        choice_inter,  # type: ignore[arg-type]
        status=discord.app_commands.Choice(name="Rejected", value="rejected"),
    )
    choice_embed: discord.Embed = choice_inter.followup.send.await_args.kwargs["embed"]
    choice_text = "\n".join(f.value or "" for f in choice_embed.fields)
    assert "Rejected Shared" in choice_text
    assert "Barbarella" not in choice_text
