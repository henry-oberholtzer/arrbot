"""Unit tests for TOML configuration loading and validation."""

import re
from dataclasses import fields
from pathlib import Path

import discord
import pytest

from arrbot import main
from arrbot.bot import DiscordConnectionError
from arrbot.config import (
    AppConfig,
    ConfigError,
    default_config_dir,
    default_config_path,
    example_config_path,
    load_config,
    parse_config,
)


def _minimal_valid_data() -> dict:
    return {
        "discord": {
            "token": "bot-token-123",
            "application_id": 123456789012345678,
        },
        "radarr": {
            "url": "http://localhost:7878/",
            "api_key": "radarr-key",
            "root_folder": "/movies",
        },
        "sonarr": {
            "url": "https://sonarr.example.com/api/",
            "api_key": "sonarr-key",
            "root_folder": "/tv",
        },
    }


def test_load_example_config_succeeds() -> None:
    """Ensure the repository's config.example.toml is valid and parses cleanly."""
    example_path = Path(__file__).resolve().parent.parent / "config.example.toml"
    cfg = load_config(example_path)

    assert isinstance(cfg, AppConfig)
    assert cfg.discord.token == "YOUR_DISCORD_BOT_TOKEN"
    assert cfg.discord.application_id == 123456789012345678
    assert cfg.discord.guild_id == 123456789012345678
    assert cfg.discord.notification_channel_id == 123456789012345678
    assert cfg.discord.admin_user_ids == (111111111111111111,)
    assert cfg.discord.admin_role_ids == ()
    assert cfg.radarr.url == "http://localhost:7878"
    assert cfg.radarr.root_folder == "/movies"
    assert cfg.radarr.quality_profile_id == 1
    assert cfg.sonarr.url == "http://localhost:8989"
    assert cfg.sonarr.root_folder == "/tv"
    assert cfg.approvals.require_for_requests is False
    assert cfg.approvals.require_for_deletions is True
    assert cfg.quotas.window_days == 7
    assert cfg.quotas.max_gb == 100.0
    assert cfg.quotas.max_requests == 10
    assert cfg.database.path == str(example_path.parent / "arrbot.db")
    assert cfg.logging.level == "INFO"
    assert cfg.logging.file is None
    assert cfg.polling.interval_seconds == 60


def test_example_config_lists_all_configurable_properties() -> None:
    """Ensure config.example.toml lists every TOML section and key from AppConfig."""
    example_path = Path(__file__).resolve().parent.parent / "config.example.toml"
    cfg = load_config(example_path)

    listed: dict[str, set[str]] = {}
    current_section: str | None = None
    for line in example_path.read_text(encoding="utf-8").splitlines():
        section_match = re.match(r"^\s*\[([a-z_]+)\]\s*$", line)
        if section_match:
            current_section = section_match.group(1)
            listed.setdefault(current_section, set())
            continue
        key_match = re.match(r"^\s*(?:#\s*)?([a-z_]+)\s*=", line)
        if key_match and current_section is not None:
            listed[current_section].add(key_match.group(1))

    expected = {
        section_field.name: {
            prop_field.name for prop_field in fields(getattr(cfg, section_field.name))
        }
        for section_field in fields(AppConfig)
    }

    assert listed == expected


