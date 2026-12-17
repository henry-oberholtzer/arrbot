"""Base pyarr client lifecycle and error-wrapping layer for ArrService."""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from types import TracebackType
from typing import Any, Self

import httpx
from pyarr import AsyncRadarr, AsyncSonarr
from pyarr.exceptions import PyarrError

from arrbot.arr_service.models import ArrServiceError, QualityProfile
from arrbot.arr_service.normalizers import (
    _build_client,
    _extract_int,
    _extract_non_empty_str,
    _validate_media_type,
)
from arrbot.config import AppConfig, ArrServiceConfig
from arrbot.logger import get_logger, log_api_error


def _parse_positive_int_str(value: str) -> int | None:
    """Parse a positive base-10 integer string, returning None otherwise."""
    stripped = value.strip()
    if stripped.isascii() and stripped.isdigit():
        parsed = int(stripped)
        if parsed > 0:
            return parsed
    return None


def _match_quality_profile(
    configured: str, profiles: Sequence[QualityProfile]
) -> QualityProfile | None:
    """Match a quality profile by exact name, case-insensitive name, or numeric ID."""
    target = configured.strip()
    if not target:
        return None
    for profile in profiles:
        if profile.name.strip() == target:
            return profile
    target_folded = target.casefold()
    for profile in profiles:
        if profile.name.strip().casefold() == target_folded:
            return profile
    if (target_id := _parse_positive_int_str(target)) is not None:
        for profile in profiles:
            if profile.id == target_id:
                return profile
    return None


class ArrServiceBase:
    """Manages Radarr/Sonarr client instances, routing, and API error translation."""

    def __init__(
        self,
        config: AppConfig,
        *,
        radarr_client: Any | None = None,
        sonarr_client: Any | None = None,
    ) -> None:
        self._config = config
        self._radarr = (
            radarr_client
            if radarr_client is not None
            else (
                _build_client(AsyncRadarr, config.radarr)
                if config.radarr is not None
                else None
            )
        )
        self._sonarr = (
            sonarr_client
            if sonarr_client is not None
            else (
                _build_client(AsyncSonarr, config.sonarr)
                if config.sonarr is not None
                else None
            )
        )
        self._resolved_quality_profiles: dict[str, QualityProfile] = {}
        self._log = get_logger("arr_service")

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    async def close(self) -> None:
        """Close underlying async HTTP sessions if supported by the clients."""
        for client in (self._radarr, self._sonarr):
            if client is not None and hasattr(client, "__aexit__"):
                await client.__aexit__(None, None, None)

    def _service_meta(self, media_type: str) -> tuple[str, Any, ArrServiceConfig]:
        normalized = _validate_media_type(media_type)
        if normalized == "movie":
            if self._radarr is None or self._config.radarr is None:
                raise ArrServiceError(
                    "radarr", "configure", "Radarr is not configured."
                )
            return "radarr", self._radarr, self._config.radarr
        if self._sonarr is None or self._config.sonarr is None:
            raise ArrServiceError("sonarr", "configure", "Sonarr is not configured.")
        return "sonarr", self._sonarr, self._config.sonarr

    def _target_media_types(self, media_type: str | None) -> tuple[str, ...]:
        if media_type is not None:
            return (_validate_media_type(media_type),)
        return tuple(
            mtype
            for mtype, client, cfg in (
                ("movie", self._radarr, self._config.radarr),
                ("tv", self._sonarr, self._config.sonarr),
            )
            if client is not None and cfg is not None
        )

    async def list_quality_profiles(self, media_type: str) -> list[QualityProfile]:
        """Return configured quality profiles from Radarr or Sonarr."""
        service, client, _ = self._service_meta(media_type)
        raw_profiles = await self._call(
            service, "list_quality_profiles", lambda: client.quality_profile.get()
        )
        profiles: list[QualityProfile] = []
        if isinstance(raw_profiles, list):
            for entry in raw_profiles:
                if not isinstance(entry, dict):
                    continue
                profile_id = _extract_int(entry.get("id"))
                name = _extract_non_empty_str(entry.get("name"))
                if profile_id is not None and profile_id > 0 and name is not None:
                    profiles.append(QualityProfile(id=profile_id, name=name))
        return profiles

    async def resolve_quality_profile(self, media_type: str) -> QualityProfile:
        """Resolve, cache, and log the configured quality profile for a *arr service."""
        normalized = _validate_media_type(media_type)
        service, _, cfg = self._service_meta(normalized)
        profiles = await self.list_quality_profiles(normalized)
        matched = _match_quality_profile(cfg.quality_profile, profiles)
        if matched is None:
            available = (
                ", ".join(f"{p.name!r} (id={p.id})" for p in profiles)
                if profiles
                else "none"
            )
            message = (
                f"Quality profile {cfg.quality_profile!r} not found in {service} "
                f"(available profiles: {available})."
            )
            log_api_error(
                service=service,
                operation="resolve_quality_profile",
                error=message,
            )
            raise ArrServiceError(service, "resolve_quality_profile", message)

        self._resolved_quality_profiles[normalized] = matched
        self._log.info(
            "Using %s quality profile %r (id=%d, configured=%r)",
            service,
            matched.name,
            matched.id,
            cfg.quality_profile,
        )
        return matched

    async def resolve_quality_profiles(self) -> dict[str, QualityProfile]:
        """Resolve and log configured quality profiles for enabled *arr services."""
        resolved: dict[str, QualityProfile] = {}
        for media_type in self._target_media_types(None):
            resolved[media_type] = await self.resolve_quality_profile(media_type)
        return resolved

    async def _get_quality_profile_id(self, media_type: str) -> int:
        """Return cached quality profile ID, resolving on demand if not yet cached."""
        normalized = _validate_media_type(media_type)
        cached = self._resolved_quality_profiles.get(normalized)
        if cached is not None:
            return cached.id
        return (await self.resolve_quality_profile(normalized)).id

    async def _call[T](
        self,
        service: str,
        operation: str,
        coro_factory: Callable[[], Awaitable[T]],
    ) -> T:
        try:
            return await coro_factory()
        except ArrServiceError:
            raise
        except (PyarrError, httpx.HTTPError, ValueError, TypeError, KeyError) as exc:
            log_api_error(service=service, operation=operation, error=exc)
            raise ArrServiceError(service, operation, str(exc)) from exc
