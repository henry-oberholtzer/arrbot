# arrbot

Discord bot for requesting and managing media on your "arr" stack.

# Features

- Request TV & Movie Series (Sonarr)
```
/request tv [NAME]
/request movies [NAME]
```
- Delete TV & Movies Series (Sonarr)
```
/delete tv [NAME]
/delete movie [NAME]
```
- View status of requests, including incomplete and complete (Sonarr & Radarr)
```
/status
```
- Remove incomplete requests (Sonarr & Radarr)
```
/request
```

- Notifications for completed downloads
- Discord Admin Approval
    - Set actions from users to be approved by designed admin users
    - Admin approval for deletion
    - Admin approval for requests
- User request tracking
    - Set limits for either number of GB of requests in a certain window of time
    - View number of requests each user makes
    - Users can query their requests and their status

# Implementation Plan

Testing should be implemented alongside each step below rather than deferred to the end:

- Set up environment with `uv` package manager:
    - `discord.py` (Discord bot and slash command library)
    - `pyarr` (Sonarr & Radarr API bindings)
    - `aiosqlite` / `sqlite3` (local persistence for requests, approvals, and quotas)
    - `pytest` & `pytest-asyncio` (unit and integration testing)
    - Verify test runner setup with an initial smoke test

- Set up config
    - Using `.toml` (with a template `config.example.toml` and validation on startup)
    - Discord bot token, guild ID, notification channel, and designated admin user/role IDs
    - API URLs and API keys for Radarr and Sonarr, plus default root folders and quality profiles
    - Approval policy flags (require admin approval for requests and/or deletions)
    - User quota settings (max GB and/or request count within a configurable rolling time window)
    - Tests: validate `.toml` loading, defaults, and missing/invalid config error handling

- Set up logging
    - All logs should be timestamped
    - Errors and API failures should be logged
    - Requests, deletions, and admin approval decisions should be logged with user and media metadata
    - Tests: verify timestamped log formatting and that request, approval, and error events emit expected log records

- Set up database & state persistence
    - Store media requests (Discord user ID, media type, Radarr/Sonarr/TMDB/TVDB IDs, title, size in GB, status, timestamps)
    - Track pending admin approval actions (requests and deletions awaiting review)
    - Support querying request history, counts, and cumulative GB per user over the configured window
    - Tests: verify schema initialization, CRUD operations, approval state updates, and rolling-window aggregation queries against an isolated test database

- Implement Radarr & Sonarr service layer (`pyarr`)
    - Search movies (Radarr) and TV series (Sonarr) by name and normalize results for Discord display
    - Check existing library items and active download queues to avoid duplicate requests
    - Submit add-media requests and delete-media actions (including file cleanup rules)
    - Query active queue / history for complete and incomplete statuses and remove/cancel incomplete downloads
    - Tests: unit test search normalization, duplicate detection, add/delete calls, queue filtering, and API error handling using mocked `pyarr` clients

- Build Discord bot & slash commands (`discord.py`)
    - Bot setup, command tree syncing, global error handling, and admin permission checks
    - `/request tv [NAME]` & `/request movies [NAME]`: search media, present interactive selection UI (select menu/buttons), validate quotas, and either queue for approval or submit to Sonarr/Radarr
    - `/delete tv [NAME]` & `/delete movie [NAME]`: search existing library, confirm target, and route through admin approval or execute deletion
    - `/status`: display incomplete and completed requests from Sonarr/Radarr, plus user-specific request status and quota usage
    - Incomplete request removal command/flow: list a user's (or admin-selected) incomplete/pending requests and remove them from the queue/database
    - Tests: verify command routing, argument handling, permission checks, and interactive UI callbacks with mocked Discord interactions and service calls

- Implement admin approval workflow
    - Route restricted request/delete actions to designated admin users (via admin channel or DM) with Approve/Deny buttons
    - Persist pending actions across restarts and update request status once approved or denied
    - Execute the approved Sonarr/Radarr action and notify the requesting user of the outcome
    - Tests: verify approve/deny flows, unauthorized click rejection, persisted state transitions, and downstream service execution

- Implement user tracking & quota enforcement
    - Calculate rolling-window GB usage and request counts before accepting new requests
    - Provide commands/views for users to check their own requests and admins to inspect per-user totals
    - Tests: verify quota boundary conditions (under/at/over limit, window expiration) and per-user/admin query outputs

- Add background polling & notifications
    - Periodic background task (`discord.ext.tasks`) polling Radarr and Sonarr queues/histories
    - Transition tracked requests from pending/downloading to completed and send completion notifications to the requesting user/channel
    - Tests: verify polling state transitions, duplicate-notification prevention, and error resilience with mocked API and Discord clients

