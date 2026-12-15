"""Unified view target models for deleting completed media and pending requests."""

from __future__ import annotations

from dataclasses import dataclass

from arrbot.arr_service import SeasonSelection
from arrbot.db import MediaRequest


@dataclass(frozen=True, slots=True)
class DeleteSeasonOption:
    """Selectable TV season or future-seasons entry in DeleteConfirmView."""

    selection: SeasonSelection
    is_pending: bool
    status_label: str
    size_gb: float
    requests: tuple[MediaRequest, ...] = ()


@dataclass(frozen=True, slots=True)
class DeleteTarget:
    """Unified target for /remove and /delete covering library items and pending requests."""

    media_type: str
    title: str
    external_id: int
    arr_id: int | None = None
    year: int | None = None
    overview: str = ""
    poster_url: str | None = None
    size_on_disk_gb: float = 0.0
    is_pending: bool = False
    status_summary: str = ""
    requests: tuple[MediaRequest, ...] = ()
    season_options: tuple[DeleteSeasonOption, ...] = ()

    def get_season_option(
        self, season: SeasonSelection | None
    ) -> DeleteSeasonOption | None:
        """Return matching DeleteSeasonOption for a SeasonSelection, if present."""
        if season is None:
            return None
        for opt in self.season_options:
            if opt.selection == season:
                return opt
        return None
