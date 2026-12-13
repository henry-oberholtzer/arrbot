"""Tests for package-level metadata in arrbot.__init__."""

from __future__ import annotations

import importlib
import tomllib
from importlib.metadata import PackageNotFoundError
from pathlib import Path
from unittest.mock import patch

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
