"""arrbot: Discord bot for requesting and managing media on Radarr and Sonarr."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

import aiohttp
import discord

from arrbot.arr_service import ArrServiceError
from arrbot.bot import ArrBot, DiscordConnectionError
from arrbot.config import (
    ConfigError,
    create_default_config,
    default_config_path,
    load_config,
)
from arrbot.logger import get_logger, log_api_error, setup_logging

try:
    __version__ = version("arrbot")
except PackageNotFoundError:
    __version__ = "0.0.0"


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entry point loading configuration, logging, and starting the Discord bot."""
    config_default = default_config_path()
    parser = argparse.ArgumentParser(description="Run the arrbot Discord bot.")
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help=f"Path to the TOML configuration file (default: {config_default}).",
    )
    args = parser.parse_args(list(argv) if argv is not None else None)

    is_default_config = args.config is None
    config_path = config_default if is_default_config else args.config.expanduser()

    try:
        if (
            is_default_config
            and not config_path.exists()
            and not config_path.is_symlink()
        ):
            created_path = create_default_config(config_path)
            print(
                f"Configuration file created at {created_path}. "
                "Please edit it with your settings and restart arrbot."
            )
            return 0
        config = load_config(config_path)
    except ConfigError as exc:
        setup_logging()
        get_logger("cli").error("Configuration error: %s", exc)
        print(f"Configuration error: {exc}")
        return 1

    setup_logging(config.logging)
    get_logger("cli").info(
        "Starting arrbot v%s using config=%s", __version__, config_path
    )

    bot = ArrBot(config)
    try:
        bot.run(config.discord.token, log_handler=None)
    except ArrServiceError as exc:
        print(f"Media service error: {exc}")
        return 1
    except (
        DiscordConnectionError,
        discord.DiscordException,
        aiohttp.ClientError,
        OSError,
    ) as exc:
        log_api_error(service="discord", operation="connect", error=exc)
        print(f"Discord connection error: {exc}")
        return 1
    return 0
