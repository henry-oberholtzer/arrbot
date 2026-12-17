"""Timestamped logging configuration and structured event helpers for arrbot."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from typing import TextIO

from arrbot.config import LoggingConfig, default_logging_config

ROOT_LOGGER_NAME = "arrbot"
LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
LOG_DATE_FORMAT = "%Y-%m-%dT%H:%M:%S%z"


def get_logger(name: str | None = None) -> logging.Logger:
    """Return the package root logger or a namespaced child under ``arrbot``."""
    if not name:
        return logging.getLogger(ROOT_LOGGER_NAME)
    if name == ROOT_LOGGER_NAME or name.startswith(f"{ROOT_LOGGER_NAME}."):
        return logging.getLogger(name)
    return logging.getLogger(f"{ROOT_LOGGER_NAME}.{name}")


def setup_logging(
    config: LoggingConfig | None = None,
    *,
    stream: TextIO | None = None,
) -> logging.Logger:
    """Configure timestamped stream and optional file logging for ``arrbot``."""
    cfg = config or default_logging_config()
    level = getattr(logging, cfg.level.upper(), logging.INFO)

    logger = get_logger()
    for existing in list(logger.handlers):
        logger.removeHandler(existing)
        existing.close()

    logger.setLevel(level)
    logger.propagate = True

    formatter = logging.Formatter(fmt=LOG_FORMAT, datefmt=LOG_DATE_FORMAT)

    stream_handler = logging.StreamHandler(stream or sys.stderr)
    stream_handler.setLevel(level)
    stream_handler.setFormatter(formatter)
    logger.addHandler(stream_handler)

    if cfg.file:
        log_path = Path(cfg.file)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        file_handler = logging.FileHandler(log_path, encoding="utf-8")
        file_handler.setLevel(level)
        file_handler.setFormatter(formatter)
        logger.addHandler(file_handler)

    return logger


def _format_fields(fields: dict[str, object]) -> str:
    """Format non-None structured metadata fields as key=value pairs."""
    parts = [
        f"{key}={value!r}" if isinstance(value, str) else f"{key}={value}"
        for key, value in fields.items()
        if value is not None
    ]
    return " ".join(parts)


def _log_media_action(
    event: str,
    *,
    user_id: int,
    username: str,
    media_type: str,
    title: str,
    external_id: int | str | None,
    status: str,
    logger: logging.Logger | None = None,
) -> None:
    target = logger or get_logger("audit")
    details = _format_fields(
        {
            "user_id": user_id,
            "username": username,
            "media_type": media_type,
            "title": title,
            "external_id": external_id,
            "status": status,
        }
    )
    target.info("%s %s", event, details)


def log_media_request(
    *,
    user_id: int,
    username: str,
    media_type: str,
    title: str,
    external_id: int | str | None = None,
    status: str = "submitted",
    logger: logging.Logger | None = None,
) -> None:
    """Log a media request event with user and media metadata."""
    _log_media_action(
        "media_request",
        user_id=user_id,
        username=username,
        media_type=media_type,
        title=title,
        external_id=external_id,
        status=status,
        logger=logger,
    )


def log_media_deletion(
    *,
    user_id: int,
    username: str,
    media_type: str,
    title: str,
    external_id: int | str | None = None,
    status: str = "deleted",
    logger: logging.Logger | None = None,
) -> None:
    """Log a media deletion event with user and media metadata."""
    _log_media_action(
        "media_deletion",
        user_id=user_id,
        username=username,
        media_type=media_type,
        title=title,
        external_id=external_id,
        status=status,
        logger=logger,
    )


def log_approval_decision(
    *,
    admin_id: int,
    admin_name: str,
    action_type: str,
    decision: str,
    target_user_id: int,
    media_type: str,
    title: str,
    request_id: int | str | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Log an admin approval or denial decision with admin, user, and media metadata."""
    target = logger or get_logger("audit")
    details = _format_fields(
        {
            "admin_id": admin_id,
            "admin_name": admin_name,
            "action_type": action_type,
            "decision": decision,
            "target_user_id": target_user_id,
            "media_type": media_type,
            "title": title,
            "request_id": request_id,
        }
    )
    target.info("approval_decision %s", details)


def log_media_report(
    *,
    report_id: int | str,
    user_id: int,
    username: str,
    media_type: str,
    title: str,
    status: str = "open",
    external_id: int | str | None = None,
    logger: logging.Logger | None = None,
) -> None:
    """Log a media issue report or resolution event."""
    target = logger or get_logger("audit")
    details = _format_fields(
        {
            "report_id": report_id,
            "user_id": user_id,
            "username": username,
            "media_type": media_type,
            "title": title,
            "external_id": external_id,
            "status": status,
        }
    )
    target.info("media_report %s", details)


def log_api_error(
    *,
    service: str,
    operation: str,
    error: Exception | str,
    user_id: int | None = None,
    context: str | None = None,
    exc_info: bool = False,
    logger: logging.Logger | None = None,
) -> None:
    """Log an error or external API failure with service and operation context."""
    target = logger or get_logger("errors")
    details = _format_fields(
        {
            "service": service,
            "operation": operation,
            "user_id": user_id,
            "context": context,
            "error": str(error),
        }
    )
    target.error("api_error %s", details, exc_info=exc_info)
