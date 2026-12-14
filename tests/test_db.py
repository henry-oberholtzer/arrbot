"""Async tests for SQLite schema initialization, CRUD, approvals, and quota queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    DatabaseError,
    ReportStatus,
    RequestStatus,
)


@pytest.fixture
async def db(tmp_path: Path):
    """Provide an initialized isolated SQLite database per test."""
    db_path = tmp_path / "nested" / "test_arrbot.db"
    async with Database(db_path) as database:
        yield database


async def test_uninitialized_database_raises_error(tmp_path: Path) -> None:
    database = Database(tmp_path / "uninit.db")
    with pytest.raises(DatabaseError, match="not initialized"):
        await database.get_request(1)


async def test_schema_initialization_is_idempotent(tmp_path: Path) -> None:
    db_path = tmp_path / "idempotent.db"
    database = Database(db_path)
    await database.initialize()
    await database.initialize()
    assert db_path.is_file()
    await database.close()


async def test_request_crud_and_filtering(db: Database) -> None:
    t0 = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    r1 = await db.create_request(
        user_id=101,
        username="alice",
        media_type="movie",
        title="Dune",
        external_id=438631,
        size_gb=18.5,
        status=RequestStatus.PENDING_APPROVAL,
        created_at=t0,
    )
    r2 = await db.create_request(
        user_id=101,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=12,
        size_gb=25.0,
        status=RequestStatus.DOWNLOADING,
        created_at=t0 + timedelta(hours=1),
    )
    r3 = await db.create_request(
        user_id=202,
        username="bob",
        media_type="movie",
        title="Arrival",
        external_id=329865,
        size_gb=12.0,
        status=RequestStatus.COMPLETED,
        created_at=t0 + timedelta(hours=2),
    )

    fetched = await db.get_request(r1.id)
    assert fetched == r1
    assert await db.get_request(9999) is None

    alice_reqs = await db.list_requests(user_id=101)
    assert [r.id for r in alice_reqs] == [r2.id, r1.id]

    movies = await db.list_requests(media_type="movie")
    assert [r.id for r in movies] == [r3.id, r1.id]

    downloading = await db.list_requests(status=RequestStatus.DOWNLOADING)
    assert [r.id for r in downloading] == [r2.id]

    limited = await db.list_requests(limit=2)
    assert [r.id for r in limited] == [r3.id, r2.id]

    updated = await db.update_request_status(
        r1.id,
        RequestStatus.DOWNLOADING,
        arr_id=77,
        size_gb=20.0,
        updated_at=t0 + timedelta(hours=3),
    )
    assert updated is not None
    assert updated.status == RequestStatus.DOWNLOADING
    assert updated.arr_id == 77
    assert updated.size_gb == 20.0
    assert updated.updated_at == t0 + timedelta(hours=3)
    assert await db.update_request_status(9999, RequestStatus.COMPLETED) is None

    assert await db.delete_request(r3.id) is True
    assert await db.delete_request(r3.id) is False
    assert await db.get_request(r3.id) is None


async def test_find_active_request_ignores_terminal_statuses(db: Database) -> None:
    await db.create_request(
        user_id=1,
        username="alice",
        media_type="movie",
        title="Matrix",
        external_id=603,
        status=RequestStatus.REJECTED,
    )
    assert await db.find_active_request(media_type="movie", external_id=603) is None

    active = await db.create_request(
        user_id=2,
        username="bob",
        media_type="movie",
        title="Matrix",
        external_id=603,
        status=RequestStatus.DOWNLOADING,
    )
    found = await db.find_active_request(media_type="movie", external_id=603)
    assert found == active


async def test_approval_lifecycle_and_double_resolution_guard(db: Database) -> None:
    req = await db.create_request(
        user_id=101,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        size_gb=14.0,
        status=RequestStatus.PENDING_APPROVAL,
    )
    a_req = await db.create_approval(
        action_type=ApprovalActionType.REQUEST,
        requester_id=101,
        requester_name="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        size_gb=14.0,
        request_id=req.id,
    )
    a_del = await db.create_approval(
        action_type=ApprovalActionType.DELETE,
        requester_id=202,
        requester_name="bob",
        media_type="tv",
        title="Dark",
        external_id=332179,
        arr_id=45,
    )

    updated_msg = await db.set_approval_message(
        a_req.id, message_id=5555, channel_id=6666
    )
    assert updated_msg is not None
    assert updated_msg.message_id == 5555
    assert updated_msg.channel_id == 6666
    assert await db.set_approval_message(9999, message_id=1, channel_id=2) is None

    pending_all = await db.list_pending_approvals()
    assert [a.id for a in pending_all] == [a_req.id, a_del.id]

    pending_deletes = await db.list_pending_approvals(
        action_type=ApprovalActionType.DELETE
    )
    assert [a.id for a in pending_deletes] == [a_del.id]

    decided_at = datetime(2026, 12, 8, 20, 0, tzinfo=UTC)
    resolved = await db.resolve_approval(
        a_req.id,
        decision=ApprovalStatus.APPROVED,
        decided_by=999,
        decided_at=decided_at,
    )
    assert resolved is not None
    assert resolved.status == ApprovalStatus.APPROVED
    assert resolved.decided_by == 999
    assert resolved.decided_at == decided_at

    with pytest.raises(DatabaseError, match="already resolved"):
        await db.resolve_approval(
            a_req.id, decision=ApprovalStatus.DENIED, decided_by=888
        )

    assert (
        await db.resolve_approval(9999, decision=ApprovalStatus.DENIED, decided_by=999)
        is None
    )

    denied = await db.resolve_approval(
        a_del.id, decision=ApprovalStatus.DENIED, decided_by=999
    )
    assert denied is not None
    assert denied.status == ApprovalStatus.DENIED
    assert await db.list_pending_approvals() == []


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


async def test_validation_errors(db: Database) -> None:
    with pytest.raises(ValueError, match="media_type"):
        await db.create_request(
            user_id=1,
            username="u",
            media_type="music",
            title="X",
            external_id=1,
        )

    with pytest.raises(ValueError, match="size_gb"):
        await db.create_request(
            user_id=1,
            username="u",
            media_type="movie",
            title="X",
            external_id=1,
            size_gb=-1.0,
        )

    with pytest.raises(ValueError, match="window_days"):
        await db.get_user_quota_usage(1, window_days=0)

    with pytest.raises(ValueError, match="window_days"):
        await db.get_user_quota_usage(1, window_days=-2)

    with pytest.raises(ValueError, match="limit"):
        await db.list_requests(limit=0)

    approval = await db.create_approval(
        action_type="request",
        requester_id=1,
        requester_name="u",
        media_type="movie",
        title="X",
        external_id=1,
    )
    with pytest.raises(ValueError, match="pending"):
        await db.resolve_approval(
            approval.id, decision=ApprovalStatus.PENDING, decided_by=2
        )


async def test_get_oldest_counted_request(db: Database) -> None:
    now = datetime(2026, 12, 8, 12, 0, tzinfo=UTC)

    assert await db.get_oldest_counted_request(10, window_days=7, now=now) is None

    # Expired request outside 7d window -> ignored
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Expired",
        external_id=1,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=8),
    )
    # Excluded statuses inside window -> ignored
    for idx, st in enumerate(
        (
            RequestStatus.CANCELLED,
            RequestStatus.DELETED,
            RequestStatus.PENDING_DELETION,
            RequestStatus.RETAINED,
            RequestStatus.PENDING_APPROVAL,
            RequestStatus.APPROVED,
            RequestStatus.PENDING,
        ),
        start=2,
    ):
        await db.create_request(
            user_id=10,
            username="alice",
            media_type="movie",
            title=f"Excluded {idx}",
            external_id=idx,
            status=st,
            created_at=now - timedelta(days=6),
        )

    oldest_counted = await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Oldest Active",
        external_id=10,
        status=RequestStatus.COMPLETED,
        created_at=now - timedelta(days=5),
    )
    await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Newer Active",
        external_id=11,
        status=RequestStatus.DOWNLOADING,
        created_at=now - timedelta(days=1),
    )

    found = await db.get_oldest_counted_request(10, window_days=7, now=now)
    assert found == oldest_counted

    # With window_days=-1, even requests older than 7 days are included (while excluded statuses remain ignored)
    found_no_window = await db.get_oldest_counted_request(10, window_days=-1, now=now)
    assert found_no_window is not None
    assert found_no_window.title == "Expired"

    with pytest.raises(ValueError, match="window_days"):
        await db.get_oldest_counted_request(10, window_days=0)

    with pytest.raises(ValueError, match="window_days"):
        await db.get_oldest_counted_request(10, window_days=-2)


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


async def test_find_active_requests_and_bulk_status_update(db: Database) -> None:
    r1 = await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        status=RequestStatus.COMPLETED,
    )
    r2 = await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Inception",
        external_id=27205,
        status=RequestStatus.PENDING,
    )
    r3 = await db.create_request(
        user_id=30,
        username="carol",
        media_type="movie",
        title="Inception",
        external_id=27205,
        status=RequestStatus.CANCELLED,
    )

    all_active = await db.find_active_requests(media_type="movie", external_id=27205)
    assert [r.id for r in all_active] == [r1.id, r2.id]

    bob_active = await db.find_active_requests(
        media_type="movie", external_id=27205, user_id=20
    )
    assert [r.id for r in bob_active] == [r2.id]

    updated = await db.update_active_requests_status(
        media_type="movie",
        external_id=27205,
        status=RequestStatus.DELETED,
        from_statuses=(RequestStatus.COMPLETED,),
    )
    assert updated == 1
    assert (await db.get_request(r1.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(r2.id)).status == RequestStatus.PENDING  # type: ignore[union-attr]
    assert (await db.get_request(r3.id)).status == RequestStatus.CANCELLED  # type: ignore[union-attr]


async def test_list_requests_without_limit_returns_all_matching_rows(
    db: Database,
) -> None:
    for idx in range(55):
        await db.create_request(
            user_id=201,
            username="alice",
            media_type="movie",
            title=f"Movie {idx}",
            external_id=100 + idx,
            status=RequestStatus.COMPLETED,
        )

    default_limited = await db.list_requests(user_id=201)
    assert len(default_limited) == 50

    unlimited = await db.list_requests(user_id=201, limit=None)
    assert len(unlimited) == 55


async def test_season_scoped_requests_approvals_and_milestones(db: Database) -> None:
    s1 = await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
    )
    s2 = await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.PENDING,
        season_mode="season",
        season_number=2,
        first_episode_notified=True,
    )
    assert s2.first_episode_notified is True
    fut = await db.create_request(
        user_id=20,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.PENDING_APPROVAL,
        season_mode="future",
        baseline_season_number=2,
    )

    assert [
        r.id for r in await db.find_active_requests(media_type="tv", external_id=371980)
    ] == [
        s1.id,
        s2.id,
        fut.id,
    ]
    assert [
        r.id
        for r in await db.find_active_requests(
            media_type="tv",
            external_id=371980,
            season_mode="season",
            season_number=2,
        )
    ] == [s2.id]
    assert (
        await db.find_active_request(
            media_type="tv",
            external_id=371980,
            season_mode="future",
        )
    ) == fut

    updated_fut = await db.update_request_status(
        fut.id,
        RequestStatus.DOWNLOADING,
        arr_id=42,
        first_episode_notified=True,
        tracked_season_number=3,
    )
    assert updated_fut is not None
    assert updated_fut.first_episode_notified is True
    assert updated_fut.baseline_season_number == 2
    assert updated_fut.tracked_season_number == 3

    approval = await db.create_approval(
        action_type=ApprovalActionType.REQUEST,
        requester_id=20,
        requester_name="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        request_id=fut.id,
        season_mode="future",
    )
    assert approval.season_mode == "future"
    assert approval.season_number is None

    with pytest.raises(ValueError, match="season_mode"):
        await db.create_request(
            user_id=10,
            username="alice",
            media_type="tv",
            title="Bad",
            external_id=1,
            season_mode="all",
        )
    with pytest.raises(ValueError, match="season_number must be None"):
        await db.create_request(
            user_id=10,
            username="alice",
            media_type="tv",
            title="Bad",
            external_id=1,
            season_mode="future",
            season_number=1,
        )
    with pytest.raises(ValueError, match="non-negative integer"):
        await db.create_request(
            user_id=10,
            username="alice",
            media_type="tv",
            title="Bad",
            external_id=1,
            season_mode="season",
        )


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


async def test_media_report_lifecycle_and_validation(db: Database) -> None:
    t0 = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    report = await db.create_report(
        reporter_id=101,
        reporter_name="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=12,
        issue="  Missing English subtitles  ",
        created_at=t0,
    )
    assert report.id == 1
    assert report.status == ReportStatus.OPEN
    assert report.issue == "Missing English subtitles"
    assert report.message_id is None
    assert report.channel_id is None
    assert report.resolved_by is None
    assert report.resolution_note is None
    assert report.resolved_at is None
    assert report.created_at == t0

    updated_msg = await db.set_report_message(
        report.id, message_id=9001, channel_id=8001
    )
    assert updated_msg is not None
    assert updated_msg.message_id == 9001
    assert updated_msg.channel_id == 8001
    assert await db.set_report_message(999, message_id=1, channel_id=2) is None

    second = await db.create_report(
        reporter_id=102,
        reporter_name="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        issue="Audio desync in S01E03",
        created_at=t0 + timedelta(minutes=5),
    )

    open_reports = await db.list_reports(status=ReportStatus.OPEN)
    assert [r.id for r in open_reports] == [report.id, second.id]

    t1 = t0 + timedelta(hours=1)
    resolved = await db.resolve_report(
        report.id,
        resolved_by=999,
        resolution_note="  Replaced release with WEB-DL  ",
        resolved_at=t1,
    )
    assert resolved is not None
    assert resolved.status == ReportStatus.RESOLVED
    assert resolved.resolved_by == 999
    assert resolved.resolution_note == "Replaced release with WEB-DL"
    assert resolved.resolved_at == t1

    assert [r.id for r in await db.list_reports(status=ReportStatus.OPEN)] == [
        second.id
    ]
    assert [r.id for r in await db.list_reports(status=ReportStatus.RESOLVED)] == [
        report.id
    ]
    assert [r.id for r in await db.list_reports()] == [report.id, second.id]

    resolved_blank_note = await db.resolve_report(
        second.id, resolved_by=999, resolution_note="   "
    )
    assert resolved_blank_note is not None
    assert resolved_blank_note.resolution_note is None

    assert await db.resolve_report(9999, resolved_by=999) is None
    with pytest.raises(DatabaseError, match="already resolved"):
        await db.resolve_report(report.id, resolved_by=999)

    with pytest.raises(ValueError, match="empty"):
        await db.create_report(
            reporter_id=1,
            reporter_name="alice",
            media_type="movie",
            title="Dune",
            external_id=1,
            issue="   ",
        )
    with pytest.raises(ValueError, match="media_type must be"):
        await db.create_report(
            reporter_id=1,
            reporter_name="alice",
            media_type="music",
            title="Dune",
            external_id=1,
            issue="Broken",
        )


async def test_mark_season_requests_deleted_and_report_season_fields(
    db: Database,
) -> None:
    s1_req = await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.COMPLETED,
        season_mode="season",
        season_number=1,
    )
    future_resolved_s2 = await db.create_request(
        user_id=11,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.COMPLETED,
        season_mode="future",
        baseline_season_number=1,
    )
    await db.update_request_status(
        future_resolved_s2.id,
        RequestStatus.COMPLETED,
        tracked_season_number=2,
    )
    s2_req = await db.create_request(
        user_id=12,
        username="charlie",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.DOWNLOADING,
        season_mode="season",
        season_number=2,
    )
    future_unresolved = await db.create_request(
        user_id=13,
        username="dana",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.PENDING,
        season_mode="future",
        baseline_season_number=2,
    )

    updated_count = await db.mark_season_requests_deleted(
        media_type="tv",
        external_id=371980,
        season_number=2,
    )
    assert updated_count == 2
    assert (await db.get_request(s2_req.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(future_resolved_s2.id)).status == RequestStatus.DELETED  # type: ignore[union-attr]
    assert (await db.get_request(s1_req.id)).status == RequestStatus.COMPLETED  # type: ignore[union-attr]
    assert (await db.get_request(future_unresolved.id)).status == RequestStatus.PENDING  # type: ignore[union-attr]

    season_report = await db.create_report(
        reporter_id=10,
        reporter_name="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        issue="Missing subtitles in S02E01",
        season_mode="season",
        season_number=2,
    )
    assert season_report.season_mode == "season"
    assert season_report.season_number == 2
    fetched = await db.get_report(season_report.id)
    assert fetched is not None
    assert fetched.season_mode == "season"
    assert fetched.season_number == 2
