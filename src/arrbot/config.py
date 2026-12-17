"""TOML configuration loading and validation for arrbot."""

from __future__ import annotations

import math
import os
import shutil
import sys
import tomllib
from copy import deepcopy
from dataclasses import dataclass, fields
from functools import lru_cache
from importlib import resources
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from discord.app_commands.commands import validate_name as validate_slash_command_name

APP_NAME = "arrbot"
DEFAULT_CONFIG_FILENAME = "config.toml"
DEFAULT_CONFIG_RESOURCE = "default_config.toml"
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
    quality_profile: str
    request_label: str
    timeout_seconds: float


@dataclass(frozen=True, slots=True)
class ApprovalsConfig:
    """Admin approval requirements for user-initiated actions."""

    require_for_requests: bool
    require_for_deletions: bool


@dataclass(frozen=True, slots=True)
class QuotasConfig:
    """Per-user request and storage limits, optionally scoped to a rolling window."""

    window_days: int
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

    path: str


@dataclass(frozen=True, slots=True)
class LoggingConfig:
    """Logging verbosity and optional file output settings."""

    level: str
    file: str | None = None


@dataclass(frozen=True, slots=True)
class PollingConfig:
    """Background polling interval settings."""

    interval_seconds: int


@dataclass(frozen=True, slots=True)
class HelpTextConfig:
    """Configurable copy for the ``/help`` command."""

    title: str
    library_section: str
    info_section: str
    admin_section: str
    request: str
    remove: str
    report: str
    library: str
    help: str
    users: str
    sync: str
    delete: str
    resolve: str


@dataclass(frozen=True, slots=True)
class HintTextConfig:
    """Configurable Discord slash-command descriptions and argument hints."""

    request: str
    request_tv: str
    request_tv_name: str
    request_movie: str
    request_movie_name: str
    sync: str
    sync_tv: str
    sync_movie: str
    remove: str
    remove_tv: str
    remove_tv_name: str
    remove_movie: str
    remove_movie_name: str
    delete: str
    delete_tv: str
    delete_tv_name: str
    delete_movie: str
    delete_movie_name: str
    report: str
    report_movie: str
    report_movie_name: str
    report_movie_issue: str
    report_tv: str
    report_tv_name: str
    report_tv_issue: str
    resolve: str
    resolve_report_id: str
    resolve_note: str
    help: str
    library: str
    library_status: str
    users: str
    users_user: str
    users_all_time: str


@dataclass(frozen=True, slots=True)
class CommandsTextConfig:
    """Configurable registered names for Discord slash commands."""

    request: str
    remove: str
    report: str
    library: str
    help: str
    users: str
    sync: str
    delete: str
    resolve: str


@dataclass(frozen=True, slots=True)
class TextConfig:
    """Centralized user-facing command names, help messages, and command hints."""

    commands: CommandsTextConfig
    help: HelpTextConfig
    hint: HintTextConfig


@dataclass(frozen=True, slots=True)
class MediaTarget:
    """Descriptor for an enabled Radarr or Sonarr service target."""

    media_type: str
    service_name: str
    request_label: str
    config: ArrServiceConfig


@dataclass(frozen=True, slots=True)
class AppConfig:
    """Top-level validated application configuration."""

    discord: DiscordConfig
    radarr: ArrServiceConfig | None
    sonarr: ArrServiceConfig | None
    approvals: ApprovalsConfig
    quotas: QuotasConfig
    database: DatabaseConfig
    logging: LoggingConfig
    polling: PollingConfig
    text: TextConfig

    @property
    def media_targets(self) -> tuple[MediaTarget, ...]:
        """Return enabled Radarr and/or Sonarr service descriptors."""
        targets: list[MediaTarget] = []
        if self.radarr is not None:
            targets.append(
                MediaTarget(
                    media_type="movie",
                    service_name="radarr",
                    request_label=self.radarr.request_label,
                    config=self.radarr,
                )
            )
        if self.sonarr is not None:
            targets.append(
                MediaTarget(
                    media_type="tv",
                    service_name="sonarr",
                    request_label=self.sonarr.request_label,
                    config=self.sonarr,
                )
            )
        return tuple(targets)

    def service_config(self, media_type: str) -> ArrServiceConfig | None:
        """Return the configured service config for ``'movie'`` or ``'tv'``, if enabled."""
        if media_type == "movie":
            return self.radarr
        if media_type == "tv":
            return self.sonarr
        raise ValueError(f"media_type must be 'movie' or 'tv', got {media_type!r}.")

    def request_label_for(self, media_type: str) -> str:
        """Return the configured slash-command label for ``'movie'`` or ``'tv'``."""
        cfg = self.service_config(media_type)
        if cfg is not None:
            return cfg.request_label
        return media_type


