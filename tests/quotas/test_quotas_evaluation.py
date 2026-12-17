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
from arrbot.db import Database, RequestStatus
from arrbot.quotas import QuotaService

from .helpers import _make_config, _make_interaction, _make_user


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

        # Add 19.9 GB; below 50.0 GB allows even a large next request (pushes over limit)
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
        d_below_gb = await quotas.evaluate_request(user, additional_gb=40.0, now=now)
        assert d_below_gb.allowed is True
        assert d_below_gb.remaining_requests == 2
        assert d_below_gb.remaining_gb == 30.1

        # Bring user to exact 50.0 GB -> now blocked until usage drops below 50.0 GB
        movie2 = await db.create_request(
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
        assert d_at_gb_cap.violation_type == "max_gb"
        assert d_at_gb_cap.remaining_gb == 0.0
        assert "Storage quota exceeded" in (d_at_gb_cap.reason or "")
        assert "below the limit" in (d_at_gb_cap.reason or "")

        # Deleting Movie 2 brings usage to 19.9 GB (< 50.0) -> allowed again
        await db.update_request_status(
            movie2.id, RequestStatus.DELETED, updated_at=now + timedelta(minutes=1)
        )
        d_after_delete = await quotas.evaluate_request(
            user, additional_gb=40.0, now=now
        )
        assert d_after_delete.allowed is True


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
        assert "remove a request with `/remove` before submitting" in (
            d_over.reason or ""
        )
        await db.update_request_status(pending_req.id, RequestStatus.CANCELLED)

        # Cancelling an incomplete request does NOT bypass max_requests
        d_after_cancel = await quotas.evaluate_request(user, now=now)
        assert d_after_cancel.allowed is False
        assert d_after_cancel.violation_type == "max_requests"

        # Deleting a request (even an expired one outside the 7d window) after the last active request allows 1 new request
        expired_reqs = await db.list_requests(
            user_id=201, status=RequestStatus.COMPLETED
        )
        expired_req = next(r for r in expired_reqs if r.title == "Expired")
        await db.update_request_status(
            expired_req.id,
            RequestStatus.DELETED,
            updated_at=now - timedelta(hours=1),
        )
        d_after_delete = await quotas.evaluate_request(user, now=now)
        assert d_after_delete.allowed is True

        # Submitting a new pending request consumes the deletion credit
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="New Pending",
            external_id=5,
            size_gb=10.0,
            status=RequestStatus.PENDING,
            created_at=now,
        )
        d_blocked_again = await quotas.evaluate_request(user, now=now)
        assert d_blocked_again.allowed is False
        assert d_blocked_again.violation_type == "max_requests"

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


async def test_pending_deletion_and_deleted_do_not_count_toward_quota(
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
        d1 = await quotas.evaluate_request(user, additional_gb=25.0, now=now)
        assert d1.allowed is True
        assert d1.remaining_requests == 1

        await db.update_request_status(req.id, RequestStatus.DELETED)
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
        # Unlinked / non-quota request deleted BEFORE the latest active request is excluded
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Deleted Movie",
            external_id=3,
            size_gb=40.0,
            status=RequestStatus.DELETED,
            created_at=now - timedelta(days=120),
        )

        # At 2/2 requests -> blocked without "-1 days" text
        d_req = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_req.allowed is False
        assert d_req.violation_type == "max_requests"
        assert (
            d_req.reason
            == "Request limit reached: 2/2 active requests. You need to remove a request with `/remove` before submitting a new one."
        )

        # Unlink the oldest request (e.g. nominated for deletion) -> frees count & GB
        await db.update_request_status(old_req.id, RequestStatus.PENDING_DELETION)

        # Now 1/2 requests, 15.0 GB used (< 50.0 GB) -> allowed even with large estimate
        d_ok = await quotas.evaluate_request(user, additional_gb=40.0, now=now)
        assert d_ok.allowed is True
        assert d_ok.remaining_requests == 1
        assert d_ok.remaining_gb == 35.0

        # If usage is pushed over max_gb (e.g. 55.0 >= 50.0), further requests are blocked even if a deletion occurred
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Huge Film",
            external_id=4,
            size_gb=40.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(minutes=30),
        )
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Small Deleted",
            external_id=5,
            size_gb=5.0,
            status=RequestStatus.DELETED,
            created_at=now - timedelta(minutes=10),
        )
        d_gb = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_gb.allowed is False
        assert d_gb.violation_type == "max_gb"
        assert (
            d_gb.reason
            == "Storage quota exceeded: 55.0 GB used (limit: 50.0 GB). Remove items with `/remove` until you are below the limit."
        )

        # Deleting the 40 GB film drops usage to 15.0 GB (< 50.0) -> allowed again
        huge_req = next(
            r for r in await db.list_requests(user_id=201) if r.title == "Huge Film"
        )
        await db.update_request_status(huge_req.id, RequestStatus.DELETED)
        d_ok_again = await quotas.evaluate_request(user, additional_gb=10.0, now=now)
        assert d_ok_again.allowed is True
        assert d_ok_again.remaining_requests == 1
        assert d_ok_again.remaining_gb == 35.0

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
        await bot.handle_library_command(me_inter)
        me_embed: discord.Embed = me_inter.followup.send.await_args.kwargs["embed"]
        assert me_embed.footer.text == "Quota: 1/2 requests • 15.0/50.0 GB"
        assert "Deleted Movie" not in (me_embed.description or "")
        assert "Older Series" in (me_embed.description or "")

        target_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(target_inter, target_user=user)
        target_embed: discord.Embed = target_inter.followup.send.await_args.kwargs[
            "embed"
        ]
        assert "**Active Quota Usage:** 1 request, 15.0 GB" in (
            target_embed.description or ""
        )

        all_inter = _make_interaction(admin)
        await bot.handle_admin_user_requests_command(all_inter, all_time=False)
        all_embed: discord.Embed = all_inter.followup.send.await_args.kwargs["embed"]
        assert all_embed.title == "User Request Totals (All Time)"


