"""Discord bot setup, slash commands, and global error handling."""

from __future__ import annotations

import inspect
from collections.abc import Awaitable, Callable, Sequence
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from arrbot.approvals import ApprovalWorkflow
from arrbot.arr_service import (
    ArrService,
    ArrServiceError,
    DuplicateCheckResult,
    LibraryItem,
    MediaSearchResult,
    SeasonSelection,
    format_season_label,
    is_deletable_library_item,
)
from arrbot.config import AppConfig
from arrbot.db import (
    DELETABLE_REQUEST_STATUSES,
    NON_QUOTA_STATUSES,
    ApprovalActionType,
    ApprovalStatus,
    Database,
    DatabaseError,
    MediaReport,
    MediaRequest,
    PendingApproval,
    ReportStatus,
    RequestStatus,
)
from arrbot.discord_notify import notify_user, resolve_channel, resolve_user
from arrbot.logger import (
    get_logger,
    log_api_error,
    log_media_deletion,
    log_media_report,
    log_media_request,
)
from arrbot.permissions import is_admin
from arrbot.poller import DownloadPoller
from arrbot.quotas import QuotaService
from arrbot.views import (
    ConfirmRemoveOldestView,
    DeleteConfirmView,
    IncompleteRequestSelectView,
    MediaSelectView,
    RequestConfirmView,
    _truncate,
    build_media_preview_embed,
    build_report_embed,
)

ApprovalDispatcher = Callable[[PendingApproval], Awaitable[None]]

REQUIRED_BOT_PERMISSIONS = discord.Permissions(
    view_channel=True,
    send_messages=True,
    embed_links=True,
    use_application_commands=True,
)


class DiscordConnectionError(RuntimeError):
    """Raised when startup Discord connection or application verification fails."""


def build_invite_url(application_id: int, *, guild_id: int | None = None) -> str:
    """Build the Discord OAuth2 invite URL with the permissions arrbot requires."""
    guild = (
        discord.Object(id=guild_id) if guild_id is not None else discord.utils.MISSING
    )
    return discord.utils.oauth_url(
        application_id,
        permissions=REQUIRED_BOT_PERMISSIONS,
        guild=guild,
        scopes=("bot", "applications.commands"),
    )


INCOMPLETE_REQUEST_STATUSES = frozenset(
    {
        RequestStatus.PENDING_APPROVAL,
        RequestStatus.APPROVED,
        RequestStatus.PENDING,
        RequestStatus.DOWNLOADING,
    }
)
REQUEST_DISMISS_AFTER_SECONDS = 10.0
_EMBED_TITLE_MAX = 256
_EMBED_DESCRIPTION_MAX = 4096
_EMBED_FIELD_VALUE_MAX = 1024
_EMBED_TOTAL_CHAR_BUDGET = 5500
_EMBED_MAX_FIELDS = 25


def _pluralize_request(count: int) -> str:
    return "request" if count == 1 else "requests"


def _continuation_title(title: str) -> str:
    """Append ' (cont.)' while keeping the title within Discord's 256-char limit."""
    suffix = " (cont.)"
    return f"{_truncate(title, _EMBED_TITLE_MAX - len(suffix))}{suffix}"


def _chunk_lines(
    lines: Sequence[str], max_chars: int = _EMBED_FIELD_VALUE_MAX
) -> list[str]:
    """Pack newline-separated lines into chunks each at most ``max_chars`` long."""
    chunks: list[str] = []
    current: list[str] = []
    current_len = 0
    for line in lines:
        if len(line) > max_chars:
            line = line[: max_chars - 1] + "…"
        added_len = len(line) if not current else len(line) + 1
        if current and current_len + added_len > max_chars:
            chunks.append("\n".join(current))
            current = [line]
            current_len = len(line)
        else:
            current.append(line)
            current_len += added_len
    if current:
        chunks.append("\n".join(current))
    return chunks


def _build_requests_embeds(
    lines: Sequence[str],
    *,
    total_count: int,
    footer_text: str | None = None,
    title: str = "Your Requests",
    field_label: str = "Tracked Requests",
    empty_value: str | None = "No matching requests found.",
    color: discord.Color | None = None,
    leading_field: tuple[str, str] | None = None,
) -> list[discord.Embed]:
    """Build one or more embeds displaying all request lines within Discord embed limits."""
    embed_color = color if color is not None else discord.Color.blue()
    safe_title = _truncate(title, _EMBED_TITLE_MAX)
    cont_title = _continuation_title(safe_title)
    footer_len = len(footer_text) if footer_text is not None else 0

    def _new_embed(embed_title: str) -> tuple[discord.Embed, int]:
        embed = discord.Embed(title=embed_title, color=embed_color)
        return embed, len(embed.title or "")

    if not lines:
        embed, _ = _new_embed(safe_title)
        if leading_field is not None:
            embed.add_field(
                name=leading_field[0],
                value=_truncate(leading_field[1], _EMBED_FIELD_VALUE_MAX),
                inline=False,
            )
        if empty_value is not None:
            embed.add_field(
                name=f"{field_label} (0)",
                value=empty_value,
                inline=False,
            )
        if footer_text is not None:
            embed.set_footer(text=footer_text)
        return [embed]

    chunks = _chunk_lines(lines)
    embeds: list[discord.Embed] = []
    current, current_chars = _new_embed(safe_title)
    if leading_field is not None:
        lead_name, lead_value = leading_field
        lead_value = _truncate(lead_value, _EMBED_FIELD_VALUE_MAX)
        current.add_field(name=lead_name, value=lead_value, inline=False)
        current_chars += len(lead_name) + len(lead_value)

    for idx, chunk in enumerate(chunks):
        field_name = (
            f"{field_label} ({total_count})" if idx == 0 else f"{field_label} (cont.)"
        )
        added_chars = len(field_name) + len(chunk)
        if current.fields and (
            len(current.fields) >= _EMBED_MAX_FIELDS
            or current_chars + added_chars + footer_len > _EMBED_TOTAL_CHAR_BUDGET
        ):
            embeds.append(current)
            current, current_chars = _new_embed(cont_title)
            field_name = f"{field_label} (cont.)"
            added_chars = len(field_name) + len(chunk)

        current.add_field(name=field_name, value=chunk, inline=False)
        current_chars += added_chars

    if footer_text is not None:
        current.set_footer(text=footer_text)
    embeds.append(current)
    return embeds


def _build_description_embeds(
    lines: Sequence[str],
    *,
    title: str,
    empty_description: str,
    color: discord.Color,
) -> list[discord.Embed]:
    """Build one or more embeds with newline-joined descriptions within Discord limits."""
    safe_title = _truncate(title, _EMBED_TITLE_MAX)
    if not lines:
        return [
            discord.Embed(
                title=safe_title,
                description=empty_description,
                color=color,
            )
        ]

    max_desc = min(
        _EMBED_DESCRIPTION_MAX, _EMBED_TOTAL_CHAR_BUDGET - len(safe_title) - 16
    )
    chunks = _chunk_lines(lines, max_chars=max_desc)
    cont_title = _continuation_title(safe_title)
    return [
        discord.Embed(
            title=safe_title if idx == 0 else cont_title,
            description=chunk,
            color=color,
        )
        for idx, chunk in enumerate(chunks)
    ]


async def _schedule_message_delete(msg: Any, delay: float | None) -> None:
    """Schedule deletion of a followup message when a coroutine delete method exists."""
    if delay is None or msg is None:
        return
    delete_fn = getattr(msg, "delete", None)
    if inspect.iscoroutinefunction(delete_fn):
        await delete_fn(delay=delay)


async def _send_interaction_message(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    ephemeral: bool = True,
    delete_after: float | None = None,
) -> Any:
    """Send or follow up on an interaction safely regardless of response state."""
    kwargs: dict[str, Any] = {"ephemeral": ephemeral}
    if content is not None:
        kwargs["content"] = content
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view

    if interaction.response.is_done():
        msg = await interaction.followup.send(**kwargs)
        await _schedule_message_delete(msg, delete_after)
        return msg

    if delete_after is not None:
        kwargs["delete_after"] = delete_after
    return await interaction.response.send_message(**kwargs)


async def _edit_or_send(
    interaction: discord.Interaction,
    content: str,
    *,
    embed: Any = discord.utils.MISSING,
    view: discord.ui.View | None = None,
    delete_after: float | None = None,
) -> None:
    """Update the interactive message when responding to a component callback."""
    if not interaction.response.is_done():
        kwargs: dict[str, Any] = {"content": content, "view": view}
        if embed is not discord.utils.MISSING:
            kwargs["embed"] = embed
        if delete_after is not None:
            kwargs["delete_after"] = delete_after
        await interaction.response.edit_message(**kwargs)
    else:
        msg = await interaction.followup.send(content, ephemeral=True)
        await _schedule_message_delete(msg, delete_after)