@lru_cache(maxsize=1)
def _load_default_config_raw() -> dict[str, Any]:
    try:
        raw_bytes = (
            resources.files(APP_NAME).joinpath(DEFAULT_CONFIG_RESOURCE).read_bytes()
        )
        parsed = tomllib.loads(raw_bytes.decode("utf-8"))
    except (
        FileNotFoundError,
        OSError,
        UnicodeDecodeError,
        tomllib.TOMLDecodeError,
    ) as exc:
        raise ConfigError(
            f"Failed to load bundled default config ({DEFAULT_CONFIG_RESOURCE}): {exc}"
        ) from exc
    if not isinstance(parsed, dict):
        raise ConfigError(
            f"Bundled default config ({DEFAULT_CONFIG_RESOURCE}) root must be a TOML table."
        )
    return parsed


def load_default_config_data() -> dict[str, Any]:
    """Return a deep copy of the bundled default TOML configuration mapping."""
    return deepcopy(_load_default_config_raw())


def _deep_merge_tables(
    defaults: dict[str, Any], overrides: dict[str, Any]
) -> dict[str, Any]:
    """Recursively merge TOML ``overrides`` on top of ``defaults``."""
    merged = deepcopy(defaults)
    for key, value in overrides.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = _deep_merge_tables(merged[key], value)
        else:
            merged[key] = value
    return merged


def default_logging_config() -> LoggingConfig:
    """Return the default ``LoggingConfig`` loaded from ``default_config.toml``."""
    defaults = load_default_config_data()
    return _parse_logging(_require_table(defaults, "logging"))


def default_database_path() -> str:
    """Return the default database path loaded from ``default_config.toml``."""
    defaults = load_default_config_data()
    return _parse_database(
        _require_table(defaults, "database"), has_user_path=False
    ).path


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


def _require_bool(table: dict[str, Any], section: str, key: str) -> bool:
    if key not in table:
        raise ConfigError(f"Missing required config key: {section}.{key}")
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


def _parse_slash_command_name(value: Any, path: str) -> str:
    raw = _validate_non_empty_str(value, path)
    normalized = raw.lower()
    try:
        validate_slash_command_name(normalized)
    except ValueError as exc:
        raise ConfigError(f"{path}: {exc}") from exc
    return normalized


def _parse_request_label(table: dict[str, Any], section: str) -> str:
    if "request_label" not in table:
        raise ConfigError(f"Missing required config key: {section}.request_label")
    return _parse_slash_command_name(table["request_label"], f"{section}.request_label")


def _parse_arr_service(table: dict[str, Any], section: str) -> ArrServiceConfig:
    if "url" not in table:
        raise ConfigError(f"Missing required config key: {section}.url")
    url = _validate_http_url(table["url"], f"{section}.url")
    api_key = _require_non_empty_str(table, section, "api_key")
    root_folder = _require_non_empty_str(table, section, "root_folder")
    quality_profile = _parse_quality_profile(table, section)
    request_label = _parse_request_label(table, section)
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
    require_for_requests = _require_bool(table, "approvals", "require_for_requests")
    require_for_deletions = _require_bool(table, "approvals", "require_for_deletions")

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
    window_days = _validate_positive_int_or_disabled(
        table["window_days"], "quotas.window_days"
    )

    max_gb: float | None = None
    if "max_gb" in table:
        max_gb = _validate_positive_number_or_disabled(table["max_gb"], "quotas.max_gb")

    max_requests: int | None = None
    if "max_requests" in table:
        max_requests = _validate_positive_int_or_disabled(
            table["max_requests"], "quotas.max_requests"
        )

    weighted_requests = _require_bool(table, "quotas", "weighted_requests")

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
    table: dict[str, Any], *, has_user_path: bool, config_dir: Path | None = None
) -> DatabaseConfig:
    raw_path = _require_non_empty_str(table, "database", "path")
    if raw_path == ":memory:":
        return DatabaseConfig(path=":memory:")
    if not has_user_path:
        base_dir = config_dir if config_dir is not None else default_config_dir()
        return DatabaseConfig(
            path=_resolve_relative_path(raw_path, config_dir=base_dir)
        )
    return DatabaseConfig(path=_resolve_relative_path(raw_path, config_dir=config_dir))


def _parse_logging(
    table: dict[str, Any], *, config_dir: Path | None = None
) -> LoggingConfig:
    level = _require_non_empty_str(table, "logging", "level")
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
    interval_seconds = _require_positive_int(table, "polling", "interval_seconds")
    return PollingConfig(interval_seconds=interval_seconds)


def _custom_hint_defaults(
    radarr_label: str | None, sonarr_label: str | None
) -> dict[str, str]:
    overrides: dict[str, str] = {}
    if sonarr_label is not None and sonarr_label != "tv":
        overrides.update(
            {
                "request_tv": f"Request {sonarr_label} (TV series)",
                "sync_tv": f"Admin: sync Sonarr ({sonarr_label}) tags with tracked requests",
                "remove_tv": f"Remove your {sonarr_label} request or cancel a pending request",
                "delete_tv": f"Admin: delete {sonarr_label} from Sonarr",
                "report_tv": f"Report an issue with {sonarr_label} (TV series)",
            }
        )
    if radarr_label is not None and radarr_label != "movie":
        overrides.update(
            {
                "request_movie": f"Request {radarr_label} (movie)",
                "sync_movie": f"Admin: sync Radarr ({radarr_label}) tags with tracked requests",
                "remove_movie": f"Remove your {radarr_label} request or cancel a pending request",
                "delete_movie": f"Admin: delete {radarr_label} from Radarr",
                "report_movie": f"Report an issue with {radarr_label} (movie)",
            }
        )
    return overrides


