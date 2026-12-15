# AGENTS.md

Guidance for AI coding agents working in the `arrbot` repository.

## Project Overview

`arrbot` is an async Python 3.12+ Discord bot for requesting, tracking, and managing movies (**Radarr**) and TV series (**Sonarr**). It provides Discord slash commands, interactive preview/confirmation UI views, optional admin approval workflows, rolling-window per-user quotas, local SQLite persistence, and background download-completion polling.

Core stack:
- **Python**: `>=3.12` (`.python-version` pins `3.12`)
- **Package/build manager**: `uv` with `uv_build` (`src/` layout)
- **Discord**: `discord.py` (`discord-py>=2.7.1`, `discord.app_commands`, `discord.ext.commands`, `discord.ext.tasks`)
- ***arr API clients**: `pyarr` (`AsyncRadarr`, `AsyncSonarr`) + `httpx`
- **Persistence**: `aiosqlite` (SQLite)
- **Testing**: `pytest` + `pytest-asyncio` + `pytest-cov` (90% minimum coverage enforced via `addopts`)

## Common Commands

```bash
# Install / sync dependencies
uv sync

# Run the full test suite (enforces >= 90% coverage via pytest-cov)
uv run poe test

# Run lint / format checks / all checks
uv run poe lint
uv run poe format-check
uv run poe check

# Run a specific test file or test case (pass --no-cov to bypass the 90% total coverage gate on subsets)
uv run pytest --no-cov tests/test_bot.py -k "test_name"

# Run the bot (uses platform default config path, e.g. ~/.config/arrbot/config.toml on Linux)
uv run arrbot

# Run the bot with an explicit config file
uv run arrbot --config /path/to/config.toml
```

Notes:
- `pyproject.toml` sets `asyncio_mode = "auto"` and `asyncio_default_fixture_loop_scope = "function"`, so async tests are written as `async def test_...` without needing `@pytest.mark.asyncio`.
- `poethepoet` (`poe`) and `ruff` are configured in `pyproject.toml` (`uv run poe lint`, `uv run poe format`, `uv run poe format-check`, `uv run poe test`, `uv run poe check`). No static type checker is currently configured, so preserve clean typing manually.

## Repository Structure

```text
.
├── AGENTS.md                   # This file
├── README.md                   # User-facing features, config docs, and open TODOs
├── Dockerfile                  # Multi-stage production container image build
├── docker-compose.yml          # Docker Compose setup mounting ./config:/config
├── docker-entrypoint.sh        # PUID/PGID permission setup and privilege drop
├── .dockerignore               # Excludes tests, VCS, caches, and local configs from image
├── config.example.toml         # Annotated example TOML configuration
├── pyproject.toml              # Project metadata, dependencies, pytest config
├── uv.lock                     # Locked dependency graph
├── src/arrbot/
│   ├── __init__.py             # CLI entry point (main), --config arg, startup config creation
│   ├── config.py               # TOML config loading & validation into frozen dataclasses
│   ├── db/                     # Async SQLite Database repository, schema, enums, and record models
│   ├── arr_service/            # Async wrapper around pyarr AsyncRadarr/AsyncSonarr
│   ├── bot/                    # ArrBot(commands.Bot), slash commands, lifecycle, request/delete flows
│   ├── views/                  # Discord UI Views/Selects & embed builders for requests/deletions
│   ├── approvals/              # ApprovalWorkflow & persistent ApprovalView button handlers
│   ├── poller/                 # DownloadPoller background loop & completion notifications
│   ├── quotas.py               # QuotaService rolling-window count/GB evaluation & summaries
│   ├── permissions.py          # is_admin() check against configured user/role IDs
│   ├── discord_notify.py       # Channel & DM notification helpers with fallback logic
│   └── logger.py               # Timestamped logger configuration & structured audit/error logs
└── tests/
    ├── approvals/              # Split approval workflow tests
    ├── arr_service/            # Split Radarr/Sonarr service tests
    ├── bot/                    # Split bot command, lifecycle, and UI flow tests
    ├── config/                 # Split config parsing and CLI tests
    ├── db/                     # Split SQLite repository and migration tests
    ├── poller/                 # Split background poller tests
    ├── quotas/                 # Split quota evaluation and command tests
    ├── test_logger.py
    └── test_views.py
```

## Architecture & Module Responsibilities

### Configuration (`src/arrbot/config.py`)
- Uses stdlib `tomllib` to parse TOML into frozen, slotted dataclasses (`AppConfig` and section configs: `DiscordConfig`, `ArrServiceConfig`, `ApprovalsConfig`, `QuotasConfig`, `DatabaseConfig`, `LoggingConfig`, `PollingConfig`).
- Validation errors raise `ConfigError` (a `ValueError` subclass).
- Relative `database.path` and `logging.file` values are resolved relative to the config file's parent directory (`:memory:` is preserved for `database.path`).
- `ARRBOT_CONFIG_DIR` and `ARRBOT_EXAMPLE_CONFIG` environment variables override `default_config_dir()` and `example_config_path()` (used by the Docker image to target `/config`).
- `[quotas]` supports `-1` to disable `window_days`, `max_gb`, or `max_requests`. **Always read `QuotasConfig.effective_window_days`, `effective_max_gb`, and `effective_max_requests`** rather than the raw fields so `-1` is normalized to `None`.

