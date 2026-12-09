"""Unit tests for TOML configuration loading and validation."""

from pathlib import Path
import pytest

from arrbot.config import AppConfig, ConfigError, load_config, parse_config


def _minimal_valid_data() -> dict:
    return {
        "discord": {
            "token": "bot-token-123",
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
    assert cfg.quotas.max_gb_per_window == 100.0
    assert cfg.quotas.max_requests_per_window == 10
    assert cfg.database.path == "arrbot.db"
    assert cfg.logging.level == "INFO"
    assert cfg.logging.file is None
    assert cfg.polling.interval_seconds == 60


def test_minimal_config_applies_defaults_and_normalizes(tmp_path: Path) -> None:
    """Omitted optional sections and keys should use documented defaults."""
    config_file = tmp_path / "config.toml"
    config_file.write_text(
        """
[discord]
token = "  my-token  "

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
    assert cfg.quotas.max_gb_per_window is None
    assert cfg.quotas.max_requests_per_window is None
    assert cfg.database.path == "arrbot.db"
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
        (lambda d: d["discord"].update({"guild_id": 0}), "discord\\.guild_id"),
        (lambda d: d["discord"].update({"guild_id": True}), "discord\\.guild_id"),
        (lambda d: d["discord"].update({"admin_user_ids": "123"}), "admin_user_ids"),
        (lambda d: d["discord"].update({"admin_role_ids": [-5]}), "admin_role_ids"),
        (lambda d: d["radarr"].update({"url": "ftp://radarr:7878"}), "radarr\\.url"),
        (lambda d: d["sonarr"].update({"url": "not-a-url"}), "sonarr\\.url"),
        (lambda d: d["radarr"].update({"quality_profile_id": 0}), "quality_profile_id"),
        (lambda d: d["sonarr"].update({"timeout_seconds": -1}), "timeout_seconds"),
        (lambda d: d.update({"approvals": {"require_for_requests": "yes"}}), "require_for_requests"),
        (lambda d: d.update({"quotas": {"window_days": 0}}), "quotas\\.window_days"),
        (lambda d: d.update({"quotas": {"max_gb_per_window": False}}), "max_gb_per_window"),
        (lambda d: d.update({"quotas": {"max_requests_per_window": 0}}), "max_requests_per_window"),
        (lambda d: d.update({"database": {"path": ""}}), "database\\.path"),
        (lambda d: d.update({"logging": {"level": "TRACE"}}), "logging\\.level"),
        (lambda d: d.update({"polling": {"interval_seconds": -10}}), "interval_seconds"),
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