def test_minimal_config_applies_defaults_and_normalizes(tmp_path: Path) -> None:
    """Omitted optional sections and keys should use documented defaults."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[discord]
token = "  my-token  "
application_id = 987654321098765432

[radarr]
url = "http://localhost:7878/"
api_key = "radarr-secret"
root_folder = "/movies"

[sonarr]
url = "http://localhost:8989/"
api_key = "sonarr-secret"
root_folder = "/tv"

[logging]
level = "debug"
""".strip(),
        encoding="utf-8",
    )

    cfg = load_config(config_file)

    assert cfg.discord.token == "my-token"
    assert cfg.discord.application_id == 987654321098765432
    assert cfg.discord.guild_id is None
    assert cfg.discord.notification_channel_id is None
    assert cfg.discord.admin_user_ids == ()
    assert cfg.discord.admin_role_ids == ()
    assert cfg.radarr.url == "http://localhost:7878"
    assert cfg.radarr.quality_profile_id == 1
    assert cfg.radarr.timeout_seconds == 15.0
    assert cfg.sonarr.url == "http://localhost:8989"
    assert cfg.approvals.require_for_requests is False
    assert cfg.approvals.require_for_deletions is False
    assert cfg.quotas.window_days == 7
    assert cfg.quotas.max_gb is None
    assert cfg.quotas.max_requests is None
    assert cfg.database.path == str(tmp_path / "arrbot.db")
    assert cfg.logging.level == "DEBUG"
    assert cfg.logging.file is None
    assert cfg.polling.interval_seconds == 60


def test_missing_file_raises_config_error(tmp_path: Path) -> None:
    with pytest.raises(ConfigError, match="Config file not found"):
        load_config(tmp_path / "does_not_exist.toml")


def test_invalid_toml_syntax_raises_config_error(tmp_path: Path) -> None:
    bad_file = tmp_path / "bad.toml"
    bad_file.write_text("[discord\ntoken = 'unclosed'", encoding="utf-8")

    with pytest.raises(ConfigError, match="Failed to read TOML config"):
        load_config(bad_file)


@pytest.mark.parametrize("section", ["discord", "radarr", "sonarr"])
def test_missing_required_section_raises(section: str) -> None:
    data = _minimal_valid_data()
    del data[section]

    with pytest.raises(ConfigError, match=f"\\[{section}\\]"):
        parse_config(data)


@pytest.mark.parametrize(
    ("section", "key"),
    [
        ("discord", "token"),
        ("discord", "application_id"),
        ("radarr", "url"),
        ("radarr", "api_key"),
        ("radarr", "root_folder"),
        ("sonarr", "url"),
        ("sonarr", "api_key"),
        ("sonarr", "root_folder"),
    ],
)
def test_missing_required_key_raises(section: str, key: str) -> None:
    data = _minimal_valid_data()
    del data[section][key]

    with pytest.raises(ConfigError, match=f"{section}\\.{key}"):
        parse_config(data)


@pytest.mark.parametrize(
    ("mutator", "expected_match"),
    [
        (lambda d: d["discord"].update({"token": "   "}), "discord\\.token"),
        (
            lambda d: d["discord"].update({"application_id": 0}),
            "discord\\.application_id",
        ),
        (
            lambda d: d["discord"].update({"application_id": "abc"}),
            "discord\\.application_id",
        ),
        (
            lambda d: d["discord"].update({"application_id": True}),
            "discord\\.application_id",
        ),
        (lambda d: d["discord"].update({"guild_id": 0}), "discord\\.guild_id"),
        (lambda d: d["discord"].update({"guild_id": True}), "discord\\.guild_id"),
        (lambda d: d["discord"].update({"admin_user_ids": "123"}), "admin_user_ids"),
        (lambda d: d["discord"].update({"admin_role_ids": [-5]}), "admin_role_ids"),
        (lambda d: d["radarr"].update({"url": "ftp://radarr:7878"}), "radarr\\.url"),
        (lambda d: d["sonarr"].update({"url": "not-a-url"}), "sonarr\\.url"),
        (lambda d: d["radarr"].update({"quality_profile_id": 0}), "quality_profile_id"),
        (lambda d: d["sonarr"].update({"timeout_seconds": -1}), "timeout_seconds"),
        (
            lambda d: d.update({"approvals": {"require_for_requests": "yes"}}),
            "require_for_requests",
        ),
        (lambda d: d.update({"quotas": {"window_days": 0}}), "quotas\\.window_days"),
        (lambda d: d.update({"quotas": {"window_days": -2}}), "quotas\\.window_days"),
        (lambda d: d.update({"quotas": {"window_days": True}}), "quotas\\.window_days"),
        (lambda d: d.update({"quotas": {"max_gb": False}}), "quotas\\.max_gb"),
        (lambda d: d.update({"quotas": {"max_gb": 0}}), "quotas\\.max_gb"),
        (lambda d: d.update({"quotas": {"max_gb": -0.5}}), "quotas\\.max_gb"),
        (lambda d: d.update({"quotas": {"max_requests": 0}}), "quotas\\.max_requests"),
        (lambda d: d.update({"quotas": {"max_requests": -2}}), "quotas\\.max_requests"),
        (
            lambda d: d.update({"quotas": {"max_requests": True}}),
            "quotas\\.max_requests",
        ),
        (lambda d: d.update({"database": {"path": ""}}), "database\\.path"),
        (lambda d: d.update({"logging": {"level": "TRACE"}}), "logging\\.level"),
        (
            lambda d: d.update({"polling": {"interval_seconds": -10}}),
            "interval_seconds",
        ),
    ],
)
def test_invalid_field_values_raise(mutator, expected_match: str) -> None:
    data = _minimal_valid_data()
    mutator(data)

    with pytest.raises(ConfigError, match=expected_match):
        parse_config(data)


