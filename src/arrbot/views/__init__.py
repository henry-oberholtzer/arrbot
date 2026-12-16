"""Interactive Discord UI views and embed builders."""

from __future__ import annotations

from arrbot.views.embeds import (
    build_completion_embed,
    build_first_episode_embed,
    build_media_preview_embed,
    build_report_embed,
)
from arrbot.views.helpers import _truncate
from arrbot.views.media_confirm import (
    DeleteConfirmView,
    MediaSelectView,
    RemoveConfirmView,
    RequestConfirmView,
)
from arrbot.views.models import DeleteSeasonOption, DeleteTarget

__all__ = [
    "DeleteConfirmView",
    "DeleteSeasonOption",
    "DeleteTarget",
    "MediaSelectView",
    "RemoveConfirmView",
    "RequestConfirmView",
    "_truncate",
    "build_completion_embed",
    "build_first_episode_embed",
    "build_media_preview_embed",
    "build_report_embed",
]
