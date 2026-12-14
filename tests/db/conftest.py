"""Async tests for SQLite schema initialization, CRUD, approvals, and quota queries."""

from __future__ import annotations

from pathlib import Path

import pytest

from arrbot.db import (
    Database,
)


@pytest.fixture
async def db(tmp_path: Path):
    """Provide an initialized isolated SQLite database per test."""
    db_path = tmp_path / "nested" / "test_arrbot.db"
    async with Database(db_path) as database:
        yield database