@pytest.mark.parametrize("flag", ["require_for_requests", "require_for_deletions"])
def test_approvals_require_at_least_one_admin(flag: str) -> None:
    data = _minimal_valid_data()
    data["approvals"] = {flag: True}

    with pytest.raises(ConfigError, match="admin_user_ids"):
        parse_config(data)


def test_approvals_succeed_with_admin_role_only() -> None:
    data = _minimal_valid_data()
    data["discord"]["admin_role_ids"] = [987654321]
    data["approvals"] = {"require_for_requests": True, "require_for_deletions": True}

    cfg = parse_config(data)

    assert cfg.approvals.require_for_requests is True
    assert cfg.approvals.require_for_deletions is True
    assert cfg.discord.admin_role_ids == (987654321,)


def test_quotas_window_days_minus_one_disables_rolling_window() -> None:
    data = _minimal_valid_data()
    data["quotas"] = {"window_days": -1, "max_requests": 5}

    cfg = parse_config(data)

    assert cfg.quotas.window_days == -1
    assert cfg.quotas.effective_window_days is None
    assert cfg.quotas.effective_max_requests == 5
    assert cfg.quotas.effective_max_gb is None


def test_quotas_minus_one_disables_limits_and_no_aliasing() -> None:
    data = _minimal_valid_data()
    data["quotas"] = {
        "window_days": 7,
        "max_gb": -1,
        "max_requests": -1,
        "max_gb_per_window": 50.0,
        "max_requests_per_window": 2,
    }

    cfg = parse_config(data)

    assert cfg.quotas.max_gb == -1.0
    assert cfg.quotas.max_requests == -1
    assert cfg.quotas.effective_max_gb is None
    assert cfg.quotas.effective_max_requests is None


def test_database_path_relative_absolute_and_memory(tmp_path: Path) -> None:
    """Relative database.path resolves beside config; absolute and :memory: stay verbatim."""
    cfg_dir = tmp_path / "nested"
    cfg_dir.mkdir()
    config_file = cfg_dir / "config.toml"

    base_toml = """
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
"""

    config_file.write_text(
        base_toml + '\n[database]\npath = "state/custom.db"\n', encoding="utf-8"
    )
    assert load_config(config_file).database.path == str(
        cfg_dir / "state" / "custom.db"
    )

    abs_db = tmp_path / "absolute.db"
    config_file.write_text(
        base_toml + f'\n[database]\npath = "{abs_db}"\n', encoding="utf-8"
    )
    assert load_config(config_file).database.path == str(abs_db)

    config_file.write_text(
        base_toml + '\n[database]\npath = ":memory:"\n', encoding="utf-8"
    )
    assert load_config(config_file).database.path == ":memory:"


