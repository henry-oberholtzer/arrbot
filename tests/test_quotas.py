"""Tests for rolling-window quota enforcement and user/admin request tracking."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from arrbot.arr_service import DuplicateCheckResult, StatusOverview
from arrbot.bot import ArrBot
from arrbot.config import parse_config
from arrbot.db import Database, RequestStatus
from arrbot.quotas import QuotaService


def _make_config(
    tmp_path: Path,
    *,
    window_days: int = 7,
    max_requests: int | None = 3,
    max_gb: float | None = 50.0,
):
    quotas: dict = {"window_days": window_days}
    if max_requests is not None:
        quotas["max_requests_per_window"] = max_requests
    if max_gb is not None:
        quotas["max_gb_per_window"] = max_gb

    return parse_config(
        {
            "discord": {
                "token": "discord-token",
                "admin_user_ids": [100],
                "admin_role_ids": [500],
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
            "quotas": quotas,
            "database": {"path": str(tmp_path / "quotas.db")},
        }
    )


def _make_user(user_id: int, name: str = "alice", role_ids: tuple[int, ...] = ()):
    return SimpleNamespace(
        id=user_id,
        name=name,
        roles=[SimpleNamespace(id=r) for r in role_ids],
    )


def _make_interaction(user) -> SimpleNamespace:
    response = SimpleNamespace()
    response._done = False

    async def _defer(*, ephemeral: bool = False):
        response._done = True

    async def _send_message(*args, **kwargs):
        response._done = True

    response.is_done = lambda: response._done
    response.defer = AsyncMock(side_effect=_defer)
    response.send_message = AsyncMock(side_effect=_send_message)
    return SimpleNamespace(
        user=user,
        response=response,
        followup=SimpleNamespace(send=AsyncMock()),
    )


async def test_quota_under_at_and_over_limits_and_float_precision(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=7, max_requests=3, max_gb=50.0)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

        # Empty state -> under limit
        d0 = await quotas.evaluate_request(user, additional_gb=19.9, now=now)
        assert d0.allowed is True
        assert d0.remaining_requests == 3
        assert d0.remaining_gb == 50.0

        # Add 19.9 GB; 19.9 + 30.1 = 50.0 exact boundary must be allowed
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Movie 1",
            external_id=1,
            size_gb=19.9,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=1),
        )
        d_exact_gb = await quotas.evaluate_request(user, additional_gb=30.1, now=now)
        assert d_exact_gb.allowed is True
        assert d_exact_gb.remaining_requests == 2
        assert d_exact_gb.remaining_gb == 30.1

        # Over GB limit by 0.1 GB
        d_over_gb = await quotas.evaluate_request(user, additional_gb=30.2, now=now)
        assert d_over_gb.allowed is False
        assert d_over_gb.violation_type == "max_gb"
        assert "Storage quota exceeded" in (d_over_gb.reason or "")

        # Bring user to exact 50.0 GB -> even 0 GB estimate should now be blocked
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Movie 2",
            external_id=2,
            size_gb=30.1,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(hours=2),
        )
        d_at_gb_cap = await quotas.evaluate_request(user, additional_gb=0.0, now=now)
        assert d_at_gb_cap.allowed is False
        assert d_at_gb_cap.remaining_gb == 0.0


async def test_quota_request_count_boundary_window_expiration_and_admin_bypass(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=7, max_requests=2, max_gb=None)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201)
        admin = _make_user(100)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

        # Two requests: one expired (8 days ago), one inside window (2 days ago)
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Expired",
            external_id=1,
            size_gb=10.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=8),
        )
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Recent 1",
            external_id=2,
            size_gb=10.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=2),
        )

        # 1/2 inside window -> adding 2nd is allowed
        d_at_boundary = await quotas.evaluate_request(user, now=now)
        assert d_at_boundary.allowed is True
        assert d_at_boundary.remaining_requests == 1

        # Add 2nd inside window -> now 2/2, 3rd must be rejected
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Recent 2",
            external_id=3,
            size_gb=10.0,
            status=RequestStatus.PENDING_APPROVAL,
            created_at=now - timedelta(hours=5),
        )
        d_over = await quotas.evaluate_request(user, now=now)
        assert d_over.allowed is False
        assert d_over.violation_type == "max_requests"
        assert "Request limit reached: 2/2" in (d_over.reason or "")

        # Window advances 6 days -> Recent 1 (now 8 days old) expires, leaving 1/2
        later = now + timedelta(days=6)
        d_after_expiry = await quotas.evaluate_request(user, now=later)
        assert d_after_expiry.allowed is True
        assert d_after_expiry.remaining_requests == 1

        # Admin always bypasses quota
        await db.create_request(
            user_id=100,
            username="admin",
            media_type="movie",
            title="A1",
            external_id=10,
            status=RequestStatus.COMPLETED,
            created_at=now,
        )
        await db.create_request(
            user_id=100,
            username="admin",
            media_type="movie",
            title="A2",
            external_id=11,
            status=RequestStatus.COMPLETED,
            created_at=now,
        )
        d_admin = await quotas.evaluate_request(admin, now=now)
        assert d_admin.allowed is True
        assert d_admin.bypassed is True

        with pytest.raises(ValueError, match="negative"):
            await quotas.evaluate_request(user, additional_gb=-1.0)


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
        now = datetime.now(timezone.utc)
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
        assert "Unknown status" in bad_inter.response.send_message.await_args.kwargs["content"]

        # Non-admin blocked from inspecting all users
        denied_inter = _make_interaction(alice)
        await bot.handle_admin_user_requests_command(denied_inter)
        assert "Only designated admins" in denied_inter.response.send_message.await_args.kwargs["content"]

        # Admin inspects rolling window totals (only alice inside 7d)
        admin = _make_user(100, "admin_bob")
        window_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(window_inter, all_time=False)
        window_embed: discord.Embed = window_inter.followup.send.await_args.kwargs["embed"]
        assert "201" in (window_embed.description or "")
        assert "202" not in (window_embed.description or "")

        # Admin inspects all-time totals (both alice and bob)
        all_time_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(all_time_inter, all_time=True)
        all_embed: discord.Embed = all_time_inter.followup.send.await_args.kwargs["embed"]
        assert "201" in (all_embed.description or "")
        assert "202" in (all_embed.description or "")

        # Admin inspects specific user
        target_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(target_inter, target_user=alice)
        target_embed: discord.Embed = target_inter.followup.send.await_args.kwargs["embed"]
        assert "2 request(s), 32.0 GB" in (target_embed.fields[0].value or "")
        assert "Inception" in (target_embed.fields[1].value or "")
    finally:
        await db.close()


async def test_pending_deletion_and_retained_do_not_count_toward_quota(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=7, max_requests=1, max_gb=50.0)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201)
        now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

        req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Nominated Film",
            external_id=10,
            size_gb=25.0,
            status=RequestStatus.PENDING_DELETION,
            created_at=now - timedelta(days=1),
        )
        assert await quotas.get_oldest_counted_request(201, now=now) is None
        d1 = await quotas.evaluate_request(user, additional_gb=25.0, now=now)
        assert d1.allowed is True
        assert d1.remaining_requests == 1

        await db.update_request_status(req.id, RequestStatus.RETAINED)
        d2 = await quotas.evaluate_request(user, additional_gb=25.0, now=now)
        assert d2.allowed is True
        assert d2.remaining_requests == 1
