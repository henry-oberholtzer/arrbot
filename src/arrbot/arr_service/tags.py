"""Tag management and raw item fetching operations for ArrService."""

from __future__ import annotations

from copy import deepcopy
from typing import Any

from arrbot.arr_service.base import ArrServiceBase
from arrbot.arr_service.models import ArrServiceError
from arrbot.arr_service.normalizers import (
    _extract_int,
    _extract_tag_ids,
    _validate_media_type,
)


class TagsMixin(ArrServiceBase):
    """Methods for reading, creating, applying, and removing Radarr/Sonarr tags."""

    async def list_tags(self, media_type: str) -> dict[int, str]:
        """Return ``{tag_id: normalized_label}`` configured in Radarr or Sonarr."""
        service, client, _ = self._service_meta(media_type)
        raw_tags = await self._call(service, "list_tags", lambda: client.tag.get())
        tags: dict[int, str] = {}
        if isinstance(raw_tags, list):
            for entry in raw_tags:
                if not isinstance(entry, dict):
                    continue
                tag_id = _extract_int(entry.get("id"))
                label = str(entry.get("label") or "").strip().lower()
                if tag_id is not None and tag_id > 0 and label:
                    tags[tag_id] = label
        return tags

    async def _ensure_tag(self, media_type: str, label: str) -> int:
        """Return the Radarr/Sonarr tag ID for ``label``, creating the tag if needed."""
        service, client, _ = self._service_meta(media_type)
        normalized_label = label.strip().lower()
        if not normalized_label:
            raise ValueError("Tag label cannot be empty.")
        existing_tags = await self.list_tags(media_type)
        for tag_id, existing_label in existing_tags.items():
            if existing_label == normalized_label:
                return tag_id

        created = await self._call(
            service,
            "create_tag",
            lambda: client.tag.create(label=normalized_label),
        )
        created_id = (
            _extract_int(created.get("id")) if isinstance(created, dict) else None
        )
        if created_id is None or created_id <= 0:
            raise ArrServiceError(
                service,
                "create_tag",
                f"Invalid tag response for label {normalized_label!r}.",
            )
        return created_id

    async def _fetch_raw_item(self, media_type: str, arr_id: int) -> dict[str, Any]:
        """Fetch raw Radarr movie or Sonarr series JSON for an existing library entry."""
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        resource = client.movie if normalized == "movie" else client.series
        op = "get_movie" if normalized == "movie" else "get_series"
        label = "Movie" if normalized == "movie" else "Series"
        raw = await self._call(service, op, lambda: resource.get(item_id=arr_id))
        if isinstance(raw, list):
            if not raw or not isinstance(raw[0], dict):
                raise ArrServiceError(service, op, f"{label} {arr_id} not found.")
            return deepcopy(raw[0])
        if isinstance(raw, dict) and raw.get("id"):
            return deepcopy(raw)
        raise ArrServiceError(service, op, f"{label} {arr_id} not found.")

    async def tag_label(self, media_type: str, arr_id: int, label: str) -> bool:
        """Ensure a Radarr movie or Sonarr series carries ``label``. Returns True if updated."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        item_data = await self._fetch_raw_item(normalized, arr_id)
        tag_id = await self._ensure_tag(normalized, label)
        existing_tags = _extract_tag_ids(item_data)
        if tag_id in existing_tags:
            return False
        item_data["tags"] = [*existing_tags, tag_id]
        resource = client.movie if normalized == "movie" else client.series
        update_op = "update_movie" if normalized == "movie" else "update_series"
        await self._call(service, update_op, lambda: resource.update(item_data))
        return True

    async def untag_label(self, media_type: str, arr_id: int, label: str) -> bool:
        """Remove ``label`` from a Radarr movie or Sonarr series if present. Returns True if updated."""
        if arr_id <= 0:
            raise ValueError("arr_id must be positive.")
        normalized_label = label.strip().lower()
        if not normalized_label:
            raise ValueError("Tag label cannot be empty.")
        service, client, _ = self._service_meta(media_type)
        normalized = _validate_media_type(media_type)
        tags_map = await self.list_tags(normalized)
        target_ids = {tid for tid, lbl in tags_map.items() if lbl == normalized_label}
        if not target_ids:
            return False
        item_data = await self._fetch_raw_item(normalized, arr_id)
        existing_tags = _extract_tag_ids(item_data)
        filtered_tags = [tid for tid in existing_tags if tid not in target_ids]
        if len(filtered_tags) == len(existing_tags):
            return False
        item_data["tags"] = filtered_tags
        resource = client.movie if normalized == "movie" else client.series
        update_op = "update_movie" if normalized == "movie" else "update_series"
        await self._call(service, update_op, lambda: resource.update(item_data))
        return True

    async def tag_requester(
        self, media_type: str, arr_id: int, requester_id: int
    ) -> None:
        """Ensure a Radarr movie or Sonarr series carries the requester's Discord ID tag."""
        if requester_id <= 0:
            raise ValueError("requester_id must be positive.")
        await self.tag_label(media_type, arr_id, str(requester_id))
