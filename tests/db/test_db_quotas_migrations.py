"""Async tests for SQLite schema initialization, CRUD, approvals, and quota queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from arrbot.db import (
    Database,
    RequestStatus,
)


async def test_rolling_window_quota_and_user_counts(db: Database) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    # Inside 7-day window (counts toward quota)
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Inside Recent",
        external_id=1,
        size_gb=15.5,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=2),
    )
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Inside Downloading",
        external_id=2,
        size_gb=10.0,
        status=RequestStatus.DOWNLOADING,
        created_at=now - timedelta(days=7),  # Exact boundary: included
    )

    # Outside 7-day window (excluded from 7-day quota, included in all-time)
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Too Old",
        external_id=3,
        size_gb=50.0,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=7, seconds=1),
    )

    # Excluded statuses inside window (never count toward quota, including pending/approved)
    for idx, excluded_status in enumerate(
        (
            RequestStatus.REJECTED,
            RequestStatus.CANCELLED,
            RequestStatus.FAILED,
            RequestStatus.DELETED,
            RequestStatus.PENDING_APPROVAL,
            RequestStatus.APPROVED,
            RequestStatus.PENDING,
        ),
        start=4,
    ):
        await db.create_request(
            user_id=10,
            username="alice",
            media_type="movie",
            title=f"Excluded {idx}",
            external_id=idx,
            size_gb=40.0,
            status=excluded_status,
            created_at=now - timedelta(hours=1),
        )

    # Another user inside window
    await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Bob Movie",
        external_id=99,
        size_gb=30.0,
        status=RequestStatus.DOWNLOADING,
        created_at=now - timedelta(days=1),
    )

    alice_window = await db.get_user_quota_usage(10, window_days=7, now=now)
    assert alice_window.user_id == 10
    assert alice_window.request_count == 2
    assert alice_window.total_gb == pytest.approx(25.5)
    assert alice_window.window_days == 7

    empty_user = await db.get_user_quota_usage(999, window_days=7, now=now)
    assert empty_user.request_count == 0
    assert empty_user.total_gb == 0.0

    window_counts = await db.get_all_user_request_counts(window_days=7, now=now)
    assert [(u.user_id, u.request_count, u.total_gb) for u in window_counts] == [
        (10, 2, pytest.approx(25.5)),
        (20, 1, pytest.approx(30.0)),
    ]

    all_time_counts = await db.get_all_user_request_counts()
    assert [(u.user_id, u.request_count, u.total_gb) for u in all_time_counts] == [
        (10, 3, pytest.approx(75.5)),
        (20, 1, pytest.approx(30.0)),
    ]

    # window_days=-1 disables the rolling time cutoff just like None
    alice_disabled = await db.get_user_quota_usage(10, window_days=-1, now=now)
    assert alice_disabled.request_count == 3
    assert alice_disabled.total_gb == pytest.approx(75.5)
    assert alice_disabled.window_days is None

    disabled_counts = await db.get_all_user_request_counts(window_days=-1, now=now)
    assert [
        (u.user_id, u.request_count, u.total_gb, u.window_days) for u in disabled_counts
    ] == [
        (10, 3, pytest.approx(75.5), None),
        (20, 1, pytest.approx(30.0), None),
    ]


async def test_poster_url_persistence_and_legacy_schema_migration(
    tmp_path: Path,
) -> None:
    import aiosqlite

    legacy_db_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(legacy_db_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE media_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                media_type TEXT NOT NULL CHECK (media_type IN ('movie', 'tv')),
                title TEXT NOT NULL,
                external_id INTEGER NOT NULL,
                arr_id INTEGER,
                size_gb REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO media_requests (
                user_id, username, media_type, title, external_id,
                arr_id, size_gb, status, created_at, updated_at
            ) VALUES (
                1, 'alice', 'movie', 'Legacy Movie', 999,
                5, 8.0, 'downloading', '2026-12-01T12:00:00.000000Z', '2026-12-01T12:00:00.000000Z'
            );
            """
        )
        await conn.commit()

    async with Database(legacy_db_path) as migrated_db:
        legacy_req = await migrated_db.get_request(1)
        assert legacy_req is not None
        assert legacy_req.title == "Legacy Movie"
        assert legacy_req.poster_url is None

        created = await migrated_db.create_request(
            user_id=2,
            username="bob",
            media_type="movie",
            title="Inception",
            external_id=27205,
            status=RequestStatus.PENDING,
            poster_url="https://img/inception.jpg",
        )
        assert created.poster_url == "https://img/inception.jpg"
        fetched = await migrated_db.get_request(created.id)
        assert fetched is not None
        assert fetched.poster_url == "https://img/inception.jpg"


