"""Base connection management for the async SQLite repository."""

from __future__ import annotations

from pathlib import Path
from types import TracebackType
from typing import Self

import aiosqlite

from arrbot.db.models import DatabaseError
from arrbot.db.schema import ensure_schema


class DatabaseBase:
    """Manages SQLite connection lifecycle and schema initialization."""

    def __init__(self, path: str | Path | None = None) -> None:
        if path is None:
            from arrbot.config import DEFAULT_DB_FILENAME, default_config_dir

            resolved = default_config_dir() / DEFAULT_DB_FILENAME
        else:
            resolved = path
        self._path = str(resolved)
        self._conn: aiosqlite.Connection | None = None

    async def __aenter__(self) -> Self:
        await self.initialize()
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        await self.close()

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise DatabaseError("Database is not initialized. Call initialize() first.")
        return self._conn

    async def initialize(self) -> None:
        """Open the SQLite connection and ensure schema tables/indexes exist."""
        if self._conn is not None:
            return
        if self._path != ":memory:":
            Path(self._path).parent.mkdir(parents=True, exist_ok=True)
        conn = await aiosqlite.connect(self._path)
        conn.row_factory = aiosqlite.Row
        await ensure_schema(conn)
        self._conn = conn

    async def close(self) -> None:
        """Close the underlying SQLite connection if open."""
        if self._conn is not None:
            await self._conn.close()
            self._conn = None
