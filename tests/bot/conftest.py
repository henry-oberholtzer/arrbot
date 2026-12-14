"""Unit tests for Discord bot setup, slash commands, permissions, and UI views."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock

import pytest

from arrbot.bot import (
    ArrBot,
)
from arrbot.db import (
    Database,
)

from .helpers import _make_config, _make_mock_arr


@pytest.fixture
async def make_bot(tmp_path: Path):
    created_bots: list[ArrBot] = []

    async def _factory(*, use_real_dispatcher: bool = False, **cfg_kwargs):
        cfg = _make_config(tmp_path, **cfg_kwargs)
        db = Database(cfg.database.path)
        await db.initialize()
        arr = _make_mock_arr()
        dispatcher = AsyncMock()
        bot = ArrBot(
            cfg,
            db=db,
            arr=arr,
            approval_dispatcher=None if use_real_dispatcher else dispatcher,
        )
        created_bots.append(bot)
        return bot, arr, db, dispatcher

    yield _factory

    for bot in created_bots:
        await bot.db.close()
