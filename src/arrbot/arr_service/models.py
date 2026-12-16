"""Domain exceptions, normalized DTOs, and season/item helpers for *arr services."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

_BYTES_PER_GB = 1024**3
_COMPLETED_QUEUE_STATES = frozenset({"imported", "importpending"})


class ArrServiceError(Exception):
    """Raised when a Radarr or Sonarr API call fails."""

    def __init__(self, service: str, operation: str, message: str) -> None:
        self.service = service
        self.operation = operation
        super().__init__(f"{service}.{operation} failed: {message}")


class DuplicateMediaError(ArrServiceError):
    """Raised when attempting to add media already in the library or active queue."""


@dataclass(frozen=True, slots=True)
class QualityProfile:
    """Normalized Radarr or Sonarr quality profile."""

    id: int
    name: str


@dataclass(frozen=True, slots=True)
class SeasonInfo:
    """Normalized Sonarr season metadata and episode statistics."""

    season_number: int
    monitored: bool
    episode_count: int
    episode_file_count: int
    total_episode_count: int
    size_on_disk_gb: float

    @property
    def is_completed(self) -> bool:
        """Return True when all known episodes in this season have files."""
        return (
            self.total_episode_count > 0
            and self.episode_file_count >= self.total_episode_count
        )

    @property
    def has_any_file(self) -> bool:
        """Return True when at least one episode file exists in this season."""
        return self.episode_file_count > 0


@dataclass(frozen=True, slots=True)
class SeasonSelection:
    """User-selected TV season target (a specific season number or future seasons)."""

    season_number: int | None = None
    future_seasons: bool = False

    def __post_init__(self) -> None:
        if self.future_seasons and self.season_number is not None:
            raise ValueError("Cannot set both season_number and future_seasons=True.")
        if not self.future_seasons and self.season_number is None:
            raise ValueError("Provide season_number or set future_seasons=True.")
        if self.season_number is not None and self.season_number < 0:
            raise ValueError("season_number cannot be negative.")

    @property
    def mode(self) -> str:
        """Return persisted mode identifier ('future' or 'season')."""
        return "future" if self.future_seasons else "season"

    @property
    def label(self) -> str:
        """Return human-readable label for Discord UI and notifications."""
        if self.future_seasons:
            return "Future Seasons"
        assert self.season_number is not None
        if self.season_number == 0:
            return "Specials (Season 0)"
        return f"Season {self.season_number}"


def format_season_label(
    season_mode: str | None, season_number: int | None
) -> str | None:
    """Format a persisted season mode/number pair into a human-readable label."""
    if season_mode == "future":
        return "Future Seasons"
    if season_mode == "season" or season_number is not None:
        if season_number is None:
            return None
        if season_number == 0:
            return "Specials (Season 0)"
        return f"Season {season_number}"
    return None


def format_deletion_notification(
    title: str,
    *,
    season_mode: str | None = None,
    season_number: int | None = None,
    season: SeasonSelection | None = None,
) -> str:
    """Format a channel broadcast message for a deleted movie, series, or season."""
    label = (
        season.label
        if season is not None
        else format_season_label(season_mode, season_number)
    )
    if label:
        return f"**{title}** ({label}) has been deleted."
    return f"**{title}** has been deleted."


@dataclass(frozen=True, slots=True)
class MediaSearchResult:
    """Normalized movie or TV series search result for Discord display."""

    media_type: str
    external_id: int
    title: str
    year: int | None
    overview: str
    poster_url: str | None
    estimated_size_gb: float
    in_library: bool
    arr_id: int | None
    raw: dict[str, Any]
    seasons: tuple[SeasonInfo, ...] = ()
    series_status: str | None = None


@dataclass(frozen=True, slots=True)
class LibraryItem:
    """Normalized movie or series present in Radarr or Sonarr."""

    media_type: str
    arr_id: int
    external_id: int
    title: str
    year: int | None
    size_on_disk_gb: float
    monitored: bool
    has_file: bool
    poster_url: str | None = None
    overview: str = ""
    seasons: tuple[SeasonInfo, ...] = ()
    series_status: str | None = None
    monitor_new_items: str | None = None
    tags: tuple[int, ...] = ()

    def get_season(self, season_number: int) -> SeasonInfo | None:
        """Return season metadata matching ``season_number``, if present."""
        for season in self.seasons:
            if season.season_number == season_number:
                return season
        return None

    @property
    def deletable_seasons(self) -> tuple[SeasonInfo, ...]:
        """Return TV seasons with at least one downloaded episode file."""
        if self.media_type != "tv":
            return ()
        return tuple(season for season in self.seasons if season.has_any_file)


def is_deletable_library_item(item: LibraryItem) -> bool:
    """Return True when a library movie or TV series has downloaded content to delete."""
    if not item.has_file:
        return False
    if item.media_type == "tv" and item.seasons:
        return bool(item.deletable_seasons)
    return True


def is_series_ended(series_status: str | None) -> bool:
    """Return True when a Sonarr series status indicates the show has ended."""
    return (series_status or "").strip().lower() == "ended"


@dataclass(frozen=True, slots=True)
class QueueItem:
    """Normalized active download queue item from Radarr or Sonarr."""

    media_type: str
    queue_id: int
    arr_id: int | None
    external_id: int | None
    title: str
    status: str
    tracked_download_status: str | None
    tracked_download_state: str | None
    size_gb: float
    sizeleft_gb: float
    progress_percent: float
    timeleft: str | None
    season_number: int | None = None


@dataclass(frozen=True, slots=True)
class HistoryItem:
    """Normalized history event from Radarr or Sonarr."""

    media_type: str
    history_id: int
    arr_id: int | None
    title: str
    event_type: str
    date: str | None
    season_number: int | None = None
    release_type: str | None = None
    download_id: str | None = None
    source_title: str | None = None


@dataclass(frozen=True, slots=True)
class DuplicateCheckResult:
    """Outcome of checking whether media already exists in library or queue."""

    library_item: LibraryItem | None = None
    queue_item: QueueItem | None = None

    @property
    def is_duplicate(self) -> bool:
        return self.library_item is not None or self.queue_item is not None


@dataclass(frozen=True, slots=True)
class StatusOverview:
    """Combined incomplete queue items and completed library items."""

    incomplete: list[QueueItem]
    completed: list[LibraryItem]