### Persistence (`src/arrbot/db/`)
- `Database` (`db/base.py` + domain query mixins in `db/requests.py`, `db/approvals.py`, `db/reports.py`, `db/quotas.py`, re-exported from `db/__init__.py`) wraps an `aiosqlite.Connection` and supports `async with Database(path) as db:`.
- Three tables: `media_requests`, `pending_approvals`, and `media_reports`.
- `initialize()` runs `SCHEMA_SQL` (`CREATE TABLE IF NOT EXISTS ...`) via `ensure_schema()` in `db/schema.py` and performs additive `PRAGMA table_info` column checks (e.g., adding `poster_url` if absent). Keep migrations idempotent.
- Domain states (`db/models.py`) use `StrEnum`: `RequestStatus`, `ApprovalActionType`, `ApprovalStatus`, `ReportStatus`.
- Quota-excluded statuses are centralized in `NON_QUOTA_STATUSES` (`REJECTED`, `CANCELLED`, `FAILED`, `DELETED`, `PENDING_DELETION`). Active states are in `ACTIVE_REQUEST_STATUSES`.
- All timestamps are persisted as UTC strings (`_UTC_FORMAT = "%Y-%m-%dT%H:%M:%S.%fZ"`) via `_utc_now()`, `_format_dt()`, and `_parse_dt()`. Methods accept optional `now`/`created_at`/`updated_at`/`decided_at` arguments for deterministic testing.

### *arr Integration (`src/arrbot/arr_service/`)
- `media_type` is strictly `"movie"` (Radarr, external ID is `tmdbId`) or `"tv"` (Sonarr, external ID is `tvdbId`). Normalize/validate via `_validate_media_type()`.
- **Radarr / Sonarr Feature Parity**: Maintain feature parity between Radarr and Sonarr to the extent reasonable (e.g., requester Discord ID tagging, multi-user request merging, duplicate checks, status reporting, and approval/deletion workflows). Shared behavior belongs in unified methods parameterized by `media_type` rather than Radarr-only or Sonarr-only implementations.
- `ArrService` (`arr_service/__init__.py`, composed from `base.py`, `library.py`, `tags.py`, `seasons.py`) wraps `AsyncRadarr` and `AsyncSonarr` (injectable via `radarr_client` and `sonarr_client` kwargs for testing) and translates raw API dicts (`normalizers.py`) into frozen DTOs (`models.py`): `MediaSearchResult`, `LibraryItem`, `QueueItem`, `HistoryItem`, `DuplicateCheckResult`, `StatusOverview`.
- External API errors (`PyarrError`, `httpx.HTTPError`, `ValueError`, `TypeError`, `KeyError`) are caught in `_call()`, logged via `log_api_error()`, and raised as `ArrServiceError` (or `DuplicateMediaError` for duplicates).