def _parse_text_section[T](
    table: dict[str, Any],
    *,
    section: str,
    cls: type[T],
    user_table: dict[str, Any] | None = None,
    dynamic_defaults: dict[str, str] | None = None,
    max_length: int | None = None,
) -> T:
    parsed: dict[str, Any] = {}
    for cfg_field in fields(cls):  # type: ignore[arg-type]
        name = cfg_field.name
        if (
            dynamic_defaults
            and name in dynamic_defaults
            and (user_table is None or name not in user_table)
        ):
            value = dynamic_defaults[name]
        else:
            value = _require_non_empty_str(table, section, name)
        if max_length is not None and len(value) > max_length:
            raise ConfigError(
                f"{section}.{name} must be at most {max_length} characters (got {len(value)})."
            )
        parsed[name] = value
    return cls(**parsed)


def _parse_commands_text(table: dict[str, Any]) -> CommandsTextConfig:
    parsed: dict[str, Any] = {}
    seen: dict[str, str] = {}
    for cfg_field in fields(CommandsTextConfig):
        name = cfg_field.name
        if name not in table:
            raise ConfigError(f"Missing required config key: text.commands.{name}")
        cmd_name = _parse_slash_command_name(table[name], f"text.commands.{name}")
        if cmd_name in seen:
            raise ConfigError(
                f"text.commands.{name} and text.commands.{seen[cmd_name]} must differ "
                f"(both are {cmd_name!r})."
            )
        seen[cmd_name] = name
        parsed[name] = cmd_name
    return CommandsTextConfig(**parsed)


def _parse_text(
    table: dict[str, Any],
    *,
    user_hint_table: dict[str, Any],
    radarr_label: str | None,
    sonarr_label: str | None,
) -> TextConfig:
    commands_table = _require_table(table, "commands")
    help_table = _require_table(table, "help")
    hint_table = _require_table(table, "hint")

    commands_cfg = _parse_commands_text(commands_table)
    help_cfg = _parse_text_section(
        help_table,
        section="text.help",
        cls=HelpTextConfig,
    )
    hint_cfg = _parse_text_section(
        hint_table,
        section="text.hint",
        cls=HintTextConfig,
        user_table=user_hint_table,
        dynamic_defaults=_custom_hint_defaults(radarr_label, sonarr_label),
        max_length=100,
    )
    return TextConfig(commands=commands_cfg, help=help_cfg, hint=hint_cfg)


def parse_config(data: dict[str, Any], *, config_dir: Path | None = None) -> AppConfig:
    """Validate a parsed TOML mapping and return an AppConfig instance."""
    if not isinstance(data, dict):
        raise ConfigError("Root config must be a TOML table.")

    _require_table(data, "discord")
    has_radarr = "radarr" in data
    has_sonarr = "sonarr" in data
    if has_radarr:
        _require_table(data, "radarr")
    if has_sonarr:
        _require_table(data, "sonarr")
    if not has_radarr and not has_sonarr:
        raise ConfigError("At least one of [radarr] or [sonarr] must be configured.")
    _require_table(data, "approvals", required=False)
    _require_table(data, "quotas", required=False)
    user_database = _require_table(data, "database", required=False)
    _require_table(data, "logging", required=False)
    _require_table(data, "polling", required=False)
    user_text = _require_table(data, "text", required=False)
    _require_table(user_text, "commands", required=False)
    _require_table(user_text, "help", required=False)
    user_text_hint = _require_table(user_text, "hint", required=False)

    merged = _deep_merge_tables(load_default_config_data(), data)

    discord = _parse_discord(merged["discord"])
    radarr = _parse_arr_service(merged["radarr"], "radarr") if has_radarr else None
    sonarr = _parse_arr_service(merged["sonarr"], "sonarr") if has_sonarr else None
    if (
        radarr is not None
        and sonarr is not None
        and radarr.request_label == sonarr.request_label
    ):
        raise ConfigError(
            f"radarr.request_label and sonarr.request_label must differ (both are {radarr.request_label!r})."
        )
    approvals = _parse_approvals(merged["approvals"], discord)
    quotas = _parse_quotas(merged["quotas"])
    database = _parse_database(
        merged["database"],
        has_user_path="path" in user_database,
        config_dir=config_dir,
    )
    logging = _parse_logging(merged["logging"], config_dir=config_dir)
    polling = _parse_polling(merged["polling"])
    text = _parse_text(
        merged["text"],
        user_hint_table=user_text_hint,
        radarr_label=radarr.request_label if radarr is not None else None,
        sonarr_label=sonarr.request_label if sonarr is not None else None,
    )

    return AppConfig(
        discord=discord,
        radarr=radarr,
        sonarr=sonarr,
        approvals=approvals,
        quotas=quotas,
        database=database,
        logging=logging,
        polling=polling,
        text=text,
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