def test_default_config_and_db_paths_linux(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Default config lives in ~/.config/arrbot/config.toml (or XDG_CONFIG_HOME) with arrbot.db beside it."""
    monkeypatch.setattr("arrbot.config.sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    assert default_config_dir() == tmp_path / ".config" / "arrbot"
    assert default_config_path() == tmp_path / ".config" / "arrbot" / "config.toml"

    xdg_dir = tmp_path / "custom_xdg"
    monkeypatch.setenv("XDG_CONFIG_HOME", str(xdg_dir))
    assert default_config_dir() == xdg_dir / "arrbot"
    config_file = default_config_path()
    assert config_file == xdg_dir / "arrbot" / "config.toml"

    config_file.parent.mkdir(parents=True)
    config_file.write_text(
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

    cfg = load_config()
    assert cfg.database.path == str(xdg_dir / "arrbot" / "arrbot.db")


def test_cli_main_uses_default_config_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Running main() without --config creates default config from example when missing."""
    monkeypatch.setattr("arrbot.config.sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    exit_code = main([])

    assert exit_code == 0
    captured = capsys.readouterr()
    expected = tmp_path / ".config" / "arrbot" / "config.toml"
    assert expected.is_file()
    assert expected.read_text(encoding="utf-8") == example_config_path().read_text(
        encoding="utf-8"
    )
    assert "created" in captured.out.lower()
    assert str(expected) in captured.out


def test_cli_main_missing_alternate_config_prints_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Running main() with a missing --config path prints an error without creating it."""
    monkeypatch.setattr("arrbot.config.sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    missing_config = tmp_path / "custom_dir" / "config.toml"
    exit_code = main(["--config", str(missing_config)])

    assert exit_code == 1
    assert not missing_config.exists()
    assert not default_config_path().exists()
    captured = capsys.readouterr()
    assert "not found" in captured.out.lower()
    assert str(missing_config) in captured.out


def test_cli_main_loads_existing_default_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Running main() without --config loads an existing default config without overwriting it."""
    monkeypatch.setattr("arrbot.config.sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)

    cfg_path = default_config_path()
    cfg_path.parent.mkdir(parents=True)
    cfg_text = """
[discord]
token = "real-token"
application_id = 1234567890

[radarr]
url = "http://localhost:7878"
api_key = "rkey"
root_folder = "/movies"

[sonarr]
url = "http://localhost:8989"
api_key = "skey"
root_folder = "/tv"
""".strip()
    cfg_path.write_text(cfg_text, encoding="utf-8")

    ran_with: list[tuple[AppConfig, str]] = []

    class _FakeBot:
        def __init__(self, config: AppConfig) -> None:
            self._config = config

        def run(self, token: str, *, log_handler=None) -> None:
            ran_with.append((self._config, token))

    monkeypatch.setattr("arrbot.ArrBot", _FakeBot)

    exit_code = main([])

    assert exit_code == 0
    assert cfg_path.read_text(encoding="utf-8") == cfg_text
    assert len(ran_with) == 1
    assert ran_with[0][1] == "real-token"


def test_cli_main_missing_example_config_returns_error(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """If the example config template itself is missing, main() reports an error and exits 1."""
    monkeypatch.setattr("arrbot.config.sys.platform", "linux")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.delenv("XDG_CONFIG_HOME", raising=False)
    monkeypatch.setattr(
        "arrbot.config.example_config_path",
        lambda: tmp_path / "missing.example.toml",
    )

    exit_code = main([])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "example configuration file not found" in captured.out.lower()


@pytest.mark.parametrize(
    "exc",
    [
        discord.LoginFailure("Improper token has been passed."),
        DiscordConnectionError("application_id mismatch"),
        OSError("Network is unreachable"),
    ],
)
def test_cli_main_exits_nonzero_on_discord_connection_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    exc: Exception,
) -> None:
    """Startup Discord connection failures should log, print an error, and exit 1."""
    cfg_path = tmp_path / "config.toml"
    cfg_path.write_text(
        """
[discord]
token = "bad-token"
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

    class _FailingBot:
        def __init__(self, config: AppConfig) -> None:
            self._config = config

        def run(self, token: str, *, log_handler=None) -> None:
            raise exc

    monkeypatch.setattr("arrbot.ArrBot", _FailingBot)

    exit_code = main(["--config", str(cfg_path)])

    assert exit_code == 1
    captured = capsys.readouterr()
    assert "discord connection error" in captured.out.lower()


def test_arrbot_config_dir_and_example_override_and_relative_log_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ARRBOT_CONFIG_DIR, ARRBOT_EXAMPLE_CONFIG, and relative logging.file resolve cleanly."""
    config_dir = tmp_path / "docker_config"
    custom_example = tmp_path / "custom.example.toml"
    custom_example.write_text("# custom template\n", encoding="utf-8")

    monkeypatch.setenv("ARRBOT_CONFIG_DIR", str(config_dir))
    monkeypatch.setenv("ARRBOT_EXAMPLE_CONFIG", str(custom_example))

    assert default_config_dir() == config_dir
    assert default_config_path() == config_dir / "config.toml"
    assert example_config_path() == custom_example

    assert main([]) == 0
    created_cfg = config_dir / "config.toml"
    assert created_cfg.is_file()
    assert created_cfg.read_text(encoding="utf-8") == "# custom template\n"

    # Relative logging.file resolves against config_dir, absolute path stays intact
    cfg = parse_config(
        {
            "discord": {"token": "t", "application_id": 123},
            "radarr": {
                "url": "http://radarr:7878",
                "api_key": "rk",
                "root_folder": "/movies",
            },
            "sonarr": {
                "url": "http://sonarr:8989",
                "api_key": "sk",
                "root_folder": "/tv",
            },
            "logging": {"file": "logs/arrbot.log"},
        },
        config_dir=config_dir,
    )
    assert cfg.logging.file == str(config_dir / "logs" / "arrbot.log")

    abs_log = str(tmp_path / "abs.log")
    cfg_abs = parse_config(
        {
            "discord": {"token": "t", "application_id": 123},
            "radarr": {
                "url": "http://radarr:7878",
                "api_key": "rk",
                "root_folder": "/movies",
            },
            "sonarr": {
                "url": "http://sonarr:8989",
                "api_key": "sk",
                "root_folder": "/tv",
            },
            "logging": {"file": abs_log},
        },
        config_dir=config_dir,
    )
    assert cfg_abs.logging.file == abs_log


def test_discord_alerts_channel_id_optional_and_validated(tmp_path: Path) -> None:
    base = {
        "discord": {
            "token": "t",
            "application_id": 123,
            "alerts_channel_id": 55555,
        },
        "radarr": {
            "url": "http://radarr:7878",
            "api_key": "rk",
            "root_folder": "/movies",
        },
        "sonarr": {"url": "http://sonarr:8989", "api_key": "sk", "root_folder": "/tv"},
    }
    cfg = parse_config(base, config_dir=tmp_path)
    assert cfg.discord.alerts_channel_id == 55555

    base["discord"]["alerts_channel_id"] = -1
    with pytest.raises(ConfigError, match="discord\\.alerts_channel_id"):
        parse_config(base, config_dir=tmp_path)


def test_discord_deletion_request_channel_id_optional_and_validated(
    tmp_path: Path,
) -> None:
    base = {
        "discord": {
            "token": "t",
            "application_id": 123,
            "deletion_request_channel_id": 66666,
        },
        "radarr": {
            "url": "http://radarr:7878",
            "api_key": "rk",
            "root_folder": "/movies",
        },
        "sonarr": {"url": "http://sonarr:8989", "api_key": "sk", "root_folder": "/tv"},
    }
    cfg = parse_config(base, config_dir=tmp_path)
    assert cfg.discord.deletion_request_channel_id == 66666

    base["discord"]["deletion_request_channel_id"] = -1
    with pytest.raises(ConfigError, match="discord\\.deletion_request_channel_id"):
        parse_config(base, config_dir=tmp_path)
