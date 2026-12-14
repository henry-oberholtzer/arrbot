"""Base pyarr client lifecycle and error-wrapping layer for ArrService."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from types import TracebackType
from typing import Any, Self

import httpx
from pyarr import AsyncRadarr, AsyncSonarr
from pyarr.exceptions import PyarrError

from arrbot.arr_service.models import ArrServiceError
from arrbot.arr_service.normalizers import _build_client, _validate_media_type
from arrbot.config import AppConfig, ArrServiceConfig
from arrbot.logger import log_api_error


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
        self._radarr = radarr_client or _build_client(AsyncRadarr, config.radarr)
        self._sonarr = sonarr_client or _build_client(AsyncSonarr, config.sonarr)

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
            if hasattr(client, "__aexit__"):
                await client.__aexit__(None, None, None)

    def _service_meta(self, media_type: str) -> tuple[str, Any, ArrServiceConfig]:
        normalized = _validate_media_type(media_type)
        if normalized == "movie":
            return "radarr", self._radarr, self._config.radarr
        return "sonarr", self._sonarr, self._config.sonarr

    def _target_media_types(self, media_type: str | None) -> tuple[str, ...]:
        if media_type is None:
            return ("movie", "tv")
        return (_validate_media_type(media_type),)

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
