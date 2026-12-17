"""Personal/admin request summaries and help command handlers for ArrBot."""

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
    """Slash command handlers for ``/library``, ``/users``, and ``/help``."""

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

    async def handle_library_command(
        self, interaction: discord.Interaction, *, status: str | None = None
    ) -> None:
        """Show the calling user's library requests, statuses, and rolling-window quota."""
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
        for embed in _build_requests_embeds(lines, footer_text=footer_text):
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
                title=f"Request Summary for {target_user}",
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

    def _resolve_bot_display_name(self, interaction: discord.Interaction) -> str:
        """Return the bot's display name in the current server, with user/default fallback."""
        guild = getattr(interaction, "guild", None)
        me = getattr(guild, "me", None) if guild is not None else None
        for actor in (me, getattr(self, "user", None)):
            if actor is None:
                continue
            name = getattr(actor, "display_name", None) or getattr(actor, "name", None)
            if name:
                return str(name)
        return "arrbot"

    async def handle_help_command(self, interaction: discord.Interaction) -> None:
        """Display commands available to the caller, omitting admin commands for non-admins."""
        caller_is_admin = is_admin(interaction.user, self.config)
        movie_label = self.config.radarr.request_label
        tv_label = self.config.sonarr.request_label
        target_choices = f"<{movie_label}|{tv_label}>"
        help_cfg = self.config.text.help
        label_vars = {"radarr_label": movie_label, "sonarr_label": tv_label}

        library_lines = [
            f"- `/request {target_choices} <name>` — {help_cfg.request.format(**label_vars)}",
            f"- `/remove {target_choices} <name>` — {help_cfg.remove.format(**label_vars)}",
            f"- `/report {target_choices} <name> <issue>` — {help_cfg.report.format(**label_vars)}",
        ]
        info_lines = [
            f"- `/library [status]` — {help_cfg.library.format(**label_vars)}",
            f"- `/help` — {help_cfg.help.format(**label_vars)}",
        ]

        sections: list[tuple[str, list[str]]] = [
            (help_cfg.library_section.format(**label_vars), library_lines),
            (help_cfg.info_section.format(**label_vars), info_lines),
        ]

        if caller_is_admin:
            users_desc = help_cfg.users.format(**label_vars)
            users_cmd_help = (
                f"- `/users [user] [all_time]` — {users_desc}"
                if self.config.quotas.effective_window_days is not None
                else f"- `/users [user]` — {users_desc}"
            )
            sections.append(
                (
                    help_cfg.admin_section.format(**label_vars),
                    [
                        users_cmd_help,
                        f"- `/sync {target_choices}` — {help_cfg.sync.format(**label_vars)}",
                        f"- `/delete {target_choices} <name>` — {help_cfg.delete.format(**label_vars)}",
                        f"- `/resolve <report_id> [note]` — {help_cfg.resolve.format(**label_vars)}",
                    ],
                )
            )

        body = "\n\n".join(
            f"### {heading}\n" + "\n".join(lines) for heading, lines in sections
        )
        bot_name = self._resolve_bot_display_name(interaction)
        title = help_cfg.title.format(bot_name=bot_name, **label_vars)
        content = f"{title}\n{body}"

        await _send_interaction_message(interaction, content, ephemeral=True)