async def test_legacy_database_migrates_season_columns(tmp_path: Path) -> None:
    import aiosqlite

    db_path = tmp_path / "legacy.db"
    async with aiosqlite.connect(db_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE media_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                media_type TEXT NOT NULL,
                title TEXT NOT NULL,
                external_id INTEGER NOT NULL,
                arr_id INTEGER,
                size_gb REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE pending_approvals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                action_type TEXT NOT NULL,
                status TEXT NOT NULL,
                requester_id INTEGER NOT NULL,
                requester_name TEXT NOT NULL,
                media_type TEXT NOT NULL,
                title TEXT NOT NULL,
                external_id INTEGER NOT NULL,
                arr_id INTEGER,
                size_gb REAL NOT NULL DEFAULT 0.0,
                request_id INTEGER,
                message_id INTEGER,
                channel_id INTEGER,
                decided_by INTEGER,
                decided_at TEXT,
                created_at TEXT NOT NULL
            );
            INSERT INTO media_requests (
                user_id, username, media_type, title, external_id,
                arr_id, size_gb, status, created_at, updated_at
            ) VALUES (1, 'alice', 'movie', 'Dune', 438631, 9, 10.0, 'completed', '2026-12-01T12:00:00.000000Z', '2026-12-01T12:00:00.000000Z');
            """
        )
        await conn.commit()

    async with Database(db_path) as migrated:
        legacy_row = await migrated.get_request(1)
        assert legacy_row is not None
        assert legacy_row.title == "Dune"
        assert legacy_row.poster_url is None
        assert legacy_row.season_number is None
        assert legacy_row.season_mode is None
        assert legacy_row.first_episode_notified is False
        assert legacy_row.baseline_season_number is None
        assert legacy_row.tracked_season_number is None
        assert legacy_row.deleted_at is None


async def test_has_deleted_request_since_last_request_and_deleted_at_tracking(
    tmp_path: Path,
) -> None:
    import aiosqlite

    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)
    db_path = tmp_path / "deletions.db"
    async with Database(db_path) as db:
        # No active requests -> True
        assert await db.has_deleted_request_since_last_request(10) is True

        req1 = await db.create_request(
            user_id=10,
            username="alice",
            media_type="movie",
            title="Movie 1",
            external_id=1,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=3),
        )
        req2 = await db.create_request(
            user_id=10,
            username="alice",
            media_type="movie",
            title="Movie 2",
            external_id=2,
            status=RequestStatus.COMPLETED,
            created_at=now - timedelta(days=1),
        )
        assert await db.has_deleted_request_since_last_request(10) is False

        # Cancelling, rejecting, or failing a request does NOT count as deleting
        for idx, non_del in enumerate(
            (RequestStatus.CANCELLED, RequestStatus.REJECTED, RequestStatus.FAILED),
            start=10,
        ):
            r = await db.create_request(
                user_id=10,
                username="alice",
                media_type="movie",
                title=f"Ignored {idx}",
                external_id=idx,
                status=RequestStatus.PENDING_APPROVAL,
                created_at=now - timedelta(hours=12),
            )
            await db.update_request_status(
                r.id, non_del, updated_at=now - timedelta(hours=1)
            )
        assert await db.has_deleted_request_since_last_request(10) is False

        # Nominating for deletion (PENDING_DELETION) after last active request counts
        await db.update_request_status(
            req1.id, RequestStatus.PENDING_DELETION, updated_at=now
        )
        assert await db.has_deleted_request_since_last_request(10) is True

        # Transferring ownership (e.g. denied deletion) assigns to new owner, clears deleted_at, and removes deletion credit from old user
        transferred = await db.transfer_request_ownership(
            req1.id,
            new_user_id=99,
            new_username="admin_bob",
            updated_at=now + timedelta(minutes=5),
        )
        assert transferred is not None
        assert transferred.user_id == 99
        assert transferred.username == "admin_bob"
        assert transferred.status == RequestStatus.COMPLETED
        assert transferred.deleted_at is None
        assert await db.has_deleted_request_since_last_request(10) is False

        # Re-create/assign req1 back to user 10 to test re-nomination flow
        await db.transfer_request_ownership(
            req1.id,
            new_user_id=10,
            new_username="alice",
            updated_at=now + timedelta(minutes=6),
        )

        # Re-nominate req1 at T+10m, submit req3 at T+20m -> req3 consumes credit
        t_nom = now + timedelta(minutes=10)
        await db.update_request_status(
            req1.id, RequestStatus.PENDING_DELETION, updated_at=t_nom
        )
        assert await db.has_deleted_request_since_last_request(10) is True

        req3 = await db.create_request(
            user_id=10,
            username="alice",
            media_type="movie",
            title="Movie 3",
            external_id=3,
            status=RequestStatus.PENDING,
            created_at=now + timedelta(minutes=20),
        )
        assert await db.has_deleted_request_since_last_request(10) is False

        # Admin approving req1 at T+30m preserves original deleted_at (no double credit)
        await db.update_request_status(
            req1.id, RequestStatus.DELETED, updated_at=now + timedelta(minutes=30)
        )
        approved_req1 = await db.get_request(req1.id)
        assert approved_req1 is not None
        assert approved_req1.deleted_at == t_nom
        assert await db.has_deleted_request_since_last_request(10) is False

        # Immediate deletion of req2 at T+40m grants credit; cancelling req4 does not consume it
        await db.update_request_status(
            req2.id, RequestStatus.DELETED, updated_at=now + timedelta(minutes=40)
        )
        assert await db.has_deleted_request_since_last_request(10) is True

        req4 = await db.create_request(
            user_id=10,
            username="alice",
            media_type="movie",
            title="Movie 4",
            external_id=4,
            status=RequestStatus.PENDING_APPROVAL,
            created_at=now + timedelta(minutes=50),
        )
        assert await db.has_deleted_request_since_last_request(10) is False
        await db.update_request_status(
            req4.id, RequestStatus.CANCELLED, updated_at=now + timedelta(minutes=55)
        )
        assert await db.has_deleted_request_since_last_request(10) is True
        assert req3.id != req4.id

    # Legacy DB row with status='deleted' and NULL deleted_at falls back to updated_at
    legacy_path = tmp_path / "legacy_deleted_fallback.db"
    async with aiosqlite.connect(legacy_path) as conn:
        await conn.executescript(
            """
            CREATE TABLE media_requests (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                username TEXT NOT NULL,
                media_type TEXT NOT NULL,
                title TEXT NOT NULL,
                external_id INTEGER NOT NULL,
                arr_id INTEGER,
                size_gb REAL NOT NULL DEFAULT 0.0,
                status TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            INSERT INTO media_requests (
                user_id, username, media_type, title, external_id,
                arr_id, size_gb, status, created_at, updated_at
            ) VALUES
            (20, 'bob', 'movie', 'Active', 1, 1, 5.0, 'completed', '2026-12-01T12:00:00.000000Z', '2026-12-01T12:00:00.000000Z'),
            (20, 'bob', 'movie', 'Legacy Deleted', 2, 2, 5.0, 'deleted', '2026-11-01T12:00:00.000000Z', '2026-12-02T12:00:00.000000Z'),
            (20, 'bob', 'movie', 'Legacy Retained', 3, 3, 5.0, 'retained', '2026-10-01T12:00:00.000000Z', '2026-12-01T13:00:00.000000Z');
            """
        )
        await conn.commit()

    async with Database(legacy_path) as migrated:
        assert await migrated.has_deleted_request_since_last_request(20) is True
        all_bob = await migrated.list_requests(user_id=20)
        retained_migrated = next(r for r in all_bob if r.title == "Legacy Retained")
        assert retained_migrated.status == RequestStatus.DELETED
        assert retained_migrated.deleted_at == datetime(2026, 12, 1, 13, 0, tzinfo=UTC)


async def test_weighted_quota_queries_and_item_distinct_users(db: Database) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    # Shared movie across 2 counted users (alice out-of-window, bob in-window) + 1 pending (excluded)
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Shared Film",
        external_id=100,
        size_gb=30.0,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=10),
    )
    await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Shared Film",
        external_id=100,
        size_gb=30.0,
        status=RequestStatus.DOWNLOADING,
        created_at=now - timedelta(days=1),
    )
    await db.create_request(
        user_id=30,
        username="charlie",
        media_type="movie",
        title="Shared Film",
        external_id=100,
        size_gb=30.0,
        status=RequestStatus.PENDING_APPROVAL,
        created_at=now - timedelta(hours=1),
    )

    # Solo movie for alice in window
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Solo Film",
        external_id=101,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=2),
    )

    # TV seasons are distinct items: alice+bob+charlie on S1 (1/3), bob only on S2 (1)
    for uid, name in ((10, "alice"), (20, "bob"), (30, "charlie")):
        await db.create_request(
            user_id=uid,
            username=name,
            media_type="tv",
            title="Show",
            external_id=200,
            size_gb=18.0,
            status=RequestStatus.COMPLETED,
            season_mode="season",
            season_number=1,
            created_at=now - timedelta(days=2),
        )
    bob_s2 = await db.create_request(
        user_id=20,
        username="bob",
        media_type="tv",
        title="Show",
        external_id=200,
        size_gb=24.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=2,
        created_at=now - timedelta(days=1),
    )

    assert (
        await db.get_item_distinct_user_count(media_type="movie", external_id=100) == 2
    )
    assert (
        await db.get_item_distinct_user_count(
            media_type="movie", external_id=100, exclude_user_id=20
        )
        == 1
    )
    assert (
        await db.get_item_distinct_user_count(
            media_type="tv", external_id=200, season_mode="season", season_number=1
        )
        == 3
    )
    assert (
        await db.get_item_distinct_user_count(
            media_type="tv", external_id=200, season_mode="season", season_number=2
        )
        == 1
    )

    # Windowed weighted usage: alice gets Solo (1) + Show S1 (1/3); Shared Film is outside 7d
    # Bob gets Shared Film (1/2, even though alice's request is outside 7d) + Show S1 (1/3) + Show S2 (1)
    alice_w = await db.get_user_quota_usage(10, window_days=7, now=now, weighted=True)
    assert alice_w.request_count == pytest.approx(1.0 + 1.0 / 3.0)
    assert alice_w.total_gb == pytest.approx(12.0 + 6.0)

    bob_w = await db.get_user_quota_usage(20, window_days=7, now=now, weighted=True)
    assert bob_w.request_count == pytest.approx(0.5 + 1.0 / 3.0 + 1.0)
    assert bob_w.total_gb == pytest.approx(15.0 + 6.0 + 24.0)

    # All-time weighted includes alice's Shared Film at 0.5
    all_w = await db.get_all_user_request_counts(
        window_days=None, now=now, weighted=True
    )
    by_user = {u.user_id: u for u in all_w}
    assert by_user[10].request_count == pytest.approx(0.5 + 1.0 + 1.0 / 3.0)
    assert by_user[10].total_gb == pytest.approx(15.0 + 12.0 + 6.0)
    assert by_user[20].request_count == pytest.approx(0.5 + 1.0 / 3.0 + 1.0)
    assert by_user[30].request_count == pytest.approx(1.0 / 3.0)
    assert by_user[30].total_gb == pytest.approx(6.0)

    # Unweighted ignores sharing
    bob_unweighted = await db.get_user_quota_usage(
        20, window_days=7, now=now, weighted=False
    )
    assert bob_unweighted.request_count == 3
    assert isinstance(bob_unweighted.request_count, int)
    assert bob_unweighted.total_gb == pytest.approx(72.0)

    # Deleting bob's S2 request does not affect S1; deleting alice's Shared Film raises bob's share to 1.0
    await db.update_request_status(bob_s2.id, RequestStatus.DELETED)
    alice_shared = next(
        r for r in await db.list_requests(user_id=10) if r.title == "Shared Film"
    )
    await db.update_request_status(alice_shared.id, RequestStatus.DELETED)

    bob_after = await db.get_user_quota_usage(20, window_days=7, now=now, weighted=True)
    assert bob_after.request_count == pytest.approx(1.0 + 1.0 / 3.0)
    assert bob_after.total_gb == pytest.approx(30.0 + 6.0)


async def test_get_other_requesters_counts_quota_counted_items_and_seasons(
    db: Database,
) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    # Alice has Movie A (COMPLETED), Movie B (REJECTED), Show S1 (COMPLETED), Show S2 (PENDING)
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.COMPLETED,
        created_at=now,
    )
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Rejected Movie",
        external_id=126,
        size_gb=5.0,
        status=RequestStatus.REJECTED,
        created_at=now,
    )
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Show",
        external_id=200,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
        created_at=now,
    )
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Show",
        external_id=200,
        size_gb=10.0,
        status=RequestStatus.PENDING,
        season_mode="season",
        season_number=2,
        created_at=now,
    )

    # Bob (COMPLETED) and Charlie (DOWNLOADING) share Barbarella -> 2 other users
    await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.COMPLETED,
        created_at=now,
    )
    await db.create_request(
        user_id=30,
        username="charlie",
        media_type="movie",
        title="Barbarella",
        external_id=125,
        size_gb=6.9,
        status=RequestStatus.DOWNLOADING,
        created_at=now,
    )
    # Non-quota statuses (PENDING, PENDING_APPROVAL, CANCELLED, DELETED, PENDING_DELETION, REJECTED, FAILED) do not count
    for idx, st in enumerate(
        (
            RequestStatus.PENDING,
            RequestStatus.PENDING_APPROVAL,
            RequestStatus.APPROVED,
            RequestStatus.CANCELLED,
            RequestStatus.DELETED,
            RequestStatus.PENDING_DELETION,
            RequestStatus.REJECTED,
            RequestStatus.FAILED,
        ),
        start=40,
    ):
        await db.create_request(
            user_id=idx,
            username=f"u{idx}",
            media_type="movie",
            title="Barbarella",
            external_id=125,
            size_gb=6.9,
            status=st,
            created_at=now,
        )

    # Bob also has quota-counted Rejected Movie (1 other user) and Show S1 (1 other user), not Show S2
    await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Rejected Movie",
        external_id=126,
        size_gb=5.0,
        status=RequestStatus.COMPLETED,
        created_at=now,
    )
    await db.create_request(
        user_id=20,
        username="bob",
        media_type="tv",
        title="Show",
        external_id=200,
        size_gb=10.0,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
        created_at=now,
    )
    # Unrelated movie for Bob only -> must not be returned for Alice
    await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Bob Only",
        external_id=999,
        size_gb=4.0,
        status=RequestStatus.COMPLETED,
        created_at=now,
    )

    counts = await db.get_other_requesters_counts(10)
    assert counts == {
        ("movie", 125, None, None): 2,
        ("movie", 126, None, None): 1,
        ("tv", 200, "season", 1): 1,
    }