### Bot & Slash Commands (`src/arrbot/bot/`)
- `ArrBot(commands.Bot)` (`bot/__init__.py`, composed from `base.py`, `commands.py`, `requests.py`, `deletion.py`, `deletion_helpers.py`, `status.py`, `sync.py`, `reports.py`) wires together `Database`, `ArrService`, `QuotaService`, `ApprovalWorkflow`, and `DownloadPoller`. Accepts injected `db`, `arr`, `approval_dispatcher`, and `intents` for unit testing.
- Registered slash commands:
  - `/request movie <name>`, `/request tv <name>`
  - `/sync movie` (admin-only), `/sync tv` (admin-only)
  - `/remove movie <name>`, `/remove tv <name>` (available to all users and admins with identical scoping; removes/cancels the caller's own request and deletes from Radarr/Sonarr only if no other requests persist)
  - `/delete movie <name>`, `/delete tv <name>` (admin-only; deletes a movie or TV series/season from the Radarr/Sonarr library regardless of active requests)
  - `/report movie <name> <issue>`, `/report tv <name> <issue>` (alerts `admin_channel_id` with admin mentions or falls back to admin DMs)
  - `/resolve <report_id> [note]` (admin-only; updates the alert embed and notifies the reporter via DM with `notification_channel_id` fallback)
  - `/status`
  - `/help` (omits admin commands for non-admins)
  - `/me [status]`, `/users [user] [all_time]` (admin-only)
  - All admin-only top-level commands/groups (`/sync`, `/delete`, `/users`, `/resolve`) set `default_permissions=discord.Permissions(administrator=True)` so Discord hides them from non-admins in the `/` menu, in addition to runtime `is_admin(...)` enforcement.
- **Request lifecycle nuances**:
  - Multi-user requests are supported: if media is already in the library without files or actively downloading, a second requester can attach a new `MediaRequest` (`PENDING` or `DOWNLOADING`) without duplicating the *arr entry.
  - `_reconcile_completed_requests()` checks Radarr/Sonarr when a `COMPLETED` DB row exists; if the media was removed externally, it marks the stale DB row `DELETED` so the item can be re-requested.
  - When `max_requests` is reached, `QuotaService` allows the request if the user has deleted (`DELETED` or `PENDING_DELETION`) a request since their last active request; otherwise, the request is blocked and the user is told to delete a request first. When `max_gb` is configured, requests are blocked once current usage reaches or exceeds `max_gb` until deletions bring usage below the limit.

### UI Views, Approvals, Notifications, & Polling
- `src/arrbot/views/`: Interactive `discord.ui.View` components (`media_confirm.py`, `request_views.py`) and embed builders (`embeds.py`). Always guard callbacks with `_reject_unauthorized(interaction, requester_id)`.
- `src/arrbot/approvals/`: `ApprovalWorkflow` (`workflow.py`), execution helpers (`executor.py`), and persistent `ApprovalView` (`view.py`, `timeout=None`, deterministic `custom_id=f"arrbot:approval:{approval_id}:approve|deny"`). `restore_pending_views()` re-registers views during `ArrBot.setup_hook()`. Request and deletion approvals dispatch to `admin_channel_id` (falling back to admin DMs).
- `src/arrbot/poller/`: `DownloadPoller` (`poller.py`, with `helpers.py` and `notifications.py`) runs a `discord.ext.tasks.loop` to inspect active requests against queue, library (`has_file`), and `downloadFolderImported` history. Groups completed requests by `(media_type, external_id)` so multi-user requests trigger one combined notification.
- `src/arrbot/discord_notify.py`: `notify_user` / `notify_users` handle channel-first (`prefer_channel=True`, e.g., completions) vs. DM-first (`prefer_channel=False`, e.g., approval decisions) delivery with automatic fallback.

## Code Conventions

- **Imports & Future Annotations**: Start every Python module (including tests) with `from __future__ import annotations`. Group imports as: stdlib, third-party, then `arrbot.*`.
- **Typing**: Annotate all function signatures, return types, and class attributes using Python 3.12 style (`X | Y`, `Sequence`, `Callable`, `Awaitable`).
- **Data Models**: Use `@dataclass(frozen=True, slots=True)` for config structs, database records, and normalized service DTOs. Use `StrEnum` for persisted string enums.
- **Keyword-Only Arguments**: Prefer keyword-only parameters (`*`) on constructors, service methods, DB writes/filters, and logging helpers to keep call sites explicit.
- **Docstrings & Comments**: Include concise module docstrings and one-line (or brief multi-line) docstrings on classes and public functions/methods. Keep comments focused on non-obvious invariants or edge cases.
- **Error Handling**: Catch library-specific exceptions at layer boundaries and raise domain exceptions (`ConfigError`, `DatabaseError`, `ArrServiceError`, `DuplicateMediaError`, `DiscordConnectionError`). Never swallow unexpected errors silently without logging via `log_api_error()`.
- **Logging**: Use `arrbot.logger.get_logger("<submodule>")` and structured event helpers (`log_media_request`, `log_media_deletion`, `log_approval_decision`, `log_api_error`) rather than `print()`. Only `src/arrbot/__init__.py` prints user-facing CLI startup/config messages. Never log tokens or API keys.
- **Discord Interaction & Embed Limits**:
  - Use `_send_interaction_message()` and `_edit_or_send()` in `arrbot/bot/messaging.py` so deferred vs. unresponded interactions and optional `delete_after` timers behave consistently.
  - Keep `discord.SelectOption` lists to at most 25 items and truncate labels/descriptions to 100 chars (`_truncate`).
  - Keep embed titles <= 256 chars, field values <= 1024 chars (`_chunk_lines`), and paginate multi-embed responses within Discord's total character/field budgets (`_build_requests_embeds`).
  - Only pass `http://` or `https://` URLs (`is_http_url`) to `embed.set_image()`.

## Testing Conventions

- Mirror source modules with `tests/test_<module>.py` or `tests/<package>/test_<feature>.py`.
- Keep tests completely offline and deterministic:
  - Mock Discord `Interaction`, `Bot`, `User`, `Guild`, and `pyarr` clients with `unittest.mock.AsyncMock` / `MagicMock` and `types.SimpleNamespace`.
  - Use `pytest`'s `tmp_path` fixture for real isolated SQLite databases (`async with Database(tmp_path / "...")`).
  - Pass explicit `datetime(..., tzinfo=timezone.utc)` values when testing rolling quota windows or timestamps.
- Always run `uv run pytest` after making changes and verify all tests pass.
