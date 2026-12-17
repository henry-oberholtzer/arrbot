"""TOML configuration loading and validation for arrbot."""

from __future__ import annotations

import math
import os
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from discord.app_commands.commands import validate_name as validate_slash_command_name

APP_NAME = "arrbot"
DEFAULT_CONFIG_FILENAME = "config.toml"
DEFAULT_DB_FILENAME = "arrbot.db"
VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


def default_config_dir() -> Path:
    """Return the platform-appropriate configuration directory for arrbot."""
    override_dir = os.environ.get("ARRBOT_CONFIG_DIR")
    if override_dir and override_dir.strip():
        return Path(override_dir.strip()).expanduser()
    if sys.platform == "win32":
        appdata = os.environ.get("APPDATA")
        base = (
            Path(appdata).expanduser()
            if appdata and appdata.strip()
            else Path.home() / "AppData" / "Roaming"
        )
        return base / APP_NAME
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME
    xdg_config_home = os.environ.get("XDG_CONFIG_HOME")
    base = (
        Path(xdg_config_home).expanduser()
        if xdg_config_home and xdg_config_home.strip()
        else Path.home() / ".config"
    )
    return base / APP_NAME


def default_config_path() -> Path:
    """Return the default path to the arrbot TOML configuration file."""
    return default_config_dir() / DEFAULT_CONFIG_FILENAME


def example_config_path() -> Path:
    """Return the path to the example TOML configuration file."""
    override_path = os.environ.get("ARRBOT_EXAMPLE_CONFIG")
    if override_path and override_path.strip():
        return Path(override_path.strip()).expanduser()
    return Path(__file__).resolve().parents[2] / "config.example.toml"


def create_default_config(target_path: Path | None = None) -> Path:
    """Copy the example configuration file to the default config path."""
    dest = default_config_path() if target_path is None else target_path
    src = example_config_path()
    if not src.is_file():
        raise ConfigError(f"Example configuration file not found: {src}")
    try:
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(src, dest)
    except OSError as exc:
        raise ConfigError(f"Failed to create config file at {dest}: {exc}") from exc
    return dest


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or fails validation."""


@dataclass(frozen=True, slots=True)
class DiscordConfig:
    """Discord bot credentials, channels, and admin identifiers."""

    token: str
    application_id: int
    guild_id: int | None = None
    notification_channel_id: int | None = None
    admin_channel_id: int | None = None
    admin_user_ids: tuple[int, ...] = ()
    admin_role_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ArrServiceConfig:
    """Connection and default library settings for a Radarr or Sonarr instance."""

    url: str
    api_key: str
    root_folder: str
    quality_profile: str = "1"
    request_label: str = "movie"
    timeout_seconds: float = 15.0


@dataclass(frozen=True, slots=True)
class ApprovalsConfig:
    """Admin approval requirements for user-initiated actions."""

    require_for_requests: bool = False
    require_for_deletions: bool = False


@dataclass(frozen=True, slots=True)
class QuotasConfig:
    """Per-user request and storage limits, optionally scoped to a rolling window."""

    window_days: int = 7
    max_gb: float | None = None
    max_requests: int | None = None
    weighted_requests: bool = False

    @property
    def effective_window_days(self) -> int | None:
        """Return rolling window length in days, or None when windowing is disabled (-1)."""
        return None if self.window_days == -1 else self.window_days

    @property
    def effective_max_gb(self) -> float | None:
        """Return GB limit, or None when disabled (None or -1)."""
        return None if self.max_gb is None or self.max_gb == -1 else self.max_gb

    @property
    def effective_max_requests(self) -> int | None:
        """Return request-count limit, or None when disabled (None or -1)."""
        return (
            None
            if self.max_requests is None or self.max_requests == -1
            else self.max_requests
        )


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    """Local SQLite persistence settings."""

    path: str = field(
        default_factory=lambda: str(default_config_dir() / DEFAULT_DB_FILENAME)
    )


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Logging verbosity and optional file output settings."""

    level: str = "INFO"
    file: str | None = None


