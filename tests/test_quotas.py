"""Tests for rolling-window quota enforcement and user/admin request tracking."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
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
        quotas["max_requests"] = max_requests
    if max_gb is not None:
        quotas["max_gb"] = max_gb

    return parse_config(
        {
            "discord": {
                "token": "discord-token",
                "application_id": 1234567890,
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
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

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
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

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

        # Pending/approved requests do not count toward quota yet
        pending_req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Pending Show",
            external_id=4,
            size_gb=10.0,
            status=RequestStatus.PENDING_APPROVAL,
            created_at=now - timedelta(hours=6),
        )
        d_with_pending = await quotas.evaluate_request(user, now=now)
        assert d_with_pending.allowed is True
        assert d_with_pending.remaining_requests == 1

        # Add 2nd counted (downloading) inside window -> now 2/2, 3rd must be rejected
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Recent 2",
            external_id=3,
            size_gb=10.0,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(hours=5),
        )
        d_over = await quotas.evaluate_request(user, now=now)
        assert d_over.allowed is False
        assert d_over.violation_type == "max_requests"
        assert "Request limit reached: 2/2" in (d_over.reason or "")
        await db.update_request_status(pending_req.id, RequestStatus.CANCELLED)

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
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        # Pending, approved, and pending-approval requests do not count until downloading/completed
        for idx, st in enumerate(
            (
                RequestStatus.PENDING_APPROVAL,
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
            ),
            start=11,
        ):
            r = await db.create_request(
                user_id=201,
                username="alice",
                media_type="movie",
                title=f"Not Yet Downloading {idx}",
                external_id=idx,
                size_gb=25.0,
                status=st,
                created_at=now - timedelta(days=1),
            )
            assert await quotas.get_oldest_counted_request(201, now=now) is None
            d_pending = await quotas.evaluate_request(user, additional_gb=25.0, now=now)
            assert d_pending.allowed is True
            assert d_pending.remaining_requests == 1
            assert d_pending.remaining_gb == 50.0
            await db.update_request_status(r.id, RequestStatus.CANCELLED)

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


async def test_window_disabled_counts_all_linked_requests_until_unlinked(
    tmp_path: Path,
) -> None:
    cfg = _make_config(tmp_path, window_days=-1, max_requests=2, max_gb=50.0)
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201, "alice")
        admin = _make_user(100, "admin_bob")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        # Very old linked requests (180 and 90 days ago) still count when window_days == -1
        old_req = await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Ancient Movie",
            external_id=1,
            size_gb=30.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=180),
        )
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="tv",
            title="Older Series",
            external_id=2,
            size_gb=15.0,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(days=90),
        )
        # Unlinked / non-quota request from 1 day ago is excluded
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Deleted Movie",
            external_id=3,
            size_gb=40.0,
            status=RequestStatus.DELETED,
            created_at=now - timedelta(days=1),
        )

        # At 2/2 requests -> blocked without "-1 days" text
        d_req = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_req.allowed is False
        assert d_req.violation_type == "max_requests"
        assert d_req.reason == "Request limit reached: 2/2 active requests."

        oldest = await quotas.get_oldest_counted_request(201, now=now)
        assert oldest == old_req

        # Unlink the oldest request (e.g. nominated for deletion / retained) -> frees count & GB
        await db.update_request_status(old_req.id, RequestStatus.PENDING_DELETION)

        # Now 1/2 requests, 15.0 GB used; requesting 40.0 GB hits max_gb without "-1 days" text
        d_gb = await quotas.evaluate_request(user, additional_gb=40.0, now=now)
        assert d_gb.allowed is False
        assert d_gb.violation_type == "max_gb"
        assert (
            d_gb.reason
            == "Storage quota exceeded: 15.0 GB used + 40.0 GB > 50.0 GB limit."
        )

        # Under both limits -> allowed
        d_ok = await quotas.evaluate_request(user, additional_gb=10.0, now=now)
        assert d_ok.allowed is True
        assert d_ok.remaining_requests == 1
        assert d_ok.remaining_gb == 35.0

        # Verify bot commands format quota without "-1d" or "Last -1 Days"
        arr = SimpleNamespace(
            get_status_overview=AsyncMock(
                return_value=StatusOverview(incomplete=[], completed=[])
            ),
            check_duplicate=AsyncMock(
                return_value=DuplicateCheckResult(library_item=None, queue_item=None)
            ),
        )
        bot = ArrBot(cfg, db=db, arr=arr)

        me_inter = _make_interaction(user)
        await bot.handle_my_requests_command(me_inter)
        me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert me_embed.footer.text == "Quota: 1/2 requests • 15.0/50.0 GB"
        assert "Deleted Movie" not in (me_embed.fields[0].value or "")
        assert "Older Series" in (me_embed.fields[0].value or "")

        status_inter = _make_interaction(user)
        await bot.handle_status_command(status_inter)
        status_embed: discord.Embed = status_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert status_embed.footer.text == "Your Quota: 1/2 requests • 15.0/50.0 GB"

        target_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(target_inter, target_user=user)
        target_embed: discord.Embed = target_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert target_embed.fields[0].name == "Active Quota Usage"
        assert target_embed.fields[0].value == "1 request(s), 15.0 GB"

        all_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(all_inter, all_time=False)
        all_embed: discord.Embed = all_inter.followup.send.await_args.kwargs["embed"]
        assert all_embed.title == "User Request Totals (All Time)"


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

        # 4 requests (40.0 GB) -> allowed for another 10.0 GB, blocked for 11.0 GB
        d_ok = await quotas.evaluate_request(user, additional_gb=10.0, now=now)
        assert d_ok.allowed is True
        assert d_ok.remaining_requests is None
        assert d_ok.remaining_gb == 10.0

        d_over = await quotas.evaluate_request(user, additional_gb=11.0, now=now)
        assert d_over.allowed is False
        assert d_over.violation_type == "max_gb"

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
        assert me_embed.footer.text == "7d quota: 4 requests • 40.0/50.0 GB"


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
