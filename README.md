# arrbot

A discord bot for requesting and managing media on [sonarr](https://github.com/sonarr/sonarr) and [radarr](https://github.com/radarr/radar).

Set request limits, remove requests, approve or deny requests, share requests with friends - the works!

This bot draws heavy inspiration from the [requestrr](https://github.com/thomst08/requestrr) project, and folds in
several features inspired by [overseerr](https://github.com/sct/overseerr).

# Features

- Request movies & TV series on Sonar & Radarr
- Channel notifications for completed downloads
- Channel notifications for deleted items
- Configurable approval requirements for requests and deletions
- Media issue reporting to Admins
- User request tracking & quotas
    - Limit total GB and/or request count, with an optional rolling day window
- Admins can view per-user request counts and GB totals
- Delete items from Discord


# Commands

### For Server Members

Send a request to Radarr or Sonarr, or request something already on there, adding it to your library of requests!
```bash
/request <tv|movie> <name>
```

Remove your request, deleting the item if no active requests remain!
```bash
/remove <tv|movie> <name>
```

Report media issues to Admins!
```bash
/report <tv|movie> <name> <issue>
```

View your library of requests & filter by status!
```bash
/library [status?]
```

### For Admins

View user request counts and GB totals.
```bash
/users [user?] [all_time?]
```

Delete a movie, TV series or season, directly from the library, regardless of active requests.
```bash
/delete <tv|movie> <name>
```

Resolve a report.
```bash
/resolve <report_id> [note]
```

Sync Discord User IDs to Sonarr & Radarr, or items on Sonarr & Radarr, and load those items
as requests into arrbot.
```bash
/sync <movie|tv>
```

# Installing and Configuring

## Prerequisites

- Python 3.12 or newer
- [`uv`](https://docs.astral.sh/uv/) (recommended) or `pip`
- Running Radarr and Sonarr instances with API access
- A Discord bot application ID and token (from the Discord Developer Portal, with the `bot` and `applications.commands` scopes)

## Installation

1. Clone the repository and enter the directory:
```bash
git clone <repository-url>
cd arrbot
```

2. Install dependencies with `uv`:
```bash
uv sync
```

## Configuration

1. Copy the example configuration file to your application configuration directory:
   - **Linux**: `~/.config/arrbot/config.toml` (or `$XDG_CONFIG_HOME/arrbot/config.toml`)
   - **macOS**: `~/Library/Application Support/arrbot/config.toml`
   - **Windows**: `%APPDATA%\arrbot\config.toml`

   For example, on Linux:
```bash
mkdir -p ~/.config/arrbot
cp config.example.toml ~/.config/arrbot/config.toml
```

2. Edit the configuration file with your Discord, Radarr, and Sonarr settings:

- **`[discord]`** (required):
  - `token`: Your Discord bot token.
  - `application_id`: Your Discord application ID (numeric snowflake from the Discord Developer Portal).
  - `guild_id` *(optional)*: Discord server ID for instant guild-scoped slash command syncing (omit to sync globally).
  - `notification_channel_id` *(optional)*: Channel ID for download completion and deletion notifications, and DM notification fallbacks.
  - `admin_channel_id` *(optional)*: Channel ID where admin `/report` alerts and request/deletion approval prompts are sent (falls back to DMing `admin_user_ids` when unset or unreachable).
  - `admin_user_ids` *(optional)*: List of Discord user IDs with admin permissions.
  - `admin_role_ids` *(optional)*: List of Discord role IDs with admin permissions. Admin slash commands (`/sync`, `/delete`, `/users`, `/resolve`) default to Discord `Administrator` visibility in the `/` menu so non-admins cannot see them; if any configured admin lacks Discord's `Administrator` permission, grant access via Discord **Server Settings -> Integrations -> arrbot**.
- **`[radarr]`** and **`[sonarr]`** *(at least one required; omit the unused section to disable it — when only one is configured, slash commands omit the `<movie|tv>` subcommand label)*:
  - `url`: Base `http://` or `https://` URL for your Radarr/Sonarr instance.
  - `api_key`: API key from Radarr/Sonarr (**Settings -> General**).
  - `root_folder`: Root media folder path configured in Radarr/Sonarr (e.g. `"/movies"`, `"/tv"`).
  - `quality_profile` *(optional, default `"1"`)*: Quality profile name (or numeric ID fallback) to assign to new requests.
  - `request_label` *(optional, default `"movie"` for `[radarr]`, `"tv"` for `[sonarr]`)*: Slash-command subcommand label for this instance (e.g., `"4k"`, `"hdtv"`). Must be 1–32 lowercase alphanumeric/`-`/`_` characters and differ between `[radarr]` and `[sonarr]`.
  - `timeout_seconds` *(optional, default `15.0`)*: API request timeout in seconds.
- **`[approvals]`** *(optional)*:
  - `require_for_requests` *(default `false`)*: Require admin approval before adding requested media.
  - `require_for_deletions` *(default `false`)*: Require admin approval before deleting media.
  - When either flag is `true`, at least one entry in `discord.admin_user_ids` or `discord.admin_role_ids` is required.
- **`[quotas]`** *(optional)*:
  - `window_days` *(default `7`)*: Rolling window duration in days. Set to `-1` to disable the rolling window and count all requests still linked to the user.
  - `max_gb` *(optional)*: Maximum total GB a user may request within the window (or total linked GB when `window_days = -1`). Set to `-1` or omit to disable.
  - `max_requests` *(optional)*: Maximum number of requests a user may make within the window (or total linked requests when `window_days = -1`). Set to `-1` or omit to disable.
  - `weighted_requests` *(default `false`)*: When `true`, weight each request's count and GB contribution by `1 / distinct_user_requests`, where `distinct_user_requests` is the number of distinct users with a counted request on that item.
- **`[database]`** *(optional)*:
  - `path` *(optional)*: Path to the SQLite database file. Defaults to `arrbot.db` in the same directory as the configuration file (e.g. `~/.config/arrbot/arrbot.db` on Linux). Relative paths are resolved relative to the configuration file's directory.
- **`[logging]`** *(optional)*:
  - `level` *(default `"INFO"`)*: Log level (`DEBUG`, `INFO`, `WARNING`, `ERROR`, or `CRITICAL`).
  - `file` *(optional)*: File path to write logs to in addition to stderr. Relative paths are resolved relative to the configuration file's directory.
- **`[polling]`** *(optional)*:
  - `interval_seconds` *(default `60`)*: Interval in seconds for polling Radarr and Sonarr queues/history.
- **`[text]`** *(optional)*:
  - **`[text.commands]`**: Override the registered Discord slash-command names (`request`, `remove`, `report`, `library`, `help`, `users`, `sync`, `delete`, `resolve`). Each must be 1–32 lowercase alphanumeric/`-`/`_` characters and all names must be unique.
  - **`[text.help]`**: Override `/help` headings (`title`, `library_section`, `info_section`, `admin_section`) and command descriptions (`request`, `remove`, `report`, `library`, `help`, `users`, `sync`, `delete`, `resolve`). `%s` in `title` is replaced with the bot's display name.
  - **`[text.hint]`**: Override Discord slash-command descriptions and parameter hints (e.g., `request`, `request_tv`, `request_tv_name`, `request_movie`, `request_movie_name`, `sync`, `sync_tv`, `sync_movie`, `remove`, `remove_tv`, `remove_tv_name`, `remove_movie`, `remove_movie_name`, `delete`, `delete_tv`, `delete_tv_name`, `delete_movie`, `delete_movie_name`, `report`, `report_movie`, `report_movie_name`, `report_movie_issue`, `report_tv`, `report_tv_name`, `report_tv_issue`, `resolve`, `resolve_report_id`, `resolve_note`, `help`, `library`, `library_status`, `users`, `users_user`, `users_all_time`). Hints must be 1–100 characters.

## Running

Start the bot using the default configuration file (`~/.config/arrbot/config.toml` on Linux):
```bash
uv run arrbot
```

On startup, `arrbot` verifies its connection to Discord and `application_id`, exiting if the connection fails. Once connected, it logs the OAuth2 Discord invite URL with the required permissions (`View Channel`, `Send Messages`, `Embed Links`, `Use Application Commands`) and scopes (`bot`, `applications.commands`) so you can add the bot to your server.

Or specify a custom config path (the default database location will be alongside that file):
```bash
uv run arrbot --config /path/to/config.toml
```

## Running with Docker Compose

You can run the pre-built `arrbot` image from GitHub Container Registry (`ghcr.io/henry-oberholtzer/arrbot:latest`) using Docker Compose with configuration and SQLite state persisted in an external `./config` directory.

Create a `compose.yaml` (or use the repository's [docker-compose.yml](docker-compose.yml):

```yaml
services:
  arrbot:
    image: ghcr.io/henry-oberholtzer/arrbot:latest
    container_name: arrbot
    restart: unless-stopped
    environment:
      PUID: ${PUID:-1000}
      PGID: ${PGID:-1000}
      TZ: ${TZ:-UTC}
    volumes:
      - ./config:/config
    extra_hosts:
      - "host.docker.internal:host-gateway"
```

1. Start the container once to generate `./config/config.toml` from `config.example.toml` (or copy `config.example.toml` to `./config/config.toml` beforehand):
```bash
docker compose up -d
```

2. Edit `./config/config.toml` with your Discord, Radarr, and Sonarr settings.
   - Inside Docker, `localhost` refers to the `arrbot` container itself:
     - **Host-local Radarr/Sonarr**: use `http://host.docker.internal:7878` and `http://host.docker.internal:8989` (enabled via `extra_hosts` in `compose.yaml`).
     - **Sibling containers on a shared Docker network**: attach the external network in `compose.yaml` and use service names (e.g., `http://radarr:7878`, `http://sonarr:8989`).
     - **Remote / external LAN or WAN URLs**: standard bridge networking provides outbound internet and LAN access for Discord and remote `http(s)://` *arr URLs.
   - Set `PUID` and `PGID` (default `1000`) and `TZ` (default `UTC`) in your environment or `.env` file if your host `./config` folder requires a specific UID/GID.

3. Start or restart the bot and inspect logs (to upgrade later, run `docker compose pull && docker compose up -d`):
```bash
docker compose up -d
docker compose logs -f arrbot
```

## Development Tasks

`poethepoet` (`poe`) is configured in `pyproject.toml` for running tests, linting, and formatting:

```bash
# Run the full test suite with coverage
uv run poe test

# Lint and check formatting
uv run poe lint
uv run poe format-check

# Format code (and auto-fix safe lint issues)
uv run poe format
uv run poe lint-fix

# Run lint, format check, and tests together
uv run poe check
```

## Thanks

Thank you to the developers of [requestrr](https://github.com/thomst08/requestrr) and [overseerr](https://github.com/sct/overseerr) for the inspiration & great applications!

Thank you the developers of [sonarr](https://github.com/sonarr/sonarr) and [radarr](https://github.com/radarr/radarr) & [discord.py](https://github.com/rapptz/discord.py) which this would not exist without.

## AI Disclosure

AI development tools were used in the creation of this application, but all code remains vetted by the maintainer of this repository.
