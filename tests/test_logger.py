"""Unit tests for timestamped logging and structured event helpers."""

from __future__ import annotations

import io
import logging
import re
from pathlib import Path

import pytest

from arrbot.config import LoggingConfig
from arrbot.logger import (
    get_logger,
    log_api_error,
    log_approval_decision,
    log_media_deletion,
    log_media_report,
    log_media_request,
    setup_logging,
)

TIMESTAMP_LINE_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}[+-]\d{4} \| [A-Z]+\s+\| arrbot"
)


@pytest.fixture(autouse=True)
def reset_arrbot_logger():
    """Ensure handlers created during a test are closed and removed afterward."""
    yield
    logger = get_logger()
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()


def test_get_logger_namespaces_under_arrbot() -> None:
    assert get_logger().name == "arrbot"
    assert get_logger("audit").name == "arrbot.audit"
    assert get_logger("arrbot.service").name == "arrbot.service"


def test_setup_logging_formats_timestamped_stream_output() -> None:
    buf = io.StringIO()
    logger = setup_logging(LoggingConfig(level="INFO"), stream=buf)

    logger.info("bot started")
    output = buf.getvalue().strip()

    assert TIMESTAMP_LINE_RE.match(output), f"Unexpected log format: {output!r}"
    assert "INFO" in output
    assert "bot started" in output


def test_setup_logging_writes_file_and_respects_level(tmp_path: Path) -> None:
    buf = io.StringIO()
    log_file = tmp_path / "logs" / "arrbot.log"
    logger = setup_logging(
        LoggingConfig(level="WARNING", file=str(log_file)), stream=buf
    )

    logger.info("ignored info message")
    logger.warning("disk space low")
    logger.error("connection failed")

    for handler in logger.handlers:
        handler.flush()

    file_lines = log_file.read_text(encoding="utf-8").splitlines()
    assert len(file_lines) == 2
    assert all(TIMESTAMP_LINE_RE.match(line) for line in file_lines)
    assert "disk space low" in file_lines[0]
    assert "connection failed" in file_lines[1]
    assert "ignored info message" not in buf.getvalue()


def test_setup_logging_replaces_existing_handlers_without_duplication() -> None:
    first_buf = io.StringIO()
    second_buf = io.StringIO()

    setup_logging(LoggingConfig(level="INFO"), stream=first_buf)
    logger = setup_logging(LoggingConfig(level="INFO"), stream=second_buf)

    logger.info("single emission")

    assert first_buf.getvalue() == ""
    assert len(second_buf.getvalue().splitlines()) == 1
    assert len(logger.handlers) == 1


def test_log_media_request_and_deletion_emit_metadata(
    caplog: pytest.LogCaptureFixture,
) -> None:
    buf = io.StringIO()
    setup_logging(LoggingConfig(level="INFO"), stream=buf)

    with caplog.at_level(logging.INFO, logger="arrbot"):
        log_media_request(
            user_id=42,
            username="alice",
            media_type="movie",
            title="Inception",
            external_id=27205,
            status="queued",
        )
        log_media_deletion(
            user_id=42,
            username="alice",
            media_type="tv",
            title="Severance",
            external_id=95396,
            status="pending_approval",
        )

    assert len(caplog.records) == 2
    req_msg = caplog.records[0].getMessage()
    del_msg = caplog.records[1].getMessage()

    assert "media_request" in req_msg
    assert "user_id=42" in req_msg
    assert "username='alice'" in req_msg
    assert "media_type='movie'" in req_msg
    assert "title='Inception'" in req_msg
    assert "external_id=27205" in req_msg
    assert "status='queued'" in req_msg

    assert "media_deletion" in del_msg
    assert "media_type='tv'" in del_msg
    assert "title='Severance'" in del_msg
    assert "status='pending_approval'" in del_msg

    stream_lines = buf.getvalue().splitlines()
    assert len(stream_lines) == 2
    assert all(TIMESTAMP_LINE_RE.match(line) for line in stream_lines)


def test_log_approval_decision_emits_metadata(caplog: pytest.LogCaptureFixture) -> None:
    buf = io.StringIO()
    setup_logging(LoggingConfig(level="INFO"), stream=buf)

    with caplog.at_level(logging.INFO, logger="arrbot"):
        log_approval_decision(
            admin_id=99,
            admin_name="mod_bob",
            action_type="delete",
            decision="approved",
            target_user_id=42,
            media_type="movie",
            title="Inception",
            request_id=7,
        )

    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "approval_decision" in msg
    assert "admin_id=99" in msg
    assert "admin_name='mod_bob'" in msg
    assert "action_type='delete'" in msg
    assert "decision='approved'" in msg
    assert "target_user_id=42" in msg
    assert "request_id=7" in msg
    assert TIMESTAMP_LINE_RE.match(buf.getvalue().strip())


def test_log_api_error_emits_error_record_and_traceback(
    caplog: pytest.LogCaptureFixture,
) -> None:
    buf = io.StringIO()
    setup_logging(LoggingConfig(level="INFO"), stream=buf)

    with caplog.at_level(logging.ERROR, logger="arrbot"):
        try:
            raise RuntimeError("radarr timeout")
        except RuntimeError as exc:
            log_api_error(
                service="radarr",
                operation="add_movie",
                error=exc,
                user_id=42,
                context="tmdb=27205",
                exc_info=True,
            )

    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == logging.ERROR
    msg = record.getMessage()
    assert "api_error" in msg
    assert "service='radarr'" in msg
    assert "operation='add_movie'" in msg
    assert "user_id=42" in msg
    assert "context='tmdb=27205'" in msg
    assert "error='radarr timeout'" in msg

    stream_text = buf.getvalue()
    assert TIMESTAMP_LINE_RE.match(stream_text.splitlines()[0])
    assert "RuntimeError: radarr timeout" in stream_text


def test_log_media_report_emits_structured_audit_entry(
    caplog: pytest.LogCaptureFixture,
) -> None:
    buf = io.StringIO()
    setup_logging(LoggingConfig(level="INFO"), stream=buf)
    with caplog.at_level(logging.INFO, logger="arrbot"):
        log_media_report(
            report_id=4,
            user_id=201,
            username="alice",
            media_type="tv",
            title="Severance",
            status="open",
            external_id=371980,
        )
    assert len(caplog.records) == 1
    msg = caplog.records[0].getMessage()
    assert "media_report" in msg
    assert "report_id=4" in msg
    assert "title='Severance'" in msg
    assert "status='open'" in msg