async def test_weighted_requests_count_and_gb_evaluation_and_season_isolation(
    tmp_path: Path,
) -> None:
    cfg = _make_config(
        tmp_path,
        window_days=7,
        max_requests=1,
        max_gb=30.0,
        weighted_requests=True,
    )
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        alice = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        # Movie 1 shared between alice and bob (40 GB / 2 = 20 GB, 1 / 2 = 0.5 requests)
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Shared Movie",
            external_id=10,
            size_gb=40.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=1),
        )
        bob_req = await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Shared Movie",
            external_id=10,
            size_gb=40.0,
            status=RequestStatus.DOWNLOADING,
            created_at=now - timedelta(hours=4),
        )

        # Movie 2 already requested by bob -> incoming weight for alice is 0.5 (0.5 + 0.5 <= 1)
        await db.create_request(
            user_id=202,
            username="bob",
            media_type="movie",
            title="Bob Movie",
            external_id=20,
            size_gb=10.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(hours=3),
        )
        d_shared = await quotas.evaluate_request(
            alice,
            additional_gb=10.0,
            media_type="movie",
            external_id=20,
            now=now,
        )
        assert d_shared.allowed is True
        assert d_shared.remaining_requests == pytest.approx(0.5)
        assert d_shared.remaining_gb == pytest.approx(10.0)

        # Solo Movie 3 -> incoming weight is 1.0 (0.5 + 1.0 > 1) -> blocked
        d_solo = await quotas.evaluate_request(
            alice,
            additional_gb=5.0,
            media_type="movie",
            external_id=30,
            now=now,
        )
        assert d_solo.allowed is False
        assert d_solo.violation_type == "max_requests"
        assert "Request limit reached: 0.5/1" in (d_solo.reason or "")
        assert "adding 1 would exceed the limit" in (d_solo.reason or "")

        # TV Show Season 1 has bob; requesting Season 2 is a distinct item -> weight 1.0 -> blocked
        await db.create_request(
            user_id=202,
            username="bob",
            media_type="tv",
            title="Show",
            external_id=40,
            size_gb=10.0,
            status=RequestStatus.COMPLETED,
            season_mode="season",
            season_number=1,
            created_at=now - timedelta(hours=2),
        )
        d_s2 = await quotas.evaluate_request(
            alice,
            media_type="tv",
            external_id=40,
            season_mode="season",
            season_number=2,
            now=now,
        )
        assert d_s2.allowed is False
        assert d_s2.violation_type == "max_requests"

        # Requesting Season 1 where bob already exists -> weight 0.5 -> allowed
        d_s1 = await quotas.evaluate_request(
            alice,
            media_type="tv",
            external_id=40,
            season_mode="season",
            season_number=1,
            now=now,
        )
        assert d_s1.allowed is True

        # If bob deletes his Shared Movie request, alice's share rises to 1.0 req and 40.0 GB (>= 30.0 GB)
        await db.update_request_status(bob_req.id, RequestStatus.DELETED)
        d_gb = await quotas.evaluate_request(
            alice,
            media_type="movie",
            external_id=20,
            now=now,
        )
        assert d_gb.allowed is False
        assert d_gb.violation_type == "max_gb"
        assert "40.0 GB used (limit: 30.0 GB" in (d_gb.reason or "")


