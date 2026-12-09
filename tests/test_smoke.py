"""Smoke tests verifying environment, dependencies, and async test runner."""

import aiosqlite
import discord
import pyarr

import arrbot


def test_package_metadata_and_dependencies() -> None:
    """Verify arrbot package and core runtime dependencies import cleanly."""
    assert arrbot.__version__ == "0.1.0"
    assert hasattr(discord, "Client")
    assert hasattr(pyarr, "AsyncRadarr")
    assert hasattr(pyarr, "AsyncSonarr")
    assert hasattr(pyarr, "Radarr")
    assert hasattr(pyarr, "Sonarr")
    assert hasattr(aiosqlite, "connect")


async def test_async_runner_and_sqlite(tmp_path) -> None:
    """Verify pytest-asyncio executes async tests and aiosqlite works."""
    db_path = tmp_path / "smoke.db"
    async with aiosqlite.connect(db_path) as conn:
        await conn.execute("SELECT 1")
        async with conn.execute("SELECT 1 + 1") as cursor:
            row = await cursor.fetchone()
    assert row == (2,)
