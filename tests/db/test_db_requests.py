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
    RequestStatus,
)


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


async def test_propagate_item_update_across_users_and_seasons(db: Database) -> None:
    # Shared movie across two users with PENDING + APPROVED, plus unrelated Season 1 / Season 2
    m1 = await db.create_request(
        user_id=10,
        username="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        size_gb=0.0,
        status=RequestStatus.PENDING,
    )
    m2 = await db.create_request(
        user_id=20,
        username="bob",
        media_type="movie",
        title="Inception",
        external_id=27205,
        size_gb=8.0,
        status=RequestStatus.APPROVED,
    )
    m_pending_approval = await db.create_request(
        user_id=30,
        username="charlie",
        media_type="movie",
        title="Inception",
        external_id=27205,
        size_gb=8.0,
        status=RequestStatus.PENDING_APPROVAL,
    )

    updated = await db.propagate_item_update(
        media_type="movie",
        external_id=27205,
        status=RequestStatus.COMPLETED,
        from_statuses=(
            RequestStatus.APPROVED,
            RequestStatus.PENDING,
            RequestStatus.DOWNLOADING,
        ),
        arr_id=77,
        size_gb=12.4,
    )
    assert [r.id for r in updated] == [m1.id, m2.id]
    r1 = await db.get_request(m1.id)
    r2 = await db.get_request(m2.id)
    r3 = await db.get_request(m_pending_approval.id)
    assert r1 is not None and r1.status == RequestStatus.COMPLETED and r1.arr_id == 77
    assert r1.size_gb == pytest.approx(12.4)
    # Non-zero size_gb is preserved while status/arr_id propagate
    assert r2 is not None and r2.status == RequestStatus.COMPLETED and r2.arr_id == 77
    assert r2.size_gb == pytest.approx(8.0)
    # PENDING_APPROVAL is untouched until admin approval
    assert r3 is not None and r3.status == RequestStatus.PENDING_APPROVAL

    # TV future requests respect baseline_season_number < target_future_season
    fut_old = await db.create_request(
        user_id=10,
        username="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.PENDING,
        season_mode="future",
        baseline_season_number=2,
    )
    fut_new = await db.create_request(
        user_id=20,
        username="bob",
        media_type="tv",
        title="Severance",
        external_id=371980,
        status=RequestStatus.PENDING,
        season_mode="future",
        baseline_season_number=3,
    )
    fut_updated = await db.propagate_item_update(
        media_type="tv",
        external_id=371980,
        status=RequestStatus.COMPLETED,
        from_statuses=(RequestStatus.PENDING,),
        tracked_season_number=3,
        season_mode="future",
        target_future_season=3,
    )
    assert [r.id for r in fut_updated] == [fut_old.id]
    assert (await db.get_request(fut_new.id)).status == RequestStatus.PENDING  # type: ignore[union-attr]

    with pytest.raises(ValueError, match="negative"):
        await db.propagate_item_update(
            media_type="movie",
            external_id=1,
            status=RequestStatus.COMPLETED,
            from_statuses=(RequestStatus.PENDING,),
            size_gb=-1.0,
        )
    with pytest.raises(ValueError, match="from_statuses"):
        await db.propagate_item_update(
            media_type="movie",
            external_id=1,
            status=RequestStatus.COMPLETED,
            from_statuses=(),
        )
