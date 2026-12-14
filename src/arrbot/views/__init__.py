"""Interactive Discord UI views and embed builders."""

from __future__ import annotations

from arrbot.views.embeds import (
    build_completion_embed,
    build_media_preview_embed,
    build_report_embed,
)
from arrbot.views.helpers import _truncate
from arrbot.views.media_confirm import (
    DeleteConfirmView,
    MediaSelectView,
    RequestConfirmView,
)
from arrbot.views.request_views import (
    ConfirmRemoveOldestView,
    IncompleteRequestSelectView,
)

__all__ = [
    "ConfirmRemoveOldestView",
    "DeleteConfirmView",
    "IncompleteRequestSelectView",
    "MediaSelectView",
    "RequestConfirmView",
    "_truncate",
    "build_completion_embed",
    "build_media_preview_embed",
    "build_report_embed",
]
