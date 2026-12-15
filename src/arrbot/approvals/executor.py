"""Execution helpers for approved media requests and deletions."""

from __future__ import annotations

from typing import Any

from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    DuplicateCheckResult,
    DuplicateMediaError,
    SeasonSelection,
    format_season_label,
)
from arrbot.db import (
    DELETABLE_REQUEST_STATUSES,
    ApprovalActionType,
    Database,
    PendingApproval,
    RequestStatus,
)


async def find_lookup_payload(
    arr: ArrService, approval: PendingApproval
) -> dict[str, Any]:
    """Find full lookup metadata for Radarr/Sonarr or build a minimal fallback payload."""
    try:
        results = await arr.search(approval.media_type, approval.title, limit=10)
        for res in results:
            if res.external_id == approval.external_id:
                return res.raw
    except ArrServiceError:
        pass
    id_key = "tmdbId" if approval.media_type == "movie" else "tvdbId"
    return {id_key: approval.external_id, "title": approval.title}


def approval_season(approval: PendingApproval) -> SeasonSelection | None:
    """Construct a SeasonSelection from a TV approval record, if applicable."""
    if approval.media_type != "tv":
        return None
    if approval.season_mode == "future":
        return SeasonSelection(future_seasons=True)
    if approval.season_number is not None:
        return SeasonSelection(season_number=approval.season_number)
    return None


async def _execute_tv_season_request(
    *,
    db: Database,
    arr: ArrService,
    approval: PendingApproval,
    dup: DuplicateCheckResult,
    season: SeasonSelection,
    service_name: str,
) -> tuple[bool, str]:
    assert dup.library_item is not None
    season_completed = False
    s_info = None
    if not season.future_seasons and season.season_number is not None:
        s_info = dup.library_item.get_season(season.season_number)
        season_completed = s_info is not None and s_info.is_completed
    if season_completed:
        await arr.tag_requester(
            approval.media_type,
            dup.library_item.arr_id,
            approval.requester_id,
        )
        resolved_size = (
            s_info.size_on_disk_gb
            if s_info is not None and s_info.size_on_disk_gb > 0
            else None
        )
        await db.propagate_item_update(
            media_type=approval.media_type,
            external_id=approval.external_id,
            status=RequestStatus.COMPLETED,
            from_statuses=(
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
                RequestStatus.DOWNLOADING,
            ),
            arr_id=dup.library_item.arr_id,
            size_gb=resolved_size,
            first_episode_notified=True,
            season_mode=approval.season_mode,
            season_number=approval.season_number,
        )
        if approval.request_id is not None:
            await db.update_request_status(
                approval.request_id,
                RequestStatus.COMPLETED,
                arr_id=dup.library_item.arr_id,
                size_gb=resolved_size,
                first_episode_notified=True,
            )
        return (
            True,
            f"**{dup.library_item.title} ({season.label})** is already available in the library.",
        )

    if dup.queue_item is not None:
        await arr.tag_requester(
            approval.media_type,
            dup.library_item.arr_id,
            approval.requester_id,
        )
        await db.propagate_item_update(
            media_type=approval.media_type,
            external_id=approval.external_id,
            status=RequestStatus.DOWNLOADING,
            from_statuses=(RequestStatus.APPROVED, RequestStatus.PENDING),
            arr_id=dup.library_item.arr_id,
            season_mode=approval.season_mode,
            season_number=approval.season_number,
        )
        if approval.request_id is not None:
            await db.update_request_status(
                approval.request_id,
                RequestStatus.DOWNLOADING,
                arr_id=dup.library_item.arr_id,
            )
        return (
            True,
            f"Linked **{dup.library_item.title} ({season.label})** to active download on {service_name}.",
        )

    try:
        await arr.request_series_season(
            dup.library_item.arr_id,
            season,
            requester_id=approval.requester_id,
        )
    except ArrServiceError as exc:
        if approval.request_id is not None:
            await db.update_request_status(approval.request_id, RequestStatus.FAILED)
        return (
            False,
            f"Failed to request season on {exc.service}: {exc}",
        )
    if approval.request_id is not None:
        await db.update_request_status(
            approval.request_id,
            RequestStatus.PENDING,
            arr_id=dup.library_item.arr_id,
        )
    return (
        True,
        f"Requested **{dup.library_item.title} ({season.label})** on {service_name}.",
    )


