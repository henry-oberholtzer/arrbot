"""Tests for rolling-window quota enforcement and user/admin request tracking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from arrbot.arr_service import DuplicateCheckResult, StatusOverview
from arrbot.bot import ArrBot
from arrbot.db import Database, RequestStatus
from arrbot.quotas import QuotaService

from .helpers import _make_config, _make_interaction, _make_user


async def test_my_requests_and_admin_user_totals_commands(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path, window_days=7, max_requests=5, max_gb=100.0)
    db = Database(cfg.database.path)
    await db.initialize()
    arr = SimpleNamespace(
        check_duplicate=AsyncMock(return_value=DuplicateCheckResult()),
        get_status_overview=AsyncMock(
            return_value=StatusOverview(incomplete=[], completed=[])
        ),
        close=AsyncMock(),
    )
    bot = ArrBot(cfg, db=db, arr=arr)  # type: ignore[arg-type]

    try:
        now = datetime.now(UTC)
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            size_gb=12.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=1),
        )
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=371980,
            size_gb=20.0,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(hours=3),
        )
        await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Old Bob Film",
            external_id=99,
            size_gb=15.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=20),
        )

        # User queries own requests with status filter
        alice = _make_user(201, "alice")
        me_inter = _make_interaction(alice)
        await bot.handle_my_requests_command(me_inter, status="downloading")
        embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert "Severance" in (embed.fields[0].value or "")
        assert "Inception" not in (embed.fields[0].value or "")
        assert "2/5 requests" in (embed.footer.text or "")
        assert "32.0/100.0 GB" in (embed.footer.text or "")

        # Invalid status filter gives helpful message
        bad_inter = _make_interaction(alice)
        await bot.handle_my_requests_command(bad_inter, status="nonsense")
        assert (
            "Unknown status"
            in bad_inter.response.send_message.await_args.kwargs["content"]
        )

        # Non-admin blocked from inspecting all users
        denied_inter = _make_interaction(alice)
        await bot.handle_admin_user_requests_command(denied_inter)
        assert (
            "Only designated admins"
            in denied_inter.response.send_message.await_args.kwargs["content"]
        )

        # Admin inspects rolling window totals (only alice inside 7d)
        admin = _make_user(100, "admin_bob")
        window_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(window_inter, all_time=False)
        window_embed: discord.Embed = window_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert "201" in (window_embed.description or "")
        assert "202" not in (window_embed.description or "")

        # Admin inspects all-time totals (both alice and bob)
        all_time_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(all_time_inter, all_time=True)
        all_embed: discord.Embed = all_time_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert "201" in (all_embed.description or "")
        assert "202" in (all_embed.description or "")

        # Admin inspects specific user
        target_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(target_inter, target_user=alice)
        target_embed: discord.Embed = target_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert "2 requests, 32.0 GB" in (target_embed.fields[0].value or "")
        assert "Inception" in (target_embed.fields[1].value or "")
    finally:
        await db.close()


async def test_max_requests_only_ignores_gb_and_formats_footer_without_denominator(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=7, max_requests=2, max_gb=-1)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Huge Film",
            external_id=1,
            size_gb=500.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=1),
        )

        # Very large second request is still allowed because max_gb is disabled
        d_ok = await quotas.evaluate_request(user, additional_gb=999.0, now=now)
        assert d_ok.allowed is True
        assert d_ok.remaining_requests == 1
        assert d_ok.remaining_gb is None

        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Second Show",
            external_id=2,
            size_gb=25.0,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(hours=2),
        )

        d_blocked = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_blocked.allowed is False
        assert d_blocked.violation_type == "max_requests"

        arr = SimpleNamespace(
            get_status_overview=AsyncMock(
                return_value=StatusOverview(incomplete=[], completed=[])
            ),
            check_duplicate=AsyncMock(
                return_value=DuplicateCheckResult(library_item=None, queue_item=None)
            ),
        )
        bot = ArrBot(cfg, db=db, arr=arr)  # type: ignore[arg-type]

        me_inter = _make_interaction(user)
        await bot.handle_my_requests_command(me_inter)
        me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert me_embed.footer.text == "7d quota: 2/2 requests • 525.0 GB"

        status_inter = _make_interaction(user)
        await bot.handle_status_command(status_inter)
        status_embed: discord.Embed = status_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert status_embed.footer.text == "Your 7d quota: 2/2 requests • 525.0 GB"


async def test_max_gb_only_allows_many_requests_and_formats_footer_without_denominator(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=7, max_requests=-1, max_gb=50.0)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        for idx in range(1, 5):
            await db.create_request(
                user_id=201,
                username="alice",
                media_type="movie",
                title=f"Small Movie {idx}",
                external_id=idx,
                size_gb=10.0,
                status=RequestStatus.COMPLETED,
                created_at=now - timedelta(days=1),
            )

        # 4 requests (40.0 GB < 50.0 GB) -> allowed even if additional_gb pushes over 50.0 GB
        d_ok = await quotas.evaluate_request(user, additional_gb=15.0, now=now)
        assert d_ok.allowed is True
        assert d_ok.remaining_requests is None
        assert d_ok.remaining_gb == 10.0

        # Once usage reaches 50.0 GB (>= max_gb), further requests are blocked
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Fifth Movie",
            external_id=5,
            size_gb=10.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(hours=2),
        )
        d_over = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_over.allowed is False
        assert d_over.violation_type == "max_gb"
        assert d_over.remaining_gb == 0.0

        arr = SimpleNamespace(
            get_status_overview=AsyncMock(
                return_value=StatusOverview(incomplete=[], completed=[])
            ),
            check_duplicate=AsyncMock(
                return_value=DuplicateCheckResult(library_item=None, queue_item=None)
            ),
        )
        bot = ArrBot(cfg, db=db, arr=arr)  # type: ignore[arg-type]

        me_inter = _make_interaction(user)
        await bot.handle_my_requests_command(me_inter)
        me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert me_embed.footer.text == "7d quota: 5 requests • 50.0/50.0 GB"


async def test_both_limits_disabled_allows_all_and_formats_plain_totals(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=-1, max_requests=-1, max_gb=-1)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Movie",
            external_id=1,
            size_gb=250.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=100),
        )

        d_ok = await quotas.evaluate_request(user, additional_gb=500.0, now=now)
        assert d_ok.allowed is True
        assert d_ok.remaining_requests is None
        assert d_ok.remaining_gb is None

        arr = SimpleNamespace(
            get_status_overview=AsyncMock(
                return_value=StatusOverview(incomplete=[], completed=[])
            ),
            check_duplicate=AsyncMock(
                return_value=DuplicateCheckResult(library_item=None, queue_item=None)
            ),
        )
        bot = ArrBot(cfg, db=db, arr=arr)  # type: ignore[arg-type]

        me_inter = _make_interaction(user)
        await bot.handle_my_requests_command(me_inter)
        me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert me_embed.footer.text == "Quota: 1 requests • 250.0 GB"


async def test_weighted_requests_commands_format_fractional_quotas(
    tmp_path: Path,
) -> None:
    cfg = _make_config(
        tmp_path,
        window_days=7,
        max_requests=3,
        max_gb=50.0,
        weighted_requests=True,
    )
    async with Database(cfg.database.path) as db:
        now = datetime.now(UTC)
        # Shared movie between alice and bob -> 0.5 requests, 15.0 GB each
        for uid, name in ((201, "alice"), (202, "bob")):
            await db.create_request(
                user_id=uid,
                username=name,
                media_type="movie",
                title="Shared Movie",
                external_id=10,
                size_gb=30.0,
                status=RequestStatus.COMPLETED,
                created_at=now - timedelta(days=1),
            )
        # Solo movie for alice -> +1 request, +10.0 GB -> total 1.5 requests, 25.0 GB
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Solo Movie",
            external_id=11,
            size_gb=10.0,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(hours=2),
        )

        arr = SimpleNamespace(
            get_status_overview=AsyncMock(
                return_value=StatusOverview(incomplete=[], completed=[])
            ),
            check_duplicate=AsyncMock(
                return_value=DuplicateCheckResult(library_item=None, queue_item=None)
            ),
        )
        bot = ArrBot(cfg, db=db, arr=arr)  # type: ignore[arg-type]

        alice = _make_user(201, "alice")
        admin = _make_user(100, "admin_bob")

        status_inter = _make_interaction(alice)
        await bot.handle_status_command(status_inter)
        status_embed: discord.Embed = status_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert (
            status_embed.footer.text == "Your 7d quota: 1.5/3 requests • 25.0/50.0 GB"
        )

        me_inter = _make_interaction(alice)
        await bot.handle_my_requests_command(me_inter)
        me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert me_embed.footer.text == "7d quota: 1.5/3 requests • 25.0/50.0 GB"

        target_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(target_inter, target_user=alice)
        target_embed: discord.Embed = target_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert target_embed.fields[0].value == "1.5 requests, 25.0 GB over 7d"

        all_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(all_inter, all_time=False)
        all_embed: discord.Embed = all_inter.followup.send.await_args.kwargs["embed"]
        desc = all_embed.description or ""
        assert "<@201>: **1.5** requests, **25.0 GB**" in desc
        assert "<@202>: **0.5** requests, **15.0 GB**" in desc
