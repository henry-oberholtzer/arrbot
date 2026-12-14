"""Media issue reporting and admin resolution command handlers for ArrBot."""

from __future__ import annotations

import inspect

import discord

from arrbot.arr_service import LibraryItem, SeasonSelection
from arrbot.bot.base import ArrBotBase
from arrbot.bot.constants import REQUEST_DISMISS_AFTER_SECONDS
from arrbot.bot.messaging import _edit_or_send, _send_interaction_message
from arrbot.db import DatabaseError, MediaReport, ReportStatus
from arrbot.discord_notify import notify_user, resolve_channel, resolve_user
from arrbot.logger import log_api_error, log_media_report
from arrbot.permissions import is_admin
from arrbot.views import (
    MediaSelectView,
    _truncate,
    build_media_preview_embed,
    build_report_embed,
)


class ReportCommandsMixin(ArrBotBase):
    """Slash command handlers for ``/report`` and ``/resolve``."""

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