async def _execute_request_approval(
    *,
    db: Database,
    arr: ArrService,
    approval: PendingApproval,
) -> tuple[bool, str]:
    service_name = "Radarr" if approval.media_type == "movie" else "Sonarr"
    season = approval_season(approval)
    dup = (
        await arr.check_duplicate(
            approval.media_type, approval.external_id, season=season
        )
        if season is not None
        else await arr.check_duplicate(approval.media_type, approval.external_id)
    )
    title_with_season = (
        f"{approval.title} ({season.label})" if season is not None else approval.title
    )

    if dup.library_item is not None:
        if season is not None:
            return await _execute_tv_season_request(
                db=db,
                arr=arr,
                approval=approval,
                dup=dup,
                season=season,
                service_name=service_name,
            )

        if dup.library_item.has_file:
            await arr.tag_requester(
                approval.media_type,
                dup.library_item.arr_id,
                approval.requester_id,
            )
            resolved_size = (
                dup.library_item.size_on_disk_gb
                if dup.library_item.size_on_disk_gb > 0
                else None
            )
            await db.propagate_item_update(
                media_type=approval.media_type,
                external_id=approval.external_id,
                status=RequestStatus.COMPLETED,
                from_statuses=(
                    RequestStatus.APPROVED,
                    RequestStatus.PENDING,
                    RequestStatus.DOWNLOADING,
                ),
                arr_id=dup.library_item.arr_id,
                size_gb=resolved_size,
                season_mode=approval.season_mode,
                season_number=approval.season_number,
            )
            if approval.request_id is not None:
                await db.update_request_status(
                    approval.request_id,
                    RequestStatus.COMPLETED,
                    arr_id=dup.library_item.arr_id,
                    size_gb=resolved_size,
                )
            return (
                True,
                f"**{dup.library_item.title}** is already available in the library.",
            )

        if dup.queue_item is None:
            try:
                await arr.tag_requester(
                    approval.media_type,
                    dup.library_item.arr_id,
                    approval.requester_id,
                )
                await arr.search_existing(approval.media_type, dup.library_item.arr_id)
            except ArrServiceError as exc:
                if approval.request_id is not None:
                    await db.update_request_status(
                        approval.request_id, RequestStatus.FAILED
                    )
                return False, f"Failed to search {exc.service}: {exc}"
            if approval.request_id is not None:
                await db.update_request_status(
                    approval.request_id,
                    RequestStatus.PENDING,
                    arr_id=dup.library_item.arr_id,
                )
            return (
                True,
                f"Triggered search for **{dup.library_item.title}** on {service_name}.",
            )

        await arr.tag_requester(
            approval.media_type,
            dup.library_item.arr_id,
            approval.requester_id,
        )
        await db.propagate_item_update(
            media_type=approval.media_type,
            external_id=approval.external_id,
            status=RequestStatus.DOWNLOADING,
            from_statuses=(RequestStatus.APPROVED, RequestStatus.PENDING),
            arr_id=dup.library_item.arr_id,
            season_mode=approval.season_mode,
            season_number=approval.season_number,
        )
        if approval.request_id is not None:
            await db.update_request_status(
                approval.request_id,
                RequestStatus.DOWNLOADING,
                arr_id=dup.library_item.arr_id,
            )
        return (
            True,
            f"Linked **{dup.library_item.title}** to active download on {service_name}.",
        )

    if dup.queue_item is not None:
        if dup.queue_item.arr_id is not None:
            await arr.tag_requester(
                approval.media_type,
                dup.queue_item.arr_id,
                approval.requester_id,
            )
        await db.propagate_item_update(
            media_type=approval.media_type,
            external_id=approval.external_id,
            status=RequestStatus.DOWNLOADING,
            from_statuses=(RequestStatus.APPROVED, RequestStatus.PENDING),
            arr_id=dup.queue_item.arr_id,
            season_mode=approval.season_mode,
            season_number=approval.season_number,
        )
        if approval.request_id is not None:
            await db.update_request_status(
                approval.request_id,
                RequestStatus.DOWNLOADING,
                arr_id=dup.queue_item.arr_id,
            )
        return (
            True,
            f"Linked **{title_with_season}** to active download on {service_name}.",
        )

    payload = await find_lookup_payload(arr, approval)
    try:
        if season is not None:
            added = await arr.add_media(
                approval.media_type,
                payload,
                season=season,
                requester_id=approval.requester_id,
            )
        else:
            added = await arr.add_media(
                approval.media_type,
                payload,
                requester_id=approval.requester_id,
            )
    except DuplicateMediaError as exc:
        if approval.request_id is not None:
            await db.update_request_status(approval.request_id, RequestStatus.CANCELLED)
        return False, str(exc)
    except ArrServiceError as exc:
        if approval.request_id is not None:
            await db.update_request_status(approval.request_id, RequestStatus.FAILED)
        return False, f"Failed to submit request to {exc.service}: {exc}"

    if approval.request_id is not None:
        await db.update_request_status(
            approval.request_id,
            RequestStatus.PENDING,
            arr_id=added.arr_id,
        )
    return (
        True,
        f"Submitted **{added.title}**{f' ({season.label})' if season else ''} to {service_name}.",
    )


