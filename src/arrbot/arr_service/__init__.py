"""Service layer wrapping pyarr AsyncRadarr and AsyncSonarr clients."""

from __future__ import annotations

from arrbot.arr_service.models import (
    ArrServiceError,
    DuplicateCheckResult,
    DuplicateMediaError,
    HistoryItem,
    LibraryItem,
    MediaSearchResult,
    QualityProfile,
    QueueItem,
    SeasonInfo,
    SeasonSelection,
    StatusOverview,
    format_deletion_notification,
    format_season_label,
    is_deletable_library_item,
    is_series_ended,
)
from arrbot.arr_service.normalizers import (
    build_external_media_url,
    is_http_url,
    parse_arr_url,
)
from arrbot.arr_service.seasons import MediaMutationsMixin


class ArrService(MediaMutationsMixin):
    """Unified async service wrapping Radarr and Sonarr pyarr clients."""


__all__ = [
    "ArrService",
    "ArrServiceError",
    "DuplicateCheckResult",
    "DuplicateMediaError",
    "HistoryItem",
    "LibraryItem",
    "MediaSearchResult",
    "QualityProfile",
    "QueueItem",
    "SeasonInfo",
    "SeasonSelection",
    "StatusOverview",
    "build_external_media_url",
    "format_deletion_notification",
    "format_season_label",
    "is_deletable_library_item",
    "is_http_url",
    "is_series_ended",
    "parse_arr_url",
]
