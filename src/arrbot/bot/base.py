"""Base Discord client lifecycle, setup, error handling, and shared guards."""

from __future__ import annotations

from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from arrbot.approvals import ApprovalWorkflow
from arrbot.arr_service import ArrService, ArrServiceError, SeasonSelection
from arrbot.bot.commands import register_bot_commands
from arrbot.bot.constants import (
    ApprovalDispatcher,
    DiscordConnectionError,
    build_invite_url,
)
from arrbot.bot.messaging import _send_interaction_message, format_title_with_season
from arrbot.config import AppConfig
from arrbot.db import ApprovalStatus, Database
from arrbot.logger import get_logger, log_api_error
from arrbot.poller import DownloadPoller
from arrbot.quotas import QuotaService


class ArrBotBase(commands.Bot):
    """Core bot lifecycle, Discord connection verification, and shared helpers."""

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
        register_bot_commands(self)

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
            ("admin_channel_id", self.config.discord.admin_channel_id),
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
        await self.arr.resolve_quality_profiles()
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
        self,
        user: Any,
        additional_gb: float = 0.0,
        *,
        media_type: str | None = None,
        external_id: int | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
    ) -> str | None:
        """Return a rejection reason if adding a request would exceed user quotas."""
        decision = await self.quotas.evaluate_request(
            user,
            additional_gb=additional_gb,
            media_type=media_type,
            external_id=external_id,
            season_mode=season_mode,
            season_number=season_number,
        )
        return None if decision.allowed else decision.reason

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

    @staticmethod
    def _format_title_with_season(
        title: str,
        *,
        season_mode: str | None = None,
        season_number: int | None = None,
        season: SeasonSelection | None = None,
    ) -> str:
        return format_title_with_season(
            title,
            season_mode=season_mode,
            season_number=season_number,
            season=season,
        )