async def _execute_delete_approval(
    *,
    db: Database,
    arr: ArrService,
    approval: PendingApproval,
) -> tuple[bool, str]:
    season_label = format_season_label(approval.season_mode, approval.season_number)
    display_title = (
        f"{approval.title} ({season_label})" if season_label else approval.title
    )
    arr_id = approval.arr_id
    if arr_id is None:
        existing = await arr.find_in_library(approval.media_type, approval.external_id)
        if existing is None:
            return False, f"**{display_title}** was not found in the library."
        arr_id = existing.arr_id

    is_season_delete = (
        approval.media_type == "tv"
        and approval.season_mode == "season"
        and approval.season_number is not None
    )
    if is_season_delete:
        assert approval.season_number is not None
        try:
            series_deleted = await arr.delete_series_season(
                arr_id, approval.season_number
            )
        except ArrServiceError as exc:
            return False, f"Failed to delete from {exc.service}: {exc}"

        if approval.request_id is not None:
            await db.update_request_status(approval.request_id, RequestStatus.DELETED)
        if series_deleted:
            await db.update_active_requests_status(
                media_type=approval.media_type,
                external_id=approval.external_id,
                status=RequestStatus.DELETED,
                from_statuses=DELETABLE_REQUEST_STATUSES,
            )
            return (
                True,
                f"Deleted **{display_title}** and removed **{approval.title}** from Sonarr.",
            )

        await db.mark_season_requests_deleted(
            media_type=approval.media_type,
            external_id=approval.external_id,
            season_number=approval.season_number,
        )
        return True, f"Deleted **{display_title}** from Sonarr."

    try:
        await arr.delete_media(approval.media_type, arr_id, delete_files=True)
    except ArrServiceError as exc:
        return False, f"Failed to delete from {exc.service}: {exc}"

    if approval.request_id is not None:
        await db.update_request_status(approval.request_id, RequestStatus.DELETED)
    await db.update_active_requests_status(
        media_type=approval.media_type,
        external_id=approval.external_id,
        status=RequestStatus.DELETED,
        from_statuses=DELETABLE_REQUEST_STATUSES,
    )
    service_name = "Radarr" if approval.media_type == "movie" else "Sonarr"
    return True, f"Deleted **{display_title}** from {service_name}."


async def execute_approved_action(
    *,
    db: Database,
    arr: ArrService,
    approval: PendingApproval,
) -> tuple[bool, str]:
    """Run the approved Radarr/Sonarr operation and update request tracking."""
    if approval.action_type == ApprovalActionType.REQUEST:
        return await _execute_request_approval(db=db, arr=arr, approval=approval)
    return await _execute_delete_approval(db=db, arr=arr, approval=approval)