async def test_weighted_requests_float_rounding_safety_and_disabled_mode(
    tmp_path: Path,
) -> None:
    cfg = _make_config(
        tmp_path,
        window_days=7,
        max_requests=1,
        max_gb=None,
        weighted_requests=True,
    )
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        alice = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

        # Two items each shared with 2 other users (bob, charlie) -> alice has 2/3
        for ext_id in (1, 2):
            for uid, name in ((201, "alice"), (202, "bob"), (203, "charlie")):
                await db.create_request(
                    user_id=uid,
                    username=name,
                    media_type="movie",
                    title=f"Movie {ext_id}",
                    external_id=ext_id,
                    size_gb=15.0,
                    status=RequestStatus.COMPLETED,
                    created_at=now - timedelta(hours=1),
                )

        # Third item also shared with bob & charlie -> 2/3 + 1/3 = 1.0 <= 1 -> allowed
        for uid, name in ((202, "bob"), (203, "charlie")):
            await db.create_request(
                user_id=uid,
                username=name,
                media_type="movie",
                title="Movie 3",
                external_id=3,
                size_gb=15.0,
                status=RequestStatus.COMPLETED,
                created_at=now - timedelta(hours=1),
            )
        d_third = await quotas.evaluate_request(
            alice, media_type="movie", external_id=3, now=now
        )
        assert d_third.allowed is True
        assert d_third.remaining_requests == pytest.approx(0.33)

        # Add alice's 3rd shared item -> 1.0/1.0 -> 4th shared item (1/3) is blocked
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Movie 3",
            external_id=3,
            size_gb=15.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(minutes=30),
        )
        for uid, name in ((202, "bob"), (203, "charlie")):
            await db.create_request(
                user_id=uid,
                username=name,
                media_type="movie",
                title="Movie 4",
                external_id=4,
                size_gb=15.0,
                status=RequestStatus.COMPLETED,
                created_at=now - timedelta(minutes=30),
            )
        d_fourth = await quotas.evaluate_request(
            alice, media_type="movie", external_id=4, now=now
        )
        assert d_fourth.allowed is False
        assert d_fourth.violation_type == "max_requests"
        assert "Request limit reached: 1/1" in (d_fourth.reason or "")

    # With weighted_requests=False on the same DB, alice's 3 requests count as 3/1
    unweighted_cfg = _make_config(
        tmp_path,
        window_days=7,
        max_requests=1,
        max_gb=None,
        weighted_requests=False,
    )
    async with Database(unweighted_cfg.database.path) as db:
        unweighted_quotas = QuotaService(config=unweighted_cfg, db=db)
        d_unweighted = await unweighted_quotas.evaluate_request(
            alice, media_type="movie", external_id=4, now=now
        )
        assert d_unweighted.allowed is False
        assert d_unweighted.usage.request_count == 3
        assert d_unweighted.usage.total_gb == pytest.approx(45.0)


async def test_quota_rejection_uses_configured_remove_command_name(
    tmp_path: Path,
) -> None:
    from arrbot.config import parse_config

    cfg = parse_config(
        {
            "discord": {"token": "tok", "application_id": 1234567890},
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
            },
            "quotas": {"window_days": 7, "max_requests": 1, "max_gb": 10.0},
            "database": {"path": str(tmp_path / "custom_remove.db")},
            "text": {"commands": {"remove": "quitar"}},
        }
    )
    async with Database(cfg.database.path) as db:
        quotas = QuotaService(config=cfg, db=db)
        user = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="Big Film",
            external_id=10,
            size_gb=12.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(minutes=10),
        )
        d_gb = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_gb.allowed is False
        assert "`/quitar`" in (d_gb.reason or "")

    cfg_count = parse_config(
        {
            "discord": {"token": "tok", "application_id": 1234567890},
            "radarr": {
                "url": "http://radarr.local:7878",
                "api_key": "r-key",
                "root_folder": "/movies",
            },
            "quotas": {"window_days": 7, "max_requests": 1},
            "database": {"path": str(tmp_path / "custom_remove_count.db")},
            "text": {"commands": {"remove": "quitar"}},
        }
    )
    async with Database(cfg_count.database.path) as db:
        quotas = QuotaService(config=cfg_count, db=db)
        user = _make_user(201, "alice")
        now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title="One Film",
            external_id=11,
            size_gb=4.0,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(minutes=10),
        )
        d_count = await quotas.evaluate_request(user, additional_gb=1.0, now=now)
        assert d_count.allowed is False
        assert "`/quitar`" in (d_count.reason or "")
