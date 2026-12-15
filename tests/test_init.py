"""Tests for package-level metadata in arrbot.__init__."""

from __future__ import annotations

import importlib
import tomllib
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import patch

import pytest

import arrbot


def test_version_reads_installed_package_metadata() -> None:
    """__version__ resolves from installed distribution metadata matching pyproject.toml."""
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    expected_version = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))[
        "project"
    ]["version"]
    assert arrbot.__version__ == expected_version


def test_version_falls_back_when_package_metadata_missing() -> None:
    """__version__ falls back to '0.0.0' if package metadata is unavailable."""
    try:
        with patch("importlib.metadata.version", side_effect=PackageNotFoundError):
            reloaded = importlib.reload(arrbot)
            assert reloaded.__version__ == "0.0.0"
    finally:
        importlib.reload(arrbot)


def test_main_logs_running_version_on_startup(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """main() logs the running arrbot version alongside the resolved config path."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[discord]
token = "tok"
application_id = 1234567890

[radarr]
url = "http://localhost:7878"
api_key = "rkey"
root_folder = "/movies"

[sonarr]
url = "http://localhost:8989"
api_key = "skey"
root_folder = "/tv"
""".strip(),
        encoding="utf-8",
    )

    class _FakeBot:
        def __init__(self, _config) -> None:
            pass

        def run(self, _token: str, *, log_handler=None) -> None:
            pass

    monkeypatch.setattr("arrbot.ArrBot", _FakeBot)

    with caplog.at_level("INFO", logger="arrbot"):
        exit_code = arrbot.main(["--config", str(cfg_path)])

    assert exit_code == 0
    assert any(
        f"Starting arrbot v{arrbot.__version__} using config={cfg_path}"
        in rec.getMessage()
        for rec in caplog.records
    )
