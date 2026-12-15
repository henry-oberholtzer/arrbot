"""Status, personal/admin request summaries, and help command handlers for ArrBot."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

import discord

from arrbot.bot.base import ArrBotBase
from arrbot.bot.messaging import (
    _build_description_embeds,
    _build_requests_embeds,
    _pluralize_request,
    _send_interaction_message,
)
from arrbot.db import MediaRequest, RequestStatus
from arrbot.permissions import is_admin
from arrbot.quotas import RequestItemKey, format_request_count, request_item_key

_UNOWNED_HIDDEN_STATUSES = (
    RequestStatus.DELETED,
    RequestStatus.CANCELLED,
    RequestStatus.PENDING_DELETION,
)


class StatusCommandsMixin(ArrBotBase):
    """Slash command handlers for ``/status``, ``/me``, ``/users``, and ``/help``."""

    def _format_quota_footer(
        self,
        *,
        request_count: float,
        total_gb: float,
        window_days: int | None,
    ) -> str:
        max_requests = self.config.quotas.effective_max_requests
        max_gb = self.config.quotas.effective_max_gb
        req_str = format_request_count(request_count)
        req_part = (
            f"{req_str}/{max_requests} requests"
            if max_requests is not None
            else f"{req_str} requests"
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

    def _format_request_lines(
        self,
        requests: Sequence[MediaRequest],
        *,
        other_requesters_by_item: Mapping[RequestItemKey, int] | None = None,
    ) -> list[str]:
        lines: list[str] = []
        for idx, r in enumerate(requests):
            other_count = (
                other_requesters_by_item.get(request_item_key(r), 0)
                if other_requesters_by_item is not None
                and r.status not in _UNOWNED_HIDDEN_STATUSES
                else 0
            )
            shared_suffix = (
                f", requested by {other_count} other {'user' if other_count == 1 else 'users'}"
                if other_count > 0
                else ""
            )
            lines.append(
                f"{idx + 1} — **{self._format_title_with_season(r.title, season_mode=r.season_mode, season_number=r.season_number)}** "
                f"[{r.media_type.upper()}, `{r.status.value}`, {r.size_gb:.1f} GB{shared_suffix}]"
            )
        return lines

    async def handle_status_command(self, interaction: discord.Interaction) -> None:
        """Display incomplete downloads, completed media, and caller request/quota status."""
        if not interaction.response.is_done():
            await interaction.response.defer(ephemeral=True)

        overview = await self.arr.get_status_overview()
        user_requests = await self.db.list_requests(
            user_id=interaction.user.id, limit=10
        )
        usage = await self.quotas.get_user_usage(interaction.user.id)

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
            exclude_statuses=_UNOWNED_HIDDEN_STATUSES,
        )
        lines = self._format_request_lines(
            summary.requests,
            other_requesters_by_item=summary.other_requesters_by_item,
        )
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
                f"{format_request_count(summary.usage.request_count)} "
                f"{_pluralize_request(summary.usage.request_count)}, "
                f"{summary.usage.total_gb:.1f} GB{window_suffix}"
            )
            lines = self._format_request_lines(
                summary.requests,
                other_requesters_by_item=summary.other_requesters_by_item,
            )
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
            f"• <@{u.user_id}>: **{format_request_count(u.request_count)}** {_pluralize_request(u.request_count)}, **{u.total_gb:.1f} GB**"
            for u in totals
        ]
        for embed in _build_description_embeds(
            lines,
            title=f"User Request Totals ({scope})",
            empty_description="No counted user requests in this window.",
            color=discord.Color.teal(),
        ):
            await _send_interaction_message(interaction, embed=embed, ephemeral=True)

    async def handle_help_command(self, interaction: discord.Interaction) -> None:
        """Display commands available to the caller, omitting admin commands for non-admins."""
        caller_is_admin = is_admin(interaction.user, self.config)

        request_lines = [
            "- `/request movie <name>` — Search Radarr and request a movie",
            "- `/request tv <name>` — Search Sonarr and request a TV series",
        ]

        remove_note = (
            " *(downloaded media requires admin approval)*"
            if self.config.approvals.require_for_deletions and not caller_is_admin
            else ""
        )
        remove_lines = [
            f"- `/remove movie <name>` — Remove your request for a movie or cancel a pending request{remove_note}",
            f"- `/remove tv <name>` — Remove your request for a TV show/season or cancel a pending request{remove_note}",
        ]

        report_lines = [
            "- `/report movie <name> <issue>` — Report an issue with a movie in Radarr",
            "- `/report tv <name> <issue>` — Report an issue with a TV series in Sonarr",
        ]

        info_lines = [
            "- `/status` — View active downloads, completed media, and your quota",
            "- `/me [status]` — View your tracked requests and remaining quota",
            "- `/help` — Show this help message",
        ]

        sections: list[tuple[str, list[str]]] = [
            ("Requests", request_lines),
            ("Library Management", remove_lines),
            ("Reports", report_lines),
            ("Status & Info", info_lines),
        ]

        if caller_is_admin:
            sections.append(
                (
                    "Admin Commands",
                    [
                        "- `/users [user] [all_time]` — View per-user request counts and GB totals",
                        "- `/sync movie` — Sync Radarr tags with tracked requests & mark unclaimed",
                        "- `/sync tv` — Sync Sonarr tags with tracked requests & mark unclaimed",
                        "- `/delete movie <name>` — Completely delete a movie from Radarr regardless of active requests",
                        "- `/delete tv <name>` — Delete a TV series or season from Sonarr regardless of active requests",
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
