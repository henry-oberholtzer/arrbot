"""Discord bot setup, slash commands, and global error handling."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import discord
from discord import app_commands
from discord.ext import commands

from arrbot.approvals import ApprovalWorkflow
from arrbot.arr_service import ArrService, ArrServiceError, LibraryItem, MediaSearchResult
from arrbot.config import AppConfig
from arrbot.db import (
    ApprovalActionType,
    ApprovalStatus,
    Database,
    MediaRequest,
    PendingApproval,
    RequestStatus,
)
from arrbot.logger import get_logger, log_api_error, log_media_deletion, log_media_request
from arrbot.permissions import is_admin
from arrbot.views import ConfirmDeleteView, IncompleteRequestSelectView, MediaSelectView

ApprovalDispatcher = Callable[[PendingApproval], Awaitable[None]]

INCOMPLETE_REQUEST_STATUSES = frozenset(
    {
        RequestStatus.PENDING_APPROVAL,
        RequestStatus.APPROVED,
        RequestStatus.DOWNLOADING,
    }
)


async def _send_interaction_message(
    interaction: discord.Interaction,
    content: str | None = None,
    *,
    embed: discord.Embed | None = None,
    view: discord.ui.View | None = None,
    ephemeral: bool = True,
) -> None:
    """Send or follow up on an interaction safely regardless of response state."""
    kwargs: dict[str, Any] = {"ephemeral": ephemeral}
    if content is not None:
        kwargs["content"] = content
    if embed is not None:
        kwargs["embed"] = embed
    if view is not None:
        kwargs["view"] = view

    if interaction.response.is_done():
        await interaction.followup.send(**kwargs)
    else:
        await interaction.response.send_message(**kwargs)


async def _edit_or_send(
    interaction: discord.Interaction,
    content: str,
    *,
    view: discord.ui.View | None = None,
) -> None:
    """Update the interactive message when responding to a component callback."""
    if not interaction.response.is_done():
        await interaction.response.edit_message(content=content, view=view)
    else:
        await interaction.followup.send(content, ephemeral=True)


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
        )
        self.config = config
        self.db = db or Database(config.database.path)
        self.arr = arr or ArrService(config)
        self.approvals = ApprovalWorkflow(
            bot=self, config=config, db=self.db, arr=self.arr
        )
        self.approval_dispatcher = approval_dispatcher or self.approvals.dispatch
        self._log = get_logger("bot")
        self._commands_registered = False
        self.register_commands()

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

        @request_group.command(name="movies", description="Request a movie on Radarr")
        @app_commands.describe(name="Movie title to search for")
        async def request_movies(interaction: discord.Interaction, name: str) -> None:
            await self.handle_request_command(interaction, media_type="movie", name=name)

        @request_group.command(
            name="remove", description="Remove one of your incomplete or pending requests"
        )
        async def request_remove(interaction: discord.Interaction) -> None:
            await self.handle_remove_incomplete_command(interaction)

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
            name="status", description="View active downloads, completed media, and your requests"
        )
        async def status_command(interaction: discord.Interaction) -> None:
            await self.handle_status_command(interaction)

        self.tree.add_command(request_group)
        self.tree.add_command(delete_group)
        self.tree.add_command(status_command)
        self.tree.on_error = self.on_app_command_error

    async def setup_hook(self) -> None:
        """Initialize persistence, restore approval views, and sync slash commands."""
        await self.db.initialize()
        await self.approvals.restore_pending_views()
        if self.config.discord.guild_id is not None:
            guild = discord.Object(id=self.config.discord.guild_id)
            self.tree.copy_global_to(guild=guild)
            await self.tree.sync(guild=guild)
            self._log.info("Synced slash commands to guild_id=%s", guild.id)
        else:
            await self.tree.sync()
            self._log.info("Synced global slash commands")

    async def close(self) -> None:
        """Gracefully close external clients and database connections."""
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
        if is_admin(user, self.config):
            return None

        quotas = self.config.quotas
        usage = await self.db.get_user_quota_usage(
            user.id, window_days=quotas.window_days
        )
        if (
            quotas.max_requests_per_window is not None
            and usage.request_count + 1 > quotas.max_requests_per_window
        ):
            return (
                f"Request limit reached: {usage.request_count}/{quotas.max_requests_per_window} "
                f"requests in the last {quotas.window_days} days."
            )
        if (
            quotas.max_gb_per_window is not None
            and usage.total_gb + additional_gb > quotas.max_gb_per_window
        ):
            return (
                f"Storage quota exceeded: {usage.total_gb:.1f} GB used + "
                f"{additional_gb:.1f} GB > {quotas.max_gb_per_window:.1f} GB limit "
                f"over {quotas.window_days} days."
            )
        return None

    async def handle_request_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search Radarr/Sonarr and present an interactive selection menu."""
        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction, "Please provide a non-empty title to search.", ephemeral=True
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
            )
            return

        view = MediaSelectView(
            requester_id=interaction.user.id,
            items=results,
            on_select=lambda inter, chosen: self._on_request_selected(
                inter, media_type=media_type, result=chosen  # type: ignore[arg-type]
            ),
            placeholder=f"Select a {'movie' if media_type == 'movie' else 'TV series'} to request...",
        )
        await _send_interaction_message(
            interaction,
            f"Search results for **{query}** — pick a title below:",
            view=view,
            ephemeral=True,
        )

    async def _on_request_selected(
        self,
        interaction: discord.Interaction,
        *,
        media_type: str,
        result: MediaSearchResult,
    ) -> None:
        """Process a user's selected movie or TV series request."""
        dup = await self.arr.check_duplicate(media_type, result.external_id)
        if dup.library_item is not None:
            await _edit_or_send(
                interaction,
                f"**{result.title}** is already in the library.",
                view=None,
            )
            return
        if dup.queue_item is not None:
            await _edit_or_send(
                interaction,
                f"**{result.title}** is already downloading in the queue.",
                view=None,
            )
            return

        active_req = await self.db.find_active_request(
            media_type=media_type, external_id=result.external_id
        )
        if active_req is not None:
            await _edit_or_send(
                interaction,
                f"**{result.title}** already has an active request (status: `{active_req.status.value}`).",
                view=None,
            )
            return

        quota_error = await self.check_user_quota(
            interaction.user, additional_gb=result.estimated_size_gb
        )
        if quota_error is not None:
            await _edit_or_send(interaction, quota_error, view=None)
            return

        needs_approval = (
            self.config.approvals.require_for_requests
            and not is_admin(interaction.user, self.config)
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
            )
            log_media_request(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=media_type,
                title=result.title,
                external_id=result.external_id,
                status="pending_approval",
            )
            if self.approval_dispatcher is not None:
                await self.approval_dispatcher(approval)
            await _edit_or_send(
                interaction,
                f"Request for **{result.title}** has been submitted for admin approval (#{req.id}).",
                view=None,
            )
            return

        added = await self.arr.add_media(media_type, result, skip_duplicate_check=True)
        req = await self.db.create_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=added.title,
            external_id=result.external_id,
            arr_id=added.arr_id,
            size_gb=result.estimated_size_gb,
            status=RequestStatus.DOWNLOADING,
        )
        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=media_type,
            title=added.title,
            external_id=result.external_id,
            status="submitted",
        )
        await _edit_or_send(
            interaction,
            f"Requested **{added.title}** and sent it to "
            f"{'Radarr' if media_type == 'movie' else 'Sonarr'} (Request #{req.id}).",
            view=None,
        )

    async def handle_delete_command(
        self, interaction: discord.Interaction, *, media_type: str, name: str
    ) -> None:
        """Search the existing Radarr/Sonarr library and confirm deletion."""
        query = name.strip()
        if not query:
            await _send_interaction_message(
                interaction, "Please provide a non-empty title to delete.", ephemeral=True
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
            )
            return

        view = MediaSelectView(
            requester_id=interaction.user.id,
            items=matches,
            on_select=lambda inter, chosen: self._on_delete_selected(
                inter, item=chosen  # type: ignore[arg-type]
            ),
            placeholder=f"Select a {'movie' if media_type == 'movie' else 'TV series'} to delete...",
        )
        await _send_interaction_message(
            interaction,
            f"Library matches for **{query}** — select one to delete:",
            view=view,
            ephemeral=True,
        )

    async def _on_delete_selected(
        self, interaction: discord.Interaction, *, item: LibraryItem
    ) -> None:
        """Ask for final confirmation before deleting or queueing for approval."""
        confirm_view = ConfirmDeleteView(
            requester_id=interaction.user.id,
            item=item,
            on_confirm=self._on_delete_confirmed,
        )
        year_suffix = f" ({item.year})" if item.year else ""
        await _edit_or_send(
            interaction,
            f"Are you sure you want to delete **{item.title}{year_suffix}**?",
            view=confirm_view,
        )

    async def _on_delete_confirmed(
        self, interaction: discord.Interaction, item: LibraryItem
    ) -> None:
        """Execute deletion or queue it for admin approval."""
        needs_approval = (
            self.config.approvals.require_for_deletions
            and not is_admin(interaction.user, self.config)
        )
        active_req = await self.db.find_active_request(
            media_type=item.media_type, external_id=item.external_id
        )

        if needs_approval:
            approval = await self.db.create_approval(
                action_type=ApprovalActionType.DELETE,
                requester_id=interaction.user.id,
                requester_name=str(interaction.user),
                media_type=item.media_type,
                title=item.title,
                external_id=item.external_id,
                arr_id=item.arr_id,
                size_gb=item.size_on_disk_gb,
                request_id=active_req.id if active_req else None,
            )
            log_media_deletion(
                user_id=interaction.user.id,
                username=str(interaction.user),
                media_type=item.media_type,
                title=item.title,
                external_id=item.external_id,
                status="pending_approval",
            )
            if self.approval_dispatcher is not None:
                await self.approval_dispatcher(approval)
            await _edit_or_send(
                interaction,
                f"Deletion of **{item.title}** has been submitted for admin approval (#{approval.id}).",
                view=None,
            )
            return

        await self.arr.delete_media(item.media_type, item.arr_id, delete_files=True)
        if active_req is not None:
            await self.db.update_request_status(active_req.id, RequestStatus.DELETED)
        log_media_deletion(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=item.media_type,
            title=item.title,
            external_id=item.external_id,
            status="deleted",
        )
        await _edit_or_send(
            interaction,
            f"Deleted **{item.title}** from "
            f"{'Radarr' if item.media_type == 'movie' else 'Sonarr'}.",
            view=None,
        )

    async def handle_status_command(self, interaction: discord.Interaction) -> None:
        """Display incomplete downloads, completed media, and caller request/quota status."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        overview = await self.arr.get_status_overview()
        user_requests = await self.db.list_requests(user_id=interaction.user.id, limit=10)
        usage = await self.db.get_user_quota_usage(
            interaction.user.id, window_days=self.config.quotas.window_days
        )

        embed = discord.Embed(title="Media Status Overview", color=discord.Color.blurple())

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
                f"• #{r.id} [{r.media_type.upper()}] **{r.title}** — `{r.status.value}`"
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

        max_req = (
            str(self.config.quotas.max_requests_per_window)
            if self.config.quotas.max_requests_per_window is not None
            else "∞"
        )
        max_gb = (
            f"{self.config.quotas.max_gb_per_window:.1f} GB"
            if self.config.quotas.max_gb_per_window is not None
            else "∞"
        )
        embed.set_footer(
            text=(
                f"Your {self.config.quotas.window_days}d quota: "
                f"{usage.request_count}/{max_req} requests • {usage.total_gb:.1f}/{max_gb}"
            )
        )

        await _send_interaction_message(interaction, embed=embed, ephemeral=True)

    async def handle_remove_incomplete_command(
        self, interaction: discord.Interaction
    ) -> None:
        """Allow users (or admins) to cancel/remove incomplete requests."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        target_user_id = None if is_admin(interaction.user, self.config) else interaction.user.id
        all_requests = await self.db.list_requests(user_id=target_user_id, limit=50)
        incomplete = [
            req for req in all_requests if req.status in INCOMPLETE_REQUEST_STATUSES
        ]

        if not incomplete:
            await _send_interaction_message(
                interaction,
                "No incomplete or pending requests found to remove.",
                ephemeral=True,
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
        if not is_admin(interaction.user, self.config) and request.user_id != interaction.user.id:
            await _edit_or_send(
                interaction,
                "You can only remove your own incomplete requests.",
                view=None,
            )
            return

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

        for pending in await self.db.list_pending_approvals():
            if pending.request_id == request.id:
                await self.db.resolve_approval(
                    pending.id,
                    decision=ApprovalStatus.CANCELLED,
                    decided_by=interaction.user.id,
                )

        log_media_request(
            user_id=interaction.user.id,
            username=str(interaction.user),
            media_type=request.media_type,
            title=request.title,
            external_id=request.external_id,
            status="cancelled",
        )
        await _edit_or_send(
            interaction,
            f"Removed incomplete request **#{request.id} ({request.title})**.",
            view=None,
        )