@dataclass(frozen=True, slots=True)
class PollingConfig:
    """Background polling interval settings."""

    interval_seconds: int = 60


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Top-level validated application configuration."""

    discord: DiscordConfig
    radarr: ArrServiceConfig
    sonarr: ArrServiceConfig
    approvals: ApprovalsConfig
    quotas: QuotasConfig
    database: DatabaseConfig
    logging: LoggingConfig
    polling: PollingConfig

    def request_label_for(self, media_type: str) -> str:
        """Return the configured slash-command label for ``'movie'`` or ``'tv'``."""
        if media_type == "movie":
            return self.radarr.request_label
        if media_type == "tv":
            return self.sonarr.request_label
        raise ValueError(f"media_type must be 'movie' or 'tv', got {media_type!r}.")


def _require_table(
    data: dict[str, Any], key: str, *, required: bool = True
) -> dict[str, Any]:
    """Return a TOML table dict, raising ConfigError if missing or non-table."""
    if key not in data:
        if required:
            raise ConfigError(f"Missing required config section: [{key}]")
        return {}
    value = data[key]
    if not isinstance(value, dict):
        raise ConfigError(f"Config section [{key}] must be a table.")
    return value


def _require_non_empty_str(table: dict[str, Any], section: str, key: str) -> str:
    """Return a required non-empty string value from a TOML table."""
    if key not in table:
        raise ConfigError(f"Missing required config key: {section}.{key}")
    return _validate_non_empty_str(table[key], f"{section}.{key}")


def _optional_non_empty_str(
    table: dict[str, Any], section: str, key: str, default: str | None = None
) -> str | None:
    """Return an optional non-empty string value, or default if omitted."""
    if key not in table:
        return default
    return _validate_non_empty_str(table[key], f"{section}.{key}")


def _validate_non_empty_str(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{path} must be a non-empty string.")
    return value.strip()


def _validate_positive_int(value: Any, path: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise ConfigError(f"{path} must be a positive integer.")
    return value


def _validate_positive_number(value: Any, path: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value <= 0:
        raise ConfigError(f"{path} must be a positive number.")
    return float(value)


def _require_positive_int(table: dict[str, Any], section: str, key: str) -> int:
    """Return a required positive integer value from a TOML table."""
    if key not in table:
        raise ConfigError(f"Missing required config key: {section}.{key}")
    return _validate_positive_int(table[key], f"{section}.{key}")


def _optional_positive_int(
    table: dict[str, Any], section: str, key: str, default: int | None = None
) -> int | None:
    if key not in table:
        return default
    return _validate_positive_int(table[key], f"{section}.{key}")


def _optional_bool(
    table: dict[str, Any], section: str, key: str, default: bool
) -> bool:
    if key not in table:
        return default
    value = table[key]
    if not isinstance(value, bool):
        raise ConfigError(f"{section}.{key} must be a boolean.")
    return value


def _validate_id_list(table: dict[str, Any], section: str, key: str) -> tuple[int, ...]:
    if key not in table:
        return ()
    value = table[key]
    if not isinstance(value, list):
        raise ConfigError(f"{section}.{key} must be a list of positive integers.")
    return tuple(_validate_positive_int(item, f"{section}.{key}[]") for item in value)


def _validate_http_url(value: Any, path: str) -> str:
    raw = _validate_non_empty_str(value, path)
    parsed = urlparse(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise ConfigError(f"{path} must be a valid http:// or https:// URL.")
    return raw.rstrip("/")


def _parse_discord(table: dict[str, Any]) -> DiscordConfig:
    return DiscordConfig(
        token=_require_non_empty_str(table, "discord", "token"),
        application_id=_require_positive_int(table, "discord", "application_id"),
        guild_id=_optional_positive_int(table, "discord", "guild_id"),
        notification_channel_id=_optional_positive_int(
            table, "discord", "notification_channel_id"
        ),
        admin_channel_id=_optional_positive_int(table, "discord", "admin_channel_id"),
        admin_user_ids=_validate_id_list(table, "discord", "admin_user_ids"),
        admin_role_ids=_validate_id_list(table, "discord", "admin_role_ids"),
    )


def _parse_quality_profile(table: dict[str, Any], section: str) -> str:
    if "quality_profile" not in table:
        return "1"
    raw = table["quality_profile"]
    if isinstance(raw, bool):
        raise ConfigError(
            f"{section}.quality_profile must be a non-empty string or positive integer."
        )
    if isinstance(raw, int):
        return str(_validate_positive_int(raw, f"{section}.quality_profile"))
    if isinstance(raw, str):
        return _validate_non_empty_str(raw, f"{section}.quality_profile")
    raise ConfigError(
        f"{section}.quality_profile must be a non-empty string or positive integer."
    )


def _parse_request_label(table: dict[str, Any], section: str, default: str) -> str:
    if "request_label" not in table:
        return default
    raw = _validate_non_empty_str(table["request_label"], f"{section}.request_label")
    normalized = raw.lower()
    try:
        validate_slash_command_name(normalized)
    except ValueError as exc:
        raise ConfigError(f"{section}.request_label: {exc}") from exc
    return normalized


def _parse_arr_service(
    table: dict[str, Any], section: str, *, default_request_label: str
) -> ArrServiceConfig:
    if "url" not in table:
        raise ConfigError(f"Missing required config key: {section}.url")
    url = _validate_http_url(table["url"], f"{section}.url")
    api_key = _require_non_empty_str(table, section, "api_key")
    root_folder = _require_non_empty_str(table, section, "root_folder")
    quality_profile = _parse_quality_profile(table, section)
    request_label = _parse_request_label(table, section, default_request_label)

    timeout_seconds = 15.0
    if "timeout_seconds" in table:
        timeout_seconds = _validate_positive_number(
            table["timeout_seconds"], f"{section}.timeout_seconds"
        )

    return ArrServiceConfig(
        url=url,
        api_key=api_key,
        root_folder=root_folder,
        quality_profile=quality_profile,
        request_label=request_label,
        timeout_seconds=timeout_seconds,
    )


def _parse_approvals(table: dict[str, Any], discord: DiscordConfig) -> ApprovalsConfig:
    require_for_requests = _optional_bool(
        table, "approvals", "require_for_requests", False
    )
    require_for_deletions = _optional_bool(
        table, "approvals", "require_for_deletions", False
    )

    if (require_for_requests or require_for_deletions) and not (
        discord.admin_user_ids or discord.admin_role_ids
    ):
        raise ConfigError(
            "approvals require at least one discord.admin_user_ids or discord.admin_role_ids entry."
        )

    return ApprovalsConfig(
        require_for_requests=require_for_requests,
        require_for_deletions=require_for_deletions,
    )


def _validate_positive_int_or_disabled(value: Any, path: str) -> int:
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or (value <= 0 and value != -1)
    ):
        raise ConfigError(f"{path} must be a positive integer or -1.")
    return value


def _validate_positive_number_or_disabled(value: Any, path: str) -> float:
    if (
        isinstance(value, bool)
        or not isinstance(value, (int, float))
        or not math.isfinite(value)
        or (value <= 0 and value != -1)
    ):
        raise ConfigError(f"{path} must be a positive number or -1.")
    return float(value)


def _parse_quotas(table: dict[str, Any]) -> QuotasConfig:
    window_days = (
        _validate_positive_int_or_disabled(table["window_days"], "quotas.window_days")
        if "window_days" in table
        else 7
    )

    max_gb: float | None = None
    if "max_gb" in table:
        max_gb = _validate_positive_number_or_disabled(table["max_gb"], "quotas.max_gb")

    max_requests: int | None = None
    if "max_requests" in table:
        max_requests = _validate_positive_int_or_disabled(
            table["max_requests"], "quotas.max_requests"
        )

    weighted_requests = _optional_bool(table, "quotas", "weighted_requests", False)

    return QuotasConfig(
        window_days=window_days,
        max_gb=max_gb,
        max_requests=max_requests,
        weighted_requests=weighted_requests,
    )


def _resolve_relative_path(raw_path: str, *, config_dir: Path | None) -> str:
    expanded = Path(raw_path).expanduser()
    if expanded.is_absolute() or config_dir is None:
        return str(expanded)
    return str(config_dir / expanded)


def _parse_database(
    table: dict[str, Any], *, config_dir: Path | None = None
) -> DatabaseConfig:
    base_dir = config_dir if config_dir is not None else default_config_dir()
    if "path" not in table:
        return DatabaseConfig(path=str(base_dir / DEFAULT_DB_FILENAME))

    raw_path = _validate_non_empty_str(table["path"], "database.path")
    if raw_path == ":memory:":
        return DatabaseConfig(path=":memory:")
    return DatabaseConfig(path=_resolve_relative_path(raw_path, config_dir=config_dir))


def _parse_logging(
    table: dict[str, Any], *, config_dir: Path | None = None
) -> LoggingConfig:
    level = _optional_non_empty_str(table, "logging", "level", default="INFO")
    assert level is not None
    normalized_level = level.upper()
    if normalized_level not in VALID_LOG_LEVELS:
        raise ConfigError(
            f"logging.level must be one of {sorted(VALID_LOG_LEVELS)}, got {level!r}."
        )
    raw_file = _optional_non_empty_str(table, "logging", "file", default=None)
    log_file = (
        _resolve_relative_path(raw_file, config_dir=config_dir)
        if raw_file is not None
        else None
    )
    return LoggingConfig(level=normalized_level, file=log_file)


def _parse_polling(table: dict[str, Any]) -> PollingConfig:
    interval_seconds = _optional_positive_int(
        table, "polling", "interval_seconds", default=60
    )
    assert interval_seconds is not None
    return PollingConfig(interval_seconds=interval_seconds)


def parse_config(data: dict[str, Any], *, config_dir: Path | None = None) -> AppConfig:
    """Validate a parsed TOML mapping and return an AppConfig instance."""
    if not isinstance(data, dict):
        raise ConfigError("Root config must be a TOML table.")

    discord = _parse_discord(_require_table(data, "discord"))
    radarr = _parse_arr_service(
        _require_table(data, "radarr"), "radarr", default_request_label="movie"
    )
    sonarr = _parse_arr_service(
        _require_table(data, "sonarr"), "sonarr", default_request_label="tv"
    )
    if radarr.request_label == sonarr.request_label:
        raise ConfigError(
            f"radarr.request_label and sonarr.request_label must differ (both are {radarr.request_label!r})."
        )
    approvals = _parse_approvals(
        _require_table(data, "approvals", required=False), discord
    )
    quotas = _parse_quotas(_require_table(data, "quotas", required=False))
    database = _parse_database(
        _require_table(data, "database", required=False), config_dir=config_dir
    )
    logging = _parse_logging(
        _require_table(data, "logging", required=False), config_dir=config_dir
    )
    polling = _parse_polling(_require_table(data, "polling", required=False))

    return AppConfig(
        discord=discord,
        radarr=radarr,
        sonarr=sonarr,
        approvals=approvals,
        quotas=quotas,
        database=database,
        logging=logging,
        polling=polling,
    )


def load_config(path: str | Path | None = None) -> AppConfig:
    """Load and validate application configuration from a TOML file."""
    config_path = default_config_path() if path is None else Path(path).expanduser()
    if not config_path.is_file():
        raise ConfigError(f"Config file not found: {config_path}")

    try:
        raw = config_path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(
            f"Failed to read TOML config from {config_path}: {exc}"
        ) from exc

    return parse_config(data, config_dir=config_path.parent)