class ArrBot(commands.Bot):
    """Discord bot managing media requests and deletions for Radarr and Sonarr."""

    def __init__(
        self,
        config: AppConfig,
        *,
        db: Database | None = None,
        arr: ArrService | None = None,
        approval_dispatcher: ApprovalDispatcher | None = None,
        intents: discord.Intents | None = None,
    ) -> None:
        super().__init__(
            command_prefix="!",
            intents=intents or discord.Intents.default(),
            application_id=config.discord.application_id,
        )
        self.config = config
        self.db = db or Database(config.database.path)
        self.arr = arr or ArrService(config)
        self.quotas = QuotaService(config=config, db=self.db)
        self.approvals = ApprovalWorkflow(
            bot=self, config=config, db=self.db, arr=self.arr
        )
        self.poller = DownloadPoller(bot=self, config=config, db=self.db, arr=self.arr)
        self.approval_dispatcher = approval_dispatcher or self.approvals.dispatch
        self._log = get_logger("bot")
        self._commands_registered = False
        self._pending_guild_sync = False
        self._startup_logged = False
        self.register_commands()

    def get_invite_url(self) -> str:
        """Return the OAuth2 invite URL for this bot's configured application and guild."""
        return build_invite_url(
            self.config.discord.application_id,
            guild_id=self.config.discord.guild_id,
        )

    def register_commands(self) -> None:
        """Register slash command groups, commands, and global error handler once."""
        if self._commands_registered:
            return
        self._commands_registered = True

        request_group = app_commands.Group(
            name="request",
            description="Request TV shows or movies, or remove incomplete requests",
        )

        @request_group.command(name="tv", description="Request a TV series on Sonarr")
        @app_commands.describe(name="TV series title to search for")
        async def request_tv(interaction: discord.Interaction, name: str) -> None:
            await self.handle_request_command(interaction, media_type="tv", name=name)

        @request_group.command(name="movie", description="Request a movie on Radarr")
        @app_commands.describe(name="Movie title to search for")
        async def request_movie(interaction: discord.Interaction, name: str) -> None:
            await self.handle_request_command(
                interaction, media_type="movie", name=name
            )

        @request_group.command(
            name="remove",
            description="Remove one of your incomplete or pending requests",
        )
        async def request_remove(interaction: discord.Interaction) -> None:
            await self.handle_remove_incomplete_command(interaction)

        sync_group = app_commands.Group(
            name="sync",
            description="Admin: sync Radarr or Sonarr tags with tracked requests",
            parent=request_group,
        )

        @sync_group.command(
            name="tv",
            description="Admin: sync Sonarr series tags with tracked requests",
        )
        async def request_sync_tv(interaction: discord.Interaction) -> None:
            await self.handle_request_sync_command(interaction, media_type="tv")

        @sync_group.command(
            name="movie",
            description="Admin: sync Radarr movie tags with tracked requests",
        )
        async def request_sync_movie(interaction: discord.Interaction) -> None:
            await self.handle_request_sync_command(interaction, media_type="movie")

        delete_group = app_commands.Group(
            name="delete",
            description="Delete a TV series or movie from Sonarr/Radarr",
        )

        @delete_group.command(name="tv", description="Delete a TV series from Sonarr")
        @app_commands.describe(name="TV series title in Sonarr library")
        async def delete_tv(interaction: discord.Interaction, name: str) -> None:
            await self.handle_delete_command(interaction, media_type="tv", name=name)

        @delete_group.command(name="movie", description="Delete a movie from Radarr")
        @app_commands.describe(name="Movie title in Radarr library")
        async def delete_movie(interaction: discord.Interaction, name: str) -> None:
            await self.handle_delete_command(interaction, media_type="movie", name=name)

        @app_commands.command(
            name="status",
            description="View active downloads, completed media, and your requests",
        )
        async def status_command(interaction: discord.Interaction) -> None:
            await self.handle_status_command(interaction)

        @app_commands.command(
            name="help", description="Show available commands and how to use them"
        )
        async def help_command(interaction: discord.Interaction) -> None:
            await self.handle_help_command(interaction)

        requests_group = app_commands.Group(
            name="requests",
            description="Inspect personal request history, quota usage, and user totals",
        )

        @requests_group.command(
            name="me",
            description="View your own requests, statuses, and remaining quota",
        )
        @app_commands.describe(
            status="Optional status filter (e.g. downloading, completed)"
        )
        async def requests_me(
            interaction: discord.Interaction, status: str | None = None
        ) -> None:
            await self.handle_my_requests_command(interaction, status=status)

        @requests_group.command(
            name="users",
            description="Admin: view per-user request counts and GB totals",
        )
        @app_commands.describe(
            user="Optional specific user to inspect",
            all_time="Include all-time totals instead of only the rolling quota window",
        )
        async def requests_users(
            interaction: discord.Interaction,
            user: discord.User | None = None,
            all_time: bool = False,
        ) -> None:
            await self.handle_admin_user_requests_command(
                interaction, target_user=user, all_time=all_time
            )

        report_group = app_commands.Group(
            name="report",
            description="Report an issue with a movie or TV series in the library",
        )

        @report_group.command(
            name="movie", description="Report an issue with a movie in Radarr"
        )
        @app_commands.describe(
            name="Movie title to search in the library",
            issue="Description of the issue",
        )
        async def report_movie(
            interaction: discord.Interaction, name: str, issue: str
        ) -> None:
            await self.handle_report_command(
                interaction, media_type="movie", name=name, issue=issue
            )

        @report_group.command(
            name="tv", description="Report an issue with a TV series in Sonarr"
        )
        @app_commands.describe(
            name="TV series title to search in the library",
            issue="Description of the issue",
        )
        async def report_tv(
            interaction: discord.Interaction, name: str, issue: str
        ) -> None:
            await self.handle_report_command(
                interaction, media_type="tv", name=name, issue=issue
            )

        @app_commands.command(
            name="resolve", description="Admin: resolve an open media issue report"
        )
        @app_commands.describe(
            report_id="Numeric ID of the report to resolve",
            note="Optional resolution note to share with the reporter",
        )
        async def resolve_command(
            interaction: discord.Interaction, report_id: int, note: str | None = None
        ) -> None:
            await self.handle_resolve_command(
                interaction, report_id=report_id, note=note
            )

        self.tree.add_command(request_group)
        self.tree.add_command(delete_group)
        self.tree.add_command(report_group)
        self.tree.add_command(resolve_command)
        self.tree.add_command(status_command)
        self.tree.add_command(help_command)
        self.tree.add_command(requests_group)
        self.tree.on_error = self.on_app_command_error

    async def _sync_guild_commands(self, guild: discord.abc.Snowflake) -> None:
        """Copy global slash commands to a specific guild and sync immediately."""
        self.tree.copy_global_to(guild=guild)
        await self.tree.sync(guild=guild)
        self._pending_guild_sync = False
        self._log.info("Synced slash commands to guild_id=%s", guild.id)

    def _warn_missing_channel_permissions(self, guild: discord.Guild) -> None:
        """Log a warning if any configured channel is missing or lacks send/embed rights."""
        configured_channels = (
            ("notification_channel_id", self.config.discord.notification_channel_id),
            ("alerts_channel_id", self.config.discord.alerts_channel_id),
            (
                "deletion_request_channel_id",
                self.config.discord.deletion_request_channel_id,
            ),
        )
        me = getattr(guild, "me", None)
        for key, channel_id in configured_channels:
            if channel_id is None:
                continue
            channel = guild.get_channel(channel_id)
            if channel is None:
                self._log.warning(
                    "Configured %s=%s was not found in guild_id=%s.",
                    key,
                    channel_id,
                    guild.id,
                )
                continue
            if me is None:
                continue
            perms = channel.permissions_for(me)
            missing = [
                name
                for name in ("view_channel", "send_messages", "embed_links")
                if not getattr(perms, name, False)
            ]
            if missing:
                self._log.warning(
                    "Bot is missing permissions in %s=%s: %s",
                    key,
                    channel_id,
                    ", ".join(missing),
                )

    async def setup_hook(self) -> None:
        """Verify Discord app connection, initialize persistence, and sync slash commands."""
        if self.application is not None:
            if self.application.id != self.config.discord.application_id:
                raise DiscordConnectionError(
                    f"Configured discord.application_id ({self.config.discord.application_id}) "
                    f"does not match bot token application ID ({self.application.id})."
                )
            await self.http.get_bot_gateway()

        await self.db.initialize()
        await self.approvals.restore_pending_views()
        if self.config.discord.guild_id is not None:
            guild = discord.Object(id=self.config.discord.guild_id)
            try:
                await self._sync_guild_commands(guild)
            except discord.Forbidden:
                self._pending_guild_sync = True
                self._log.warning(
                    "Cannot sync slash commands to guild_id=%s yet because the bot is not in that server.",
                    guild.id,
                )
        else:
            await self.tree.sync()
            self._log.info("Synced global slash commands")

    async def on_ready(self) -> None:
        """Start background polling and log connection & invite details once connected."""
        self.poller.start()
        if self._startup_logged:
            return
        self._startup_logged = True

        invite_url = self.get_invite_url()
        self._log.info(
            "Connected to Discord as %s (application_id=%s, guilds=%d)",
            self.user or "unknown",
            self.config.discord.application_id,
            len(self.guilds),
        )
        self._log.info("Discord OAuth2 invite URL: %s", invite_url)

        guild_id = self.config.discord.guild_id
        if guild_id is not None:
            guild = self.get_guild(guild_id)
            if guild is None:
                self._log.warning(
                    "Bot is not currently a member of configured guild_id=%s. "
                    "Invite it using the OAuth2 URL above.",
                    guild_id,
                )
            else:
                if self._pending_guild_sync:
                    await self._sync_guild_commands(guild)
                self._warn_missing_channel_permissions(guild)

    async def on_guild_join(self, guild: discord.Guild) -> None:
        """Sync guild slash commands automatically when joining the configured server."""
        self._log.info("Joined Discord guild %r (id=%s)", guild.name, guild.id)
        if self.config.discord.guild_id == guild.id and self._pending_guild_sync:
            try:
                await self._sync_guild_commands(guild)
            except discord.DiscordException as exc:
                log_api_error(
                    service="discord",
                    operation="sync_guild_commands",
                    error=exc,
                    context=f"guild_id={guild.id}",
                )

    async def close(self) -> None:
        """Gracefully stop background tasks and close external clients and DB."""
        self.poller.stop()
        await self.arr.close()
        await self.db.close()
        await super().close()

    async def on_app_command_error(
        self, interaction: discord.Interaction, error: app_commands.AppCommandError
    ) -> None:
        """Global slash command error handler."""
        original = getattr(error, "original", error)
        if isinstance(error, app_commands.CheckFailure):
            await _send_interaction_message(
                interaction,
                "You do not have permission to run this command.",
                ephemeral=True,
            )
            return

        if isinstance(original, ArrServiceError):
            await _send_interaction_message(
                interaction,
                f"Media service error ({original.service}): please try again shortly.",
                ephemeral=True,
            )
            return

        log_api_error(
            service="discord",
            operation=interaction.command.name if interaction.command else "unknown",
            error=original,
            user_id=interaction.user.id,
        )
        await _send_interaction_message(
            interaction,
            "An unexpected error occurred while processing your command.",
            ephemeral=True,
        )

    async def check_user_quota(
        self, user: Any, additional_gb: float = 0.0
    ) -> str | None:
        """Return a rejection reason if adding a request would exceed user quotas."""
        decision = await self.quotas.evaluate_request(user, additional_gb=additional_gb)
        return None if decision.allowed else decision.reason

    async def _enforce_request_channel(self, interaction: discord.Interaction) -> bool:
        """Restrict /request commands to notification_channel_id when configured."""
        channel_id = self.config.discord.notification_channel_id
        if channel_id is None or getattr(interaction, "channel_id", None) == channel_id:
            return True
        await _send_interaction_message(
            interaction,
            f"Requests can only be made in <#{channel_id}>.",
            ephemeral=True,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )
        return False

    async def handle_request_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search Radarr/Sonarr and present an interactive selection menu."""
        if not await self._enforce_request_channel(interaction):
            return

        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty title to search.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        results = await self.arr.search(media_type, query, limit=10)
        if not results:
            await _send_interaction_message(
                interaction,
                f"No {media_type} results found matching **{query}**.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = RequestConfirmView(
            requester_id=interaction.user.id,
            items=results,
            on_submit=lambda inter, chosen, season: self._on_request_selected(
                inter, media_type=media_type, result=chosen, season=season
            ),
            placeholder=f"Other {'movie' if media_type == 'movie' else 'TV series'} options...",
        )
        embed = build_media_preview_embed(view.selected_item)
        sent = await _send_interaction_message(
            interaction,
            f"Search results for **{query}** — review the selection or pick another option, then click **Submit**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    @staticmethod
    def _format_title_with_season(
        title: str,
        *,
        season_mode: str | None = None,
        season_number: int | None = None,
        season: SeasonSelection | None = None,
    ) -> str:
        label = (
            season.label
            if season is not None
            else format_season_label(season_mode, season_number)
        )
        return f"{title} ({label})" if label else title

    @staticmethod
    def _request_season_selection(request: MediaRequest) -> SeasonSelection | None:
        if request.media_type != "tv" or request.season_mode is None:
            return None
        if request.season_mode == "future":
            return SeasonSelection(future_seasons=True)
        if request.season_number is not None:
            return SeasonSelection(season_number=request.season_number)
        return None

    @staticmethod
    def _compute_baseline_season_number(
        result: MediaSearchResult, dup: DuplicateCheckResult
    ) -> int:
        seasons = (
            dup.library_item.seasons
            if dup.library_item is not None and dup.library_item.seasons
            else result.seasons
        )
        aired = [
            s.season_number
            for s in seasons
            if s.season_number >= 1 and (s.episode_count > 0 or s.has_any_file)
        ]
        return max(aired, default=0)

    async def _reconcile_completed_requests(
        self,
        *,
        media_type: str,
        external_id: int,
        dup: DuplicateCheckResult,
        active_reqs: list[MediaRequest],
        season: SeasonSelection | None = None,
    ) -> tuple[bool, DuplicateCheckResult, list[MediaRequest]]:
        """Verify completed DB requests against Radarr/Sonarr and clear stale rows.

        Returns ``(is_actually_completed, updated_dup, remaining_in_progress_reqs)``.
        """
        if media_type == "tv" and season is not None:
            lib_item = (
                dup.library_item
                if dup.library_item is not None
                else await self.arr.find_in_library(media_type, external_id)
            )
            if dup.library_item is None and lib_item is not None:
                dup = DuplicateCheckResult(
                    library_item=lib_item, queue_item=dup.queue_item
                )

            if season.future_seasons:
                # Past completed seasons or past future-season subscriptions don't block new future requests
                in_progress = [
                    r for r in active_reqs if r.status != RequestStatus.COMPLETED
                ]
                return False, dup, in_progress

            assert season.season_number is not None
            season_info = (
                lib_item.get_season(season.season_number)
                if lib_item is not None
                else None
            )
            season_completed_in_arr = (
                season_info is not None and season_info.is_completed
            )
            completed_reqs = [
                r for r in active_reqs if r.status == RequestStatus.COMPLETED
            ]
            if completed_reqs:
                if season_completed_in_arr:
                    return True, dup, active_reqs
                await self.db.update_active_requests_status(
                    media_type=media_type,
                    external_id=external_id,
                    status=RequestStatus.DELETED,
                    from_statuses=(RequestStatus.COMPLETED,),
                    season_mode="season",
                    season_number=season.season_number,
                )
                in_progress = [
                    r for r in active_reqs if r.status != RequestStatus.COMPLETED
                ]
                return False, dup, in_progress
            if season_completed_in_arr:
                return True, dup, active_reqs
            return False, dup, active_reqs

        completed_reqs = [r for r in active_reqs if r.status == RequestStatus.COMPLETED]
        if completed_reqs:
            lib_item = (
                dup.library_item
                if dup.library_item is not None
                else await self.arr.find_in_library(media_type, external_id)
            )
            if lib_item is not None and lib_item.has_file:
                return True, dup, active_reqs

            await self.db.update_active_requests_status(
                media_type=media_type,
                external_id=external_id,
                status=RequestStatus.DELETED,
                from_statuses=(RequestStatus.COMPLETED,),
            )
            if dup.library_item is None and lib_item is not None:
                dup = DuplicateCheckResult(
                    library_item=lib_item, queue_item=dup.queue_item
                )
            in_progress = [
                r for r in active_reqs if r.status != RequestStatus.COMPLETED
            ]
            return False, dup, in_progress

        if dup.library_item is not None and dup.library_item.has_file:
            return True, dup, active_reqs
        return False, dup, active_reqs

    async def _on_request_selected(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        result: MediaSearchResult,
        season: SeasonSelection | None = None,
    ) -> None:
        """Process a user's selected movie or TV series request."""
        dup = (
            await self.arr.check_duplicate(
                media_type, result.external_id, season=season
            )
            if season is not None
            else await self.arr.check_duplicate(media_type, result.external_id)
        )
        active_reqs = await self.db.find_active_requests(
            media_type=media_type,
            external_id=result.external_id,
            season_mode=season.mode if season is not None else None,
            season_number=(
                season.season_number
                if (season is not None and not season.future_seasons)
                else None
            ),
        )
        is_completed, dup, in_progress_reqs = await self._reconcile_completed_requests(
            media_type=media_type,
            external_id=result.external_id,
            dup=dup,
            active_reqs=active_reqs,
            season=season,
        )
        display_title = self._format_title_with_season(result.title, season=season)
        if is_completed:
            await _edit_or_send(
                interaction,
                f"**{display_title}** is already in the library.",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        user_req = next(
            (r for r in in_progress_reqs if r.user_id == interaction.user.id),
            None,
        )
        if user_req is not None:
            await _edit_or_send(
                interaction,
                f"You already have an active request for **{display_title}** (status: `{user_req.status.value}`).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        decision = await self.quotas.evaluate_request(
            interaction.user, additional_gb=result.estimated_size_gb
        )
        if not decision.allowed:
            if decision.violation_type == "max_requests":
                oldest = await self.quotas.get_oldest_counted_request(
                    interaction.user.id
                )
                if oldest is not None:
                    oldest_title = self._format_title_with_season(
                        oldest.title,
                        season_mode=oldest.season_mode,
                        season_number=oldest.season_number,
                    )
                    confirm_view = ConfirmRemoveOldestView(
                        requester_id=interaction.user.id,
                        oldest_request=oldest,
                        on_confirm=lambda inter, old: self._on_remove_oldest_confirmed(
                            inter,
                            oldest=old,
                            media_type=media_type,
                            new_result=result,
                            season=season,
                        ),
                    )
                    await _edit_or_send(
                        interaction,
                        (
                            f"{decision.reason}\n"
                            f"You need to delete a request before requesting **{display_title}**.\n"
                            f"Would you like to remove your oldest request: "
                            f"**[{oldest.media_type.upper()}] {oldest_title}** "
                            f"(status: `{oldest.status.value}`, requested {oldest.created_at.strftime('%Y-%m-%d')})?"
                        ),
                        embed=None,
                        view=confirm_view,
                    )
                    return

            await _edit_or_send(
                interaction,
                decision.reason or "Request quota exceeded.",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        msg = await self._submit_or_queue_request(
            interaction,
            media_type=media_type,
            result=result,
            dup=dup,
            season=season,
        )
        await _edit_or_send(
            interaction,
            msg,
            embed=None,
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )

    async def _submit_or_queue_request(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        result: MediaSearchResult,
        dup: DuplicateCheckResult | None = None,
        season: SeasonSelection | None = None,
    ) -> str:
        """Submit a request to Radarr/Sonarr or queue it for admin approval."""
        season_mode = season.mode if season is not None else None
        season_number = (
            season.season_number
            if (season is not None and not season.future_seasons)
            else None
        )
        display_title = self._format_title_with_season(result.title, season=season)

        if dup is None:
            dup = (
                await self.arr.check_duplicate(
                    media_type, result.external_id, season=season
                )
                if season is not None
                else await self.arr.check_duplicate(media_type, result.external_id)
            )
        baseline_season = (
            self._compute_baseline_season_number(result, dup)
            if (season is not None and season.future_seasons)
            else None
        )

        needs_approval = self.config.approvals.require_for_requests and not is_admin(
            interaction.user, self.config
        )
        if needs_approval:
            req = await self.db.create_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                size_gb=result.estimated_size_gb,
                status=RequestStatus.PENDING_APPROVAL,
                poster_url=result.poster_url,
                season_number=season_number,
                season_mode=season_mode,
                baseline_season_number=baseline_season,
            )
            approval = await self.db.create_approval(
                action_type=ApprovalActionType.REQUEST,
                requester_id=interaction.user.id,
                requester_name=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                size_gb=result.estimated_size_gb,
                request_id=req.id,
                season_number=season_number,
                season_mode=season_mode,
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=display_title,
                external_id=result.external_id,
                status="pending_approval",
            )
            if self.approval_dispatcher is not None:
                await self.approval_dispatcher(approval)
            return f"Request for **{display_title}** has been submitted for admin approval (#{req.id})."

        if dup.library_item is not None:
            arr_id = dup.library_item.arr_id
            resolved_title = dup.library_item.title
            resolved_display = self._format_title_with_season(
                resolved_title, season=season
            )
            if dup.queue_item is not None:
                await self.arr.tag_requester(media_type, arr_id, interaction.user.id)
                req_status = RequestStatus.DOWNLOADING
                log_status = "joined_downloading"
                reply = f"Added you to the active download for **{resolved_display}**!"
            elif media_type == "tv" and season is not None:
                await self.arr.request_series_season(
                    arr_id, season, requester_id=interaction.user.id
                )
                req_status = RequestStatus.PENDING
                log_status = "searched_existing_season"
                reply = f"Requested **{resolved_display}**!"
            else:
                await self.arr.tag_requester(media_type, arr_id, interaction.user.id)
                await self.arr.search_existing(media_type, arr_id)
                req_status = RequestStatus.PENDING
                log_status = "searched_existing"
                reply = f"Triggered search for **{resolved_display}**!"
            await self.db.create_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=resolved_title,
                external_id=result.external_id,
                arr_id=arr_id,
                size_gb=result.estimated_size_gb,
                status=req_status,
                poster_url=result.poster_url,
                season_number=season_number,
                season_mode=season_mode,
                baseline_season_number=baseline_season,
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=resolved_display,
                external_id=result.external_id,
                status=log_status,
            )
            return reply

        if dup.queue_item is not None:
            if dup.queue_item.arr_id is not None:
                await self.arr.tag_requester(
                    media_type, dup.queue_item.arr_id, interaction.user.id
                )
            await self.db.create_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                arr_id=dup.queue_item.arr_id,
                size_gb=result.estimated_size_gb,
                status=RequestStatus.DOWNLOADING,
                poster_url=result.poster_url,
                season_number=season_number,
                season_mode=season_mode,
                baseline_season_number=baseline_season,
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=display_title,
                external_id=result.external_id,
                status="joined_downloading",
            )
            return f"Added you to the active download for **{display_title}**!"

        if season is not None:
            added = await self.arr.add_media(
                media_type,
                result,
                skip_duplicate_check=True,
                season=season,
                requester_id=interaction.user.id,
            )
        else:
            added = await self.arr.add_media(
                media_type,
                result,
                skip_duplicate_check=True,
                requester_id=interaction.user.id,
            )
        added_display = self._format_title_with_season(added.title, season=season)
        await self.db.create_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=added.title,
            external_id=result.external_id,
            arr_id=added.arr_id,
            size_gb=result.estimated_size_gb,
            status=RequestStatus.PENDING,
            poster_url=result.poster_url,
            season_number=season_number,
            season_mode=season_mode,
            baseline_season_number=baseline_season,
        )
        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=added_display,
            external_id=result.external_id,
            status="submitted",
        )
        return f"Requested **{added_display}** successfully!"

    async def _cancel_pending_approvals_for_request(
        self, request_id: int, *, cancelled_by: int
    ) -> None:
        """Cancel any unresolved approval rows linked to a request."""
        for pending in await self.db.list_pending_approvals():
            if pending.request_id == request_id:
                await self.db.resolve_approval(
                    pending.id,
                    decision=ApprovalStatus.CANCELLED,
                    decided_by=cancelled_by,
                )

    async def _nominate_for_deletion_approval(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        title: str,
        external_id: int,
        arr_id: int | None,
        size_gb: float,
        active_req: MediaRequest | None,
        season_number: int | None = None,
        season_mode: str | None = None,
    ) -> PendingApproval:
        """Create a deletion approval request and release owner quota if owner nominated it."""
        approval = await self.db.create_approval(
            action_type=ApprovalActionType.DELETE,
            requester_id=interaction.user.id,
            requester_name=str(interaction.user),
            media_type=media_type,
            title=title,
            external_id=external_id,
            arr_id=arr_id,
            size_gb=size_gb,
            request_id=active_req.id if active_req else None,
            season_number=season_number,
            season_mode=season_mode,
        )
        if active_req is not None and active_req.user_id == interaction.user.id:
            await self.db.update_request_status(
                active_req.id, RequestStatus.PENDING_DELETION
            )
        display_title = self._format_title_with_season(
            title, season_mode=season_mode, season_number=season_number
        )
        log_media_deletion(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=display_title,
            external_id=external_id,
            status="pending_approval",
        )
        if self.approval_dispatcher is not None:
            await self.approval_dispatcher(approval)
        return approval

    async def _has_other_arr_requests(self, request: MediaRequest) -> bool:
        """Return True if another active Radarr/Sonarr-backed request exists for this item."""
        others = await self.db.find_active_requests(
            media_type=request.media_type,
            external_id=request.external_id,
            statuses=(
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
                RequestStatus.DOWNLOADING,
                RequestStatus.COMPLETED,
            ),
        )
        return any(other.id != request.id for other in others)

    async def _has_other_same_season_requests(self, request: MediaRequest) -> bool:
        """Return True if another active request exists for the exact same media/season."""
        others = await self.db.find_active_requests(
            media_type=request.media_type,
            external_id=request.external_id,
            statuses=(
                RequestStatus.APPROVED,
                RequestStatus.PENDING,
                RequestStatus.DOWNLOADING,
                RequestStatus.COMPLETED,
            ),
            season_mode=request.season_mode,
            season_number=(
                request.season_number if request.season_mode == "season" else None
            ),
        )
        return any(other.id != request.id for other in others)

    async def _release_season_from_arr(self, request: MediaRequest) -> None:
        """Cancel queue item and unmonitor a season when other seasons remain active."""
        season = self._request_season_selection(request)
        season_num = (
            request.season_number
            if request.season_mode == "season"
            else request.tracked_season_number
        )
        if not await self._has_other_same_season_requests(request):
            if request.season_mode != "future" or season_num is not None:
                queue_item = await self.arr.find_in_queue(
                    request.media_type,
                    arr_id=request.arr_id,
                    external_id=request.external_id,
                    season_number=season_num,
                )
                if queue_item is not None:
                    await self.arr.remove_from_queue(
                        request.media_type,
                        queue_item.queue_id,
                        remove_from_client=True,
                    )
            if (
                season is not None
                and request.arr_id is not None
                and hasattr(self.arr, "unmonitor_series_season")
            ):
                await self.arr.unmonitor_series_season(request.arr_id, season)

    async def _remove_oldest_request(
        self, interaction: discord.Interaction, request: MediaRequest
    ) -> str:
        """Remove or nominate an oldest request for deletion, freeing the user's quota slot."""
        display_title = self._format_title_with_season(
            request.title,
            season_mode=request.season_mode,
            season_number=request.season_number,
        )
        if request.status == RequestStatus.PENDING_APPROVAL:
            await self.db.update_request_status(request.id, RequestStatus.CANCELLED)
            await self._cancel_pending_approvals_for_request(
                request.id, cancelled_by=interaction.user.id
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=request.media_type,
                title=display_title,
                external_id=request.external_id,
                status="cancelled",
            )
            return f"Cancelled your oldest pending request **{display_title}**."

        if await self._has_other_arr_requests(request):
            await self._release_season_from_arr(request)
            await self.db.update_request_status(request.id, RequestStatus.RETAINED)
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=request.media_type,
                title=display_title,
                external_id=request.external_id,
                status="retained",
            )
            return (
                f"Released your oldest request **{display_title}** "
                f"(kept for other requester(s))."
            )

        if not await self._has_other_arr_requests(request):
            queue_item = await self.arr.find_in_queue(
                request.media_type,
                arr_id=request.arr_id,
                external_id=request.external_id,
            )
            if queue_item is not None:
                await self.arr.remove_from_queue(
                    request.media_type, queue_item.queue_id, remove_from_client=True
                )

        arr_id = request.arr_id
        if arr_id is None:
            lib_item = await self.arr.find_in_library(
                request.media_type, request.external_id
            )
            if lib_item is not None:
                arr_id = lib_item.arr_id

        if arr_id is not None:
            needs_del_approval = (
                self.config.approvals.require_for_deletions
                and not is_admin(interaction.user, self.config)
            )
            if needs_del_approval:
                approval = await self._nominate_for_deletion_approval(
                    interaction,
                    media_type=request.media_type,
                    title=request.title,
                    external_id=request.external_id,
                    arr_id=arr_id,
                    size_gb=request.size_gb,
                    active_req=request,
                )
                return (
                    f"Nominated your oldest request **{display_title}** for admin deletion "
                    f"(#{approval.id}); you are no longer its owner."
                )

            await self.arr.delete_media(request.media_type, arr_id, delete_files=True)
            await self.db.update_request_status(request.id, RequestStatus.DELETED)
            log_media_deletion(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=request.media_type,
                title=display_title,
                external_id=request.external_id,
                status="deleted",
            )
            return f"Deleted your oldest request **{display_title}**."

        await self.db.update_request_status(request.id, RequestStatus.CANCELLED)
        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=request.media_type,
            title=display_title,
            external_id=request.external_id,
            status="cancelled",
        )
        return f"Removed your oldest request **{display_title}**."

    async def _on_remove_oldest_confirmed(
        self,
        interaction: discord.Interaction,
        *,
        oldest: MediaRequest,
        media_type: str,
        new_result: MediaSearchResult,
        season: SeasonSelection | None = None,
    ) -> None:
        """Remove/nominate the user's oldest request and automatically submit the new one."""
        current = await self.db.get_request(oldest.id)
        if current is None or current.status in NON_QUOTA_STATUSES:
            await _edit_or_send(
                interaction,
                "That request has already been removed or released.",
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        removal_note = await self._remove_oldest_request(interaction, current)

        decision = await self.quotas.evaluate_request(
            interaction.user, additional_gb=new_result.estimated_size_gb
        )
        if not decision.allowed:
            await _edit_or_send(
                interaction,
                f"{removal_note}\nHowever, your new request could not be submitted: {decision.reason}",
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        submit_msg = await self._submit_or_queue_request(
            interaction, media_type=media_type, result=new_result, season=season
        )
        await _edit_or_send(
            interaction,
            f"{removal_note}\n{submit_msg}",
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )

    @staticmethod
    def _match_caller_request_for_deletion(
        active_reqs: Sequence[MediaRequest],
        user_id: int,
        season_number: int | None,
    ) -> MediaRequest | None:
        """Return the caller's most relevant active request for a deletion target."""
        owned = [r for r in active_reqs if r.user_id == user_id]
        if not owned:
            return None
        if season_number is None:
            return owned[0]
        season_match = next(
            (
                r
                for r in owned
                if (r.season_mode == "season" and r.season_number == season_number)
                or (
                    r.season_mode == "future"
                    and r.tracked_season_number == season_number
                )
            ),
            None,
        )
        if season_match is not None:
            return season_match
        return next((r for r in owned if r.season_mode is None), None)

    async def handle_delete_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search the existing Radarr/Sonarr library and present deletion preview controls."""
        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty title to delete.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        library = await self.arr.list_library(media_type)
        lowered = query.lower()
        title_matches = [item for item in library if lowered in item.title.lower()]
        if not title_matches:
            await _send_interaction_message(
                interaction,
                f"No {media_type} in your library matches **{query}**.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        matches = [item for item in title_matches if is_deletable_library_item(item)]
        if not matches:
            await _send_interaction_message(
                interaction,
                (
                    f"No downloaded {media_type} in your library matches **{query}**. "
                    "Pending or incomplete items cannot be deleted here — use `/request remove` to cancel an incomplete request."
                ),
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = DeleteConfirmView(
            requester_id=interaction.user.id,
            items=matches,
            on_submit=lambda inter, chosen, season: self._on_delete_confirmed(
                inter, chosen, season=season
            ),
            placeholder=f"Other {'movie' if media_type == 'movie' else 'TV series'} options...",
        )
        embed = build_media_preview_embed(
            view.selected_item, season=view.selected_season
        )
        sent = await _send_interaction_message(
            interaction,
            f"Library matches for **{query}** — review the selection or pick another option, then click **Delete**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    async def _on_delete_confirmed(
        self,
        interaction: discord.Interaction,
        item: LibraryItem,
        season: SeasonSelection | None = None,
    ) -> None:
        """Execute deletion (or season deletion) or queue it for admin approval."""
        is_season_delete = (
            item.media_type == "tv"
            and season is not None
            and not season.future_seasons
            and season.season_number is not None
        )
        season_num = season.season_number if is_season_delete else None
        season_mode = "season" if is_season_delete else None
        season_info = item.get_season(season_num) if season_num is not None else None
        size_gb = (
            season_info.size_on_disk_gb
            if season_info is not None
            else item.size_on_disk_gb
        )
        display_title = self._format_title_with_season(
            item.title,
            season=season if is_season_delete else None,
        )

        needs_approval = self.config.approvals.require_for_deletions and not is_admin(
            interaction.user, self.config
        )
        active_reqs = await self.db.find_active_requests(
            media_type=item.media_type, external_id=item.external_id
        )
        caller_req = self._match_caller_request_for_deletion(
            active_reqs, interaction.user.id, season_num
        )

        if needs_approval:
            approval = await self._nominate_for_deletion_approval(
                interaction,
                media_type=item.media_type,
                title=item.title,
                external_id=item.external_id,
                arr_id=item.arr_id,
                size_gb=size_gb,
                active_req=caller_req,
                season_number=season_num,
                season_mode=season_mode,
            )
            await _edit_or_send(
                interaction,
                f"Deletion of **{display_title}** has been submitted for admin approval (#{approval.id}).",
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if season_num is not None:
            series_deleted = await self.arr.delete_series_season(
                item.arr_id, season_num
            )
            if series_deleted:
                await self.db.update_active_requests_status(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    status=RequestStatus.DELETED,
                    from_statuses=DELETABLE_REQUEST_STATUSES,
                )
                reply = (
                    f"Deleted **{display_title}** and removed **{item.title}** "
                    "from Sonarr (no remaining seasons)."
                )
            else:
                await self.db.mark_season_requests_deleted(
                    media_type=item.media_type,
                    external_id=item.external_id,
                    season_number=season_num,
                )
                reply = f"Deleted **{display_title}** from Sonarr."
        else:
            await self.arr.delete_media(item.media_type, item.arr_id, delete_files=True)
            await self.db.update_active_requests_status(
                media_type=item.media_type,
                external_id=item.external_id,
                status=RequestStatus.DELETED,
                from_statuses=DELETABLE_REQUEST_STATUSES,
            )
            reply = (
                f"Deleted **{display_title}** from "
                f"{'Radarr' if item.media_type == 'movie' else 'Sonarr'}."
            )

        log_media_deletion(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=item.media_type,
            title=display_title,
            external_id=item.external_id,
            status="deleted",
        )
        await _edit_or_send(
            interaction,
            reply,
            embed=None,
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )

    async def handle_status_command(self, interaction: discord.Interaction) -> None:
        """Display incomplete downloads, completed media, and caller request/quota status."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        overview = await self.arr.get_status_overview()
        user_requests = await self.db.list_requests(
            user_id=interaction.user.id, limit=10
        )
        usage = await self.db.get_user_quota_usage(
            interaction.user.id, window_days=self.config.quotas.effective_window_days
        )

        embed = discord.Embed(
            title="Media Status Overview", color=discord.Color.blurple()
        )

        if overview.incomplete:
            queue_lines = [
                f"• [{q.media_type.upper()}] **{q.title}** — {q.status} ({q.progress_percent:.0f}%)"
                for q in overview.incomplete[:10]
            ]
            embed.add_field(
                name=f"Incomplete / Downloading ({len(overview.incomplete)})",
                value="\n".join(queue_lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="Incomplete / Downloading (0)",
                value="No active downloads in queue.",
                inline=False,
            )

        if overview.completed:
            completed_lines = [
                f"• [{c.media_type.upper()}] **{c.title}**"
                for c in overview.completed[:10]
            ]
            embed.add_field(
                name=f"Completed Library Items ({len(overview.completed)})",
                value="\n".join(completed_lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="Completed Library Items (0)",
                value="No completed items found.",
                inline=False,
            )

        if user_requests:
            req_lines = [
                f"• #{r.id} [{r.media_type.upper()}] **{self._format_title_with_season(r.title, season_mode=r.season_mode, season_number=r.season_number)}** — `{r.status.value}`"
                for r in user_requests[:10]
            ]
            embed.add_field(
                name="Your Recent Requests",
                value="\n".join(req_lines),
                inline=False,
            )
        else:
            embed.add_field(
                name="Your Recent Requests",
                value="You have no tracked requests yet.",
                inline=False,
            )

        embed.set_footer(
            text="Your "
            + self._format_quota_footer(
                request_count=usage.request_count,
                total_gb=usage.total_gb,
                window_days=self.config.quotas.effective_window_days,
            )
        )

        await _send_interaction_message(interaction, embed=embed, ephemeral=True)

    async def handle_remove_incomplete_command(
        self, interaction: discord.Interaction
    ) -> None:
        """Allow users (or admins) to cancel/remove incomplete requests."""
        if not await self._enforce_request_channel(interaction):
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        target_user_id = (
            None if is_admin(interaction.user, self.config) else interaction.user.id
        )
        all_requests = await self.db.list_requests(user_id=target_user_id, limit=50)
        incomplete = [
            req for req in all_requests if req.status in INCOMPLETE_REQUEST_STATUSES
        ]

        if not incomplete:
            await _send_interaction_message(
                interaction,
                "No incomplete or pending requests found to remove.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = IncompleteRequestSelectView(
            requester_id=interaction.user.id,
            requests=incomplete,
            on_select=self._on_incomplete_request_selected,
        )
        await _send_interaction_message(
            interaction,
            "Select an incomplete request to cancel and remove:",
            view=view,
            ephemeral=True,
        )

    async def _on_incomplete_request_selected(
        self, interaction: discord.Interaction, request: MediaRequest
    ) -> None:
        """Cancel a selected incomplete request in queue and database."""
        if (
            not is_admin(interaction.user, self.config)
            and request.user_id != interaction.user.id
        ):
            await _edit_or_send(
                interaction,
                "You can only remove your own incomplete requests.",
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        display_title = self._format_title_with_season(
            request.title,
            season_mode=request.season_mode,
            season_number=request.season_number,
        )
        if await self._has_other_arr_requests(request):
            await self._release_season_from_arr(request)
        elif not await self._has_other_same_season_requests(request):
            queue_item = await self.arr.find_in_queue(
                request.media_type,
                arr_id=request.arr_id,
                external_id=request.external_id,
            )
            if queue_item is not None:
                await self.arr.remove_from_queue(
                    request.media_type, queue_item.queue_id, remove_from_client=True
                )

        await self.db.update_request_status(request.id, RequestStatus.CANCELLED)

        await self._cancel_pending_approvals_for_request(
            request.id, cancelled_by=interaction.user.id
        )

        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=request.media_type,
            title=display_title,
            external_id=request.external_id,
            status="cancelled",
        )
        await _edit_or_send(
            interaction,
            f"Removed incomplete request **#{request.id} ({display_title})**.",
            view=None,
            delete_after=REQUEST_DISMISS_AFTER_SECONDS,
        )

    def _format_quota_footer(
        self,
        *,
        request_count: int,
        total_gb: float,
        window_days: int | None,
    ) -> str:
        max_requests = self.config.quotas.effective_max_requests
        max_gb = self.config.quotas.effective_max_gb
        req_part = (
            f"{request_count}/{max_requests} requests"
            if max_requests is not None
            else f"{request_count} requests"
        )
        gb_part = (
            f"{total_gb:.1f}/{max_gb:.1f} GB"
            if max_gb is not None
            else f"{total_gb:.1f} GB"
        )
        prefix = (
            f"{window_days}d quota"
            if window_days is not None and window_days != -1
            else "Quota"
        )
        return f"{prefix}: {req_part} • {gb_part}"

    def _format_request_lines(self, requests: Sequence[MediaRequest]) -> list[str]:
        return [
            f"{idx + 1} — **{self._format_title_with_season(r.title, season_mode=r.season_mode, season_number=r.season_number)}** [{r.media_type.upper()}, `{r.status.value}`, {r.size_gb:.1f} GB]"
            for idx, r in enumerate(requests)
        ]

    async def handle_my_requests_command(
        self, interaction: discord.Interaction, *, status: str | None = None
    ) -> None:
        """Show the calling user's requests, statuses, and rolling-window quota."""
        normalized_status: str | None = None
        if status is not None:
            try:
                normalized_status = RequestStatus(status.strip().lower()).value
            except ValueError:
                valid = ", ".join(s.value for s in RequestStatus)
                await _send_interaction_message(
                    interaction,
                    f"Unknown status `{status}`. Valid statuses: {valid}.",
                    ephemeral=True,
                )
                return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        summary = await self.quotas.get_user_summary(
            interaction.user.id,
            status=normalized_status,
            exclude_statuses=(RequestStatus.DELETED,),
        )
        lines = self._format_request_lines(summary.requests)
        footer_text = self._format_quota_footer(
            request_count=summary.usage.request_count,
            total_gb=summary.usage.total_gb,
            window_days=self.config.quotas.effective_window_days,
        )
        for embed in _build_requests_embeds(
            lines, total_count=len(summary.requests), footer_text=footer_text
        ):
            await _send_interaction_message(interaction, embed=embed, ephemeral=True)

    async def handle_admin_user_requests_command(
        self,
        interaction: discord.Interaction,
        *,
        target_user: Any | None = None,
        all_time: bool = False,
    ) -> None:
        """Admin-only view of per-user request counts and cumulative GB totals."""
        if not is_admin(interaction.user, self.config):
            await _send_interaction_message(
                interaction,
                "Only designated admins can inspect per-user request totals.",
                ephemeral=True,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        effective_window = self.config.quotas.effective_window_days
        if target_user is not None:
            summary = await self.quotas.get_user_summary(target_user.id)
            usage_label = (
                "Rolling Window Usage"
                if effective_window is not None
                else "Active Quota Usage"
            )
            window_suffix = (
                f" over {effective_window}d" if effective_window is not None else ""
            )
            usage_value = (
                f"{summary.usage.request_count} "
                f"{_pluralize_request(summary.usage.request_count)}, "
                f"{summary.usage.total_gb:.1f} GB{window_suffix}"
            )
            lines = self._format_request_lines(summary.requests)
            for embed in _build_requests_embeds(
                lines,
                total_count=len(summary.requests),
                title=f"Request Summary for {target_user}",
                field_label="Tracked Requests",
                empty_value=None,
                color=discord.Color.teal(),
                leading_field=(usage_label, usage_value),
            ):
                await _send_interaction_message(
                    interaction, embed=embed, ephemeral=True
                )
            return

        totals = await self.quotas.get_all_users_summary(all_time=all_time)
        scope = (
            "All Time"
            if (all_time or effective_window is None)
            else f"Last {effective_window} Days"
        )
        lines = [
            f"• <@{u.user_id}>: **{u.request_count}** {_pluralize_request(u.request_count)}, **{u.total_gb:.1f} GB**"
            for u in totals
        ]
        for embed in _build_description_embeds(
            lines,
            title=f"User Request Totals ({scope})",
            empty_description="No counted user requests in this window.",
            color=discord.Color.teal(),
        ):
            await _send_interaction_message(interaction, embed=embed, ephemeral=True)

    async def _resolve_sync_guild(self, interaction: discord.Interaction) -> Any | None:
        guild = getattr(interaction, "guild", None)
        if guild is not None:
            return guild
        guild_id = self.config.discord.guild_id
        if guild_id is None:
            return None
        cached = self.get_guild(guild_id)
        if cached is not None:
            return cached
        try:
            return await self.fetch_guild(guild_id)
        except discord.DiscordException as exc:
            log_api_error(
                service="discord",
                operation="fetch_guild",
                error=exc,
                context=f"guild_id={guild_id}",
            )
            return None

    async def _resolve_guild_member_for_tag(
        self,
        guild: Any,
        label: str,
        cache: dict[int, tuple[bool, Any | None]],
    ) -> tuple[bool, Any | None]:
        """Resolve a numeric tag label to ``(lookup_ok, guild_member_or_none)``."""
        if not (label.isascii() and label.isdigit()):
            return True, None
        user_id = int(label)
        if user_id <= 0:
            return True, None
        if user_id in cache:
            return cache[user_id]

        get_member = getattr(guild, "get_member", None)
        member = get_member(user_id) if callable(get_member) else None
        if member is None:
            fetch_member = getattr(guild, "fetch_member", None)
            if callable(fetch_member):
                try:
                    member = await fetch_member(user_id)
                except discord.NotFound:
                    member = None
                except discord.DiscordException as exc:
                    log_api_error(
                        service="discord",
                        operation="fetch_member",
                        error=exc,
                        user_id=user_id,
                    )
                    return False, None

        cache[user_id] = (True, member)
        return True, member

    @staticmethod
    def _is_item_in_queue(
        item: LibraryItem,
        queue_items: Sequence[Any],
        *,
        season_number: int | None = None,
    ) -> bool:
        for q in queue_items:
            matches_media = q.arr_id == item.arr_id or (
                q.external_id is not None and q.external_id == item.external_id
            )
            if not matches_media:
                continue
            if season_number is not None and q.season_number != season_number:
                continue
            return True
        return False

    async def _sync_matched_item_requests(
        self,
        *,
        media_type: str,
        item: LibraryItem,
        user_id: int,
        username: str,
        queue_items: Sequence[Any],
        created_counts: dict[RequestStatus, int],
    ) -> int:
        """Create missing DB requests for one matched guild member on a library item."""
        skipped = 0
        if media_type == "movie":
            existing = await self.db.find_active_requests(
                media_type="movie",
                external_id=item.external_id,
                user_id=user_id,
            )
            if existing:
                return 1
            in_queue = self._is_item_in_queue(item, queue_items)
            status = (
                RequestStatus.COMPLETED
                if item.has_file
                else (RequestStatus.DOWNLOADING if in_queue else RequestStatus.PENDING)
            )
            await self.db.create_request(
                user_id=user_id,
                username=username,
                media_type="movie",
                title=item.title,
                external_id=item.external_id,
                arr_id=item.arr_id,
                size_gb=item.size_on_disk_gb,
                status=status,
                poster_url=item.poster_url,
            )
            created_counts[status] += 1
            return 0

        for season in item.seasons:
            if not (season.monitored or season.has_any_file):
                continue
            existing = await self.db.find_active_requests(
                media_type="tv",
                external_id=item.external_id,
                user_id=user_id,
                season_mode="season",
                season_number=season.season_number,
            )
            if existing:
                skipped += 1
                continue
            in_queue = self._is_item_in_queue(
                item, queue_items, season_number=season.season_number
            )
            if season.is_completed and not in_queue:
                status = RequestStatus.COMPLETED
                first_ep = True
            elif in_queue:
                status = RequestStatus.DOWNLOADING
                first_ep = season.has_any_file
            else:
                status = RequestStatus.PENDING
                first_ep = season.has_any_file
            await self.db.create_request(
                user_id=user_id,
                username=username,
                media_type="tv",
                title=item.title,
                external_id=item.external_id,
                arr_id=item.arr_id,
                size_gb=season.size_on_disk_gb,
                status=status,
                poster_url=item.poster_url,
                season_mode="season",
                season_number=season.season_number,
                first_episode_notified=first_ep,
            )
            created_counts[status] += 1

        if item.monitor_new_items == "all":
            existing_future = await self.db.find_active_requests(
                media_type="tv",
                external_id=item.external_id,
                user_id=user_id,
                season_mode="future",
            )
            if existing_future:
                skipped += 1
            else:
                baseline = max(
                    (
                        s.season_number
                        for s in item.seasons
                        if s.season_number >= 1
                        and (s.episode_count > 0 or s.has_any_file)
                    ),
                    default=0,
                )
                await self.db.create_request(
                    user_id=user_id,
                    username=username,
                    media_type="tv",
                    title=item.title,
                    external_id=item.external_id,
                    arr_id=item.arr_id,
                    size_gb=0.0,
                    status=RequestStatus.PENDING,
                    poster_url=item.poster_url,
                    season_mode="future",
                    baseline_season_number=baseline,
                )
                created_counts[RequestStatus.PENDING] += 1

        return skipped

    async def handle_request_sync_command(
        self, interaction: discord.Interaction, *, media_type: str
    ) -> None:
        """Admin-only sync of Radarr or Sonarr tags with local tracked requests."""
        if not is_admin(interaction.user, self.config):
            await _send_interaction_message(
                interaction,
                "Only designated admins can run library sync.",
                ephemeral=True,
            )
            return

        if not await self._enforce_request_channel(interaction):
            return

        guild = await self._resolve_sync_guild(interaction)
        if guild is None:
            await _send_interaction_message(
                interaction,
                "Library sync must be run inside a Discord server.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        library_items = await self.arr.list_library(media_type)
        tags_by_id = await self.arr.list_tags(media_type)
        queue_items = await self.arr.get_queue(media_type, include_completed=False)

        member_cache: dict[int, tuple[bool, Any | None]] = {}
        created_counts: dict[RequestStatus, int] = {
            RequestStatus.COMPLETED: 0,
            RequestStatus.DOWNLOADING: 0,
            RequestStatus.PENDING: 0,
        }
        skipped_existing = 0
        unclaimed_added = 0
        unclaimed_removed = 0

        for item in library_items:
            item_labels = [tags_by_id[tid] for tid in item.tags if tid in tags_by_id]
            has_unclaimed = any(lbl == "unclaimed" for lbl in item_labels)
            matched_members: dict[int, str] = {}
            lookup_failed = False

            for label in item_labels:
                ok, member = await self._resolve_guild_member_for_tag(
                    guild, label, member_cache
                )
                if not ok:
                    lookup_failed = True
                elif member is not None:
                    matched_members[member.id] = str(member)

            if matched_members:
                if has_unclaimed and await self.arr.untag_label(
                    media_type, item.arr_id, "unclaimed"
                ):
                    unclaimed_removed += 1
                for uid, uname in matched_members.items():
                    skipped_existing += await self._sync_matched_item_requests(
                        media_type=media_type,
                        item=item,
                        user_id=uid,
                        username=uname,
                        queue_items=queue_items,
                        created_counts=created_counts,
                    )
            elif (
                not lookup_failed
                and not has_unclaimed
                and await self.arr.tag_label(media_type, item.arr_id, "unclaimed")
            ):
                unclaimed_added += 1

        service_name = "Radarr" if media_type == "movie" else "Sonarr"
        total_created = sum(created_counts.values())
        embed = discord.Embed(
            title=f"{service_name} Library Sync Complete",
            color=discord.Color.teal(),
        )
        embed.add_field(
            name="Scanned",
            value=f"{len(library_items)} item(s)",
            inline=True,
        )
        embed.add_field(
            name="Requests Created",
            value=(
                f"{total_created} "
                f"({created_counts[RequestStatus.COMPLETED]} completed, "
                f"{created_counts[RequestStatus.DOWNLOADING]} downloading, "
                f"{created_counts[RequestStatus.PENDING]} pending)"
            ),
            inline=False,
        )
        embed.add_field(
            name="Existing Requests Skipped",
            value=str(skipped_existing),
            inline=True,
        )
        embed.add_field(
            name="Unclaimed Tags",
            value=f"+{unclaimed_added} added, -{unclaimed_removed} removed",
            inline=True,
        )
        self._log.info(
            "Library sync completed service=%s scanned=%d created=%d skipped=%d unclaimed_added=%d unclaimed_removed=%d",
            service_name.lower(),
            len(library_items),
            total_created,
            skipped_existing,
            unclaimed_added,
            unclaimed_removed,
        )
        await _send_interaction_message(interaction, embed=embed, ephemeral=True)

    async def handle_help_command(self, interaction: discord.Interaction) -> None:
        """Display commands available to the caller, omitting admin commands for non-admins."""
        caller_is_admin = is_admin(interaction.user, self.config)
        channel_id = self.config.discord.notification_channel_id

        request_lines = [
            "- `/request movie <name>` — Search Radarr and request a movie",
            "- `/request tv <name>` — Search Sonarr and request a TV series",
            "- `/request remove` — Cancel and remove an incomplete or pending request",
        ]
        if channel_id is not None:
            request_lines.append(f"  - *(Use `/request` commands in <#{channel_id}>)*")

        delete_note = (
            " *(requires admin approval)*"
            if self.config.approvals.require_for_deletions and not caller_is_admin
            else ""
        )
        delete_lines = [
            f"- `/delete movie <name>` — Delete a movie from Radarr{delete_note}",
            f"- `/delete tv <name>` — Delete a TV series from Sonarr{delete_note}",
        ]

        report_lines = [
            "- `/report movie <name> <issue>` — Report an issue with a movie in Radarr",
            "- `/report tv <name> <issue>` — Report an issue with a TV series in Sonarr",
        ]
        if channel_id is not None:
            report_lines.append(f"  - *(Use `/report` commands in <#{channel_id}>)*")

        info_lines = [
            "- `/status` — View active downloads, completed media, and your quota",
            "- `/requests me [status]` — View your tracked requests and remaining quota",
            "- `/help` — Show this help message",
        ]

        sections: list[tuple[str, list[str]]] = [
            ("Requests", request_lines),
            ("Library Management", delete_lines),
            ("Reports", report_lines),
            ("Status & Info", info_lines),
        ]

        if caller_is_admin:
            sections.append(
                (
                    "Admin Commands",
                    [
                        "- `/requests users [user] [all_time]` — View per-user request counts and GB totals",
                        "- `/request sync movie` — Sync Radarr tags with tracked requests & mark unclaimed",
                        "- `/request sync tv` — Sync Sonarr tags with tracked requests & mark unclaimed",
                        "- `/request remove` — Can also cancel other users' incomplete requests",
                        "- `/resolve <report_id> [note]` — Resolve an open media issue report",
                    ],
                )
            )

        body = "\n\n".join(
            f"### {heading}\n" + "\n".join(lines) for heading, lines in sections
        )
        content = (
            "## arrbot Commands\n"
            "Here are the slash commands available to you:\n\n"
            f"{body}"
        )

        await _send_interaction_message(interaction, content, ephemeral=True)

    async def handle_report_command(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        name: str,
        issue: str,
    ) -> None:
        """Search the Radarr/Sonarr library and submit an issue report to admins."""
        if not await self._enforce_request_channel(interaction):
            return

        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty title to report.",
                ephemeral=True,
            )
            return

        cleaned_issue = issue.strip()
        if not cleaned_issue:
            await _send_interaction_message(
                interaction,
                "Please provide a non-empty description of the issue.",
                ephemeral=True,
            )
            return
        if len(cleaned_issue) > 1024:
            await _send_interaction_message(
                interaction,
                "Issue description must be 1024 characters or fewer.",
                ephemeral=True,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        library = await self.arr.list_library(media_type)
        lowered = query.lower()
        matches = [item for item in library if lowered in item.title.lower()]
        if not matches:
            await _send_interaction_message(
                interaction,
                f"No {media_type} in your library matches **{query}**.",
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
            return

        view = MediaSelectView(
            requester_id=interaction.user.id,
            items=matches,
            on_select=lambda inter, chosen, season: self._submit_report(
                inter,
                item=chosen,
                issue=cleaned_issue,
                season=season,
                from_component=True,
            ),
            placeholder=f"Other {'movie' if media_type == 'movie' else 'TV series'} options...",
        )
        embed = build_media_preview_embed(
            view.selected_item, season=view.selected_season
        )
        sent = await _send_interaction_message(
            interaction,
            f"Library matches for **{query}** — review the selection or pick another option, then click **Submit**:",
            embed=embed,
            view=view,
            ephemeral=True,
        )
        if inspect.iscoroutinefunction(getattr(sent, "delete", None)):
            view.message = sent

    async def _submit_report(
        self,
        interaction: discord.Interaction,
        *,
        item: LibraryItem,
        issue: str,
        season: SeasonSelection | None = None,
        from_component: bool = True,
    ) -> None:
        """Persist a media report, alert admins, and confirm submission to the user."""
        reporter_name = getattr(interaction.user, "name", None) or str(interaction.user)
        is_season_report = (
            item.media_type == "tv"
            and season is not None
            and not season.future_seasons
            and season.season_number is not None
        )
        season_mode = "season" if is_season_report else None
        season_number = season.season_number if is_season_report else None
        display_title = self._format_title_with_season(
            item.title,
            season=season if is_season_report else None,
        )
        report = await self.db.create_report(
            reporter_id=interaction.user.id,
            reporter_name=reporter_name,
            media_type=item.media_type,
            title=item.title,
            external_id=item.external_id,
            arr_id=item.arr_id,
            issue=issue,
            season_number=season_number,
            season_mode=season_mode,
        )
        log_media_report(
            report_id=report.id,
            user_id=interaction.user.id,
            username=reporter_name,
            media_type=report.media_type,
            title=display_title,
            status=ReportStatus.OPEN.value,
            external_id=report.external_id,
            logger=self._log,
        )
        await self._dispatch_report_alert(report)

        confirmation = (
            f"Report **#{report.id}** submitted for **{display_title}**. "
            "Admins have been notified."
        )
        if from_component:
            await _edit_or_send(
                interaction,
                confirmation,
                embed=None,
                view=None,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )
        else:
            await _send_interaction_message(
                interaction,
                confirmation,
                ephemeral=True,
                delete_after=REQUEST_DISMISS_AFTER_SECONDS,
            )

    def _build_admin_mentions(self) -> str:
        """Build Discord mention string preferring admin roles over individual admin IDs."""
        role_mentions = " ".join(
            f"<@&{rid}>" for rid in self.config.discord.admin_role_ids
        )
        if role_mentions:
            return role_mentions
        return " ".join(f"<@{uid}>" for uid in self.config.discord.admin_user_ids)

    async def _dispatch_report_alert(self, report: MediaReport) -> None:
        """Send a report alert to alerts_channel_id with DM fallback to admins."""
        embed = build_report_embed(report)
        alerts_channel_id = self.config.discord.alerts_channel_id
        if alerts_channel_id is not None:
            channel = await resolve_channel(self, alerts_channel_id)
            if channel is not None:
                mentions = self._build_admin_mentions()
                try:
                    msg = await channel.send(
                        content=mentions or None,
                        embed=embed,
                    )
                    await self.db.set_report_message(
                        report.id, message_id=msg.id, channel_id=channel.id
                    )
                    return
                except discord.DiscordException as exc:
                    log_api_error(
                        service="discord",
                        operation="send_report_alert",
                        error=exc,
                        context=f"report_id={report.id} channel_id={alerts_channel_id}",
                    )

        saved_message = False
        for admin_id in self.config.discord.admin_user_ids:
            admin_user = await resolve_user(self, admin_id)
            if admin_user is None:
                continue
            try:
                msg = await admin_user.send(embed=embed)
                if not saved_message:
                    await self.db.set_report_message(
                        report.id,
                        message_id=msg.id,
                        channel_id=getattr(msg.channel, "id", admin_id),
                    )
                    saved_message = True
            except discord.DiscordException as exc:
                log_api_error(
                    service="discord",
                    operation="send_report_admin_dm",
                    error=exc,
                    user_id=admin_id,
                    context=f"report_id={report.id}",
                )

    async def handle_resolve_command(
        self,
        interaction: discord.Interaction,
        *,
        report_id: int,
        note: str | None = None,
    ) -> None:
        """Admin-only: resolve an open media report, update the alert, and notify the reporter."""
        if not is_admin(interaction.user, self.config):
            await _send_interaction_message(
                interaction,
                "You do not have permission to resolve reports.",
                ephemeral=True,
            )
            return

        if report_id <= 0:
            await _send_interaction_message(
                interaction,
                "Please provide a valid positive report ID.",
                ephemeral=True,
            )
            return

        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        existing = await self.db.get_report(report_id)
        if existing is None:
            await _send_interaction_message(
                interaction,
                f"Report **#{report_id}** was not found.",
                ephemeral=True,
            )
            return
        if existing.status != ReportStatus.OPEN:
            await _send_interaction_message(
                interaction,
                f"Report **#{report_id}** is already resolved.",
                ephemeral=True,
            )
            return

        try:
            resolved = await self.db.resolve_report(
                report_id,
                resolved_by=interaction.user.id,
                resolution_note=note,
            )
        except DatabaseError:
            await _send_interaction_message(
                interaction,
                f"Report **#{report_id}** is already resolved.",
                ephemeral=True,
            )
            return

        assert resolved is not None
        resolver_name = getattr(interaction.user, "name", None) or str(interaction.user)
        resolved_display = self._format_title_with_season(
            resolved.title,
            season_mode=resolved.season_mode,
            season_number=resolved.season_number,
        )
        log_media_report(
            report_id=resolved.id,
            user_id=interaction.user.id,
            username=resolver_name,
            media_type=resolved.media_type,
            title=resolved_display,
            status=ReportStatus.RESOLVED.value,
            external_id=resolved.external_id,
            logger=self._log,
        )

        if resolved.message_id is not None and resolved.channel_id is not None:
            alert_channel = await resolve_channel(self, resolved.channel_id)
            fetch_fn = getattr(alert_channel, "fetch_message", None)
            if alert_channel is not None and callable(fetch_fn):
                try:
                    alert_msg = await fetch_fn(resolved.message_id)
                    await alert_msg.edit(
                        embed=build_report_embed(
                            resolved,
                            resolved_by=f"{resolver_name} (<@{interaction.user.id}>)",
                        )
                    )
                except discord.DiscordException as exc:
                    log_api_error(
                        service="discord",
                        operation="update_report_alert",
                        error=exc,
                        context=f"report_id={resolved.id}",
                    )

        reporter_msg = (
            f"Your report **#{resolved.id}** for **{resolved_display}** has been resolved."
            f"\nOriginal issue: {_truncate(resolved.issue, 800)}"
        )
        if resolved.resolution_note:
            reporter_msg += f"\nNote: {_truncate(resolved.resolution_note, 800)}"
        notified = await notify_user(
            self,
            self.config,
            resolved.reporter_id,
            reporter_msg,
            prefer_channel=False,
        )

        note_suffix = (
            f" Note: {resolved.resolution_note}" if resolved.resolution_note else ""
        )
        delivery_suffix = (
            "" if notified else " (Reporter notification could not be delivered.)"
        )
        await _send_interaction_message(
            interaction,
            f"Resolved report **#{resolved.id}** for **{resolved_display}**.{note_suffix}{delivery_suffix}",
            ephemeral=True,
        )
