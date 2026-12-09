"""TOML configuration loading and validation for arrbot."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
import tomllib
from typing import Any
from urllib.parse import urlparse


VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


class ConfigError(ValueError):
    """Raised when configuration cannot be loaded or fails validation."""


@dataclass(frozen=True, slots=True)
class DiscordConfig:
    """Discord bot credentials, channels, and admin identifiers."""

    token: str
    guild_id: int | None = None
    notification_channel_id: int | None = None
    admin_user_ids: tuple[int, ...] = ()
    admin_role_ids: tuple[int, ...] = ()


@dataclass(frozen=True, slots=True)
class ArrServiceConfig:
    """Connection and default library settings for a Radarr or Sonarr instance."""

    url: str
    api_key: str
    root_folder: str
    quality_profile_id: int = 1
    timeout_seconds: float = 15.0


@dataclass(frozen=True, slots=True)
class ApprovalsConfig:
    """Admin approval requirements for user-initiated actions."""

    require_for_requests: bool = False
    require_for_deletions: bool = False


@dataclass(frozen=True, slots=True)
class QuotasConfig:
    """Rolling-window per-user request and storage limits."""

    window_days: int = 7
    max_gb_per_window: float | None = None
    max_requests_per_window: int | None = None


@dataclass(frozen=True, slots=True)
class DatabaseConfig:
    """Local SQLite persistence settings."""

    path: str = "arrbot.db"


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


def _require_table(data: dict[str, Any], key: str, *, required: bool = True) -> dict[str, Any]:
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


def _optional_positive_int(
    table: dict[str, Any], section: str, key: str, default: int | None = None
) -> int | None:
    if key not in table:
        return default
    return _validate_positive_int(table[key], f"{section}.{key}")


def _optional_bool(table: dict[str, Any], section: str, key: str, default: bool) -> bool:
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
        guild_id=_optional_positive_int(table, "discord", "guild_id"),
        notification_channel_id=_optional_positive_int(
            table, "discord", "notification_channel_id"
        ),
        admin_user_ids=_validate_id_list(table, "discord", "admin_user_ids"),
        admin_role_ids=_validate_id_list(table, "discord", "admin_role_ids"),
    )


def _parse_arr_service(table: dict[str, Any], section: str) -> ArrServiceConfig:
    if "url" not in table:
        raise ConfigError(f"Missing required config key: {section}.url")
    url = _validate_http_url(table["url"], f"{section}.url")
    api_key = _require_non_empty_str(table, section, "api_key")
    root_folder = _require_non_empty_str(table, section, "root_folder")
    quality_profile_id = _optional_positive_int(
        table, section, "quality_profile_id", default=1
    )
    assert quality_profile_id is not None

    timeout_seconds = 15.0
    if "timeout_seconds" in table:
        timeout_seconds = _validate_positive_number(
            table["timeout_seconds"], f"{section}.timeout_seconds"
        )

    return ArrServiceConfig(
        url=url,
        api_key=api_key,
        root_folder=root_folder,
        quality_profile_id=quality_profile_id,
        timeout_seconds=timeout_seconds,
    )


def _parse_approvals(table: dict[str, Any], discord: DiscordConfig) -> ApprovalsConfig:
    require_for_requests = _optional_bool(table, "approvals", "require_for_requests", False)
    require_for_deletions = _optional_bool(table, "approvals", "require_for_deletions", False)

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


def _parse_quotas(table: dict[str, Any]) -> QuotasConfig:
    window_days = _optional_positive_int(table, "quotas", "window_days", default=7)
    assert window_days is not None

    max_gb_per_window: float | None = None
    if "max_gb_per_window" in table:
        max_gb_per_window = _validate_positive_number(
            table["max_gb_per_window"], "quotas.max_gb_per_window"
        )

    max_requests_per_window = _optional_positive_int(
        table, "quotas", "max_requests_per_window"
    )

    return QuotasConfig(
        window_days=window_days,
        max_gb_per_window=max_gb_per_window,
        max_requests_per_window=max_requests_per_window,
    )


def _parse_database(table: dict[str, Any]) -> DatabaseConfig:
    path = _optional_non_empty_str(table, "database", "path", default="arrbot.db")
    assert path is not None
    return DatabaseConfig(path=path)


def _parse_logging(table: dict[str, Any]) -> LoggingConfig:
    level = _optional_non_empty_str(table, "logging", "level", default="INFO")
    assert level is not None
    normalized_level = level.upper()
    if normalized_level not in VALID_LOG_LEVELS:
        raise ConfigError(
            f"logging.level must be one of {sorted(VALID_LOG_LEVELS)}, got {level!r}."
        )
    log_file = _optional_non_empty_str(table, "logging", "file", default=None)
    return LoggingConfig(level=normalized_level, file=log_file)


def _parse_polling(table: dict[str, Any]) -> PollingConfig:
    interval_seconds = _optional_positive_int(
        table, "polling", "interval_seconds", default=60
    )
    assert interval_seconds is not None
    return PollingConfig(interval_seconds=interval_seconds)


def parse_config(data: dict[str, Any]) -> AppConfig:
    """Validate a parsed TOML mapping and return an AppConfig instance."""
    if not isinstance(data, dict):
        raise ConfigError("Root config must be a TOML table.")

    discord = _parse_discord(_require_table(data, "discord"))
    radarr = _parse_arr_service(_require_table(data, "radarr"), "radarr")
    sonarr = _parse_arr_service(_require_table(data, "sonarr"), "sonarr")
    approvals = _parse_approvals(_require_table(data, "approvals", required=False), discord)
    quotas = _parse_quotas(_require_table(data, "quotas", required=False))
    database = _parse_database(_require_table(data, "database", required=False))
    logging = _parse_logging(_require_table(data, "logging", required=False))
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


def load_config(path: str | Path = "config.toml") -> AppConfig:
    """Load and validate application configuration from a TOML file."""
    config_path = Path(path)
    if not config_path.is_file():
        raise ConfigError(f"Config file not found: {config_path}")

    try:
        raw = config_path.read_bytes()
        data = tomllib.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to read TOML config from {config_path}: {exc}") from exc

    return parse_config(data)
