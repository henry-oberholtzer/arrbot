"""Async tests for SQLite schema initialization, CRUD, approvals, and quota queries."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    DatabaseError,
    ReportStatus,
    RequestStatus,
)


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
