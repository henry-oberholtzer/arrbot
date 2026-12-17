"""Slash command tree registration for ArrBot."""

from __future__ import annotations

from typing import Any

import discord
from discord import app_commands


def register_bot_commands(bot: Any) -> None:
    """Register slash command groups, commands, and global error handler on ``bot.tree``."""
    radarr_label: str = bot.config.radarr.request_label
    sonarr_label: str = bot.config.sonarr.request_label

    request_group = app_commands.Group(
        name="request",
        description="Request TV shows or movies",
    )

    @request_group.command(
        name=sonarr_label,
        description=(
            "Request a TV series"
            if sonarr_label == "tv"
            else f"Request {sonarr_label} (TV series)"
        ),
    )
    @app_commands.describe(name="TV series title to search for")
    async def request_tv(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_request_command(interaction, media_type="tv", name=name)

    @request_group.command(
        name=radarr_label,
        description=(
            "Request a movie"
            if radarr_label == "movie"
            else f"Request {radarr_label} (movie)"
        ),
    )
    @app_commands.describe(name="Movie title to search for")
    async def request_movie(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_request_command(interaction, media_type="movie", name=name)

    sync_group = app_commands.Group(
        name="sync",
        description="Admin: sync Radarr or Sonarr tags with tracked requests",
        default_permissions=discord.Permissions(administrator=True),
    )

    @sync_group.command(
        name=sonarr_label,
        description=(
            "Admin: sync Sonarr series tags with tracked requests"
            if sonarr_label == "tv"
            else f"Admin: sync Sonarr ({sonarr_label}) tags with tracked requests"
        ),
    )
    async def sync_tv(interaction: discord.Interaction) -> None:
        await bot.handle_request_sync_command(interaction, media_type="tv")

    @sync_group.command(
        name=radarr_label,
        description=(
            "Admin: sync Radarr movie tags with tracked requests"
            if radarr_label == "movie"
            else f"Admin: sync Radarr ({radarr_label}) tags with tracked requests"
        ),
    )
    async def sync_movie(interaction: discord.Interaction) -> None:
        await bot.handle_request_sync_command(interaction, media_type="movie")

    remove_group = app_commands.Group(
        name="remove",
        description="Remove your media request or cancel a pending request",
    )

    @remove_group.command(
        name=sonarr_label,
        description=(
            "Remove your request for a TV series/season or cancel a pending request"
            if sonarr_label == "tv"
            else f"Remove your {sonarr_label} request or cancel a pending request"
        ),
    )
    @app_commands.describe(name="TV series title to search in your requests")
    async def remove_tv(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_remove_command(interaction, media_type="tv", name=name)

    @remove_group.command(
        name=radarr_label,
        description=(
            "Remove your request for a movie or cancel a pending request"
            if radarr_label == "movie"
            else f"Remove your {radarr_label} request or cancel a pending request"
        ),
    )
    @app_commands.describe(name="Movie title to search in your requests")
    async def remove_movie(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_remove_command(interaction, media_type="movie", name=name)

    delete_group = app_commands.Group(
        name="delete",
        description="Admin: delete a movie or a TV season from the library",
        default_permissions=discord.Permissions(administrator=True),
    )

    @delete_group.command(
        name=sonarr_label,
        description=(
            "Admin: delete a TV series or season from Sonarr"
            if sonarr_label == "tv"
            else f"Admin: delete {sonarr_label} from Sonarr"
        ),
    )
    @app_commands.describe(name="TV series title to search in the library")
    async def delete_tv(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_delete_command(interaction, media_type="tv", name=name)

    @delete_group.command(
        name=radarr_label,
        description=(
            "Admin: delete a movie from Radarr"
            if radarr_label == "movie"
            else f"Admin: delete {radarr_label} from Radarr"
        ),
    )
    @app_commands.describe(name="Movie title to search in the library")
    async def delete_movie(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_delete_command(interaction, media_type="movie", name=name)

    @app_commands.command(
        name="help", description="Show available commands and how to use them"
    )
    async def help_command(interaction: discord.Interaction) -> None:
        await bot.handle_help_command(interaction)

    @app_commands.command(
        name="library",
        description="View your requested library, statuses, and remaining quota",
    )
    @app_commands.describe(status="Optional status filter")
    @app_commands.choices(
        status=[
            app_commands.Choice(name="Pending Approval", value="pending_approval"),
            app_commands.Choice(name="Approved", value="approved"),
            app_commands.Choice(name="Pending", value="pending"),
            app_commands.Choice(name="Downloading", value="downloading"),
            app_commands.Choice(name="Completed", value="completed"),
            app_commands.Choice(name="Rejected", value="rejected"),
            app_commands.Choice(name="Failed", value="failed"),
        ]
    )
    async def library_command(
        interaction: discord.Interaction,
        status: app_commands.Choice[str] | None = None,
    ) -> None:
        await bot.handle_library_command(
            interaction, status=status.value if status is not None else None
        )

    if bot.config.quotas.effective_window_days is not None:

        @app_commands.describe(
            user="Optional specific user to inspect",
            all_time="Include all-time totals instead of only the rolling quota window",
        )
        async def _users_callback(
            interaction: discord.Interaction,
            user: discord.User | None = None,
            all_time: bool = False,
        ) -> None:
            await bot.handle_admin_user_requests_command(
                interaction, target_user=user, all_time=all_time
            )

    else:

        @app_commands.describe(
            user="Optional specific user to inspect",
        )
        async def _users_callback(
            interaction: discord.Interaction,
            user: discord.User | None = None,
        ) -> None:
            await bot.handle_admin_user_requests_command(interaction, target_user=user)

    users_command = app_commands.command(
        name="users",
        description="Admin: view per-user request counts and GB totals",
    )(app_commands.default_permissions(administrator=True)(_users_callback))

    report_group = app_commands.Group(
        name="report",
        description="Report an issue with a movie or TV series in the library",
    )

    @report_group.command(
        name=radarr_label,
        description=(
            "Report an issue with a movie"
            if radarr_label == "movie"
            else f"Report an issue with {radarr_label} (movie)"
        ),
    )
    @app_commands.describe(
        name="Movie title to search in the library",
        issue="Description of the issue",
    )
    async def report_movie(
        interaction: discord.Interaction, name: str, issue: str
    ) -> None:
        await bot.handle_report_command(
            interaction, media_type="movie", name=name, issue=issue
        )

    @report_group.command(
        name=sonarr_label,
        description=(
            "Report an issue with a TV series"
            if sonarr_label == "tv"
            else f"Report an issue with {sonarr_label} (TV series)"
        ),
    )
    @app_commands.describe(
        name="TV series title to search in the library",
        issue="Description of the issue",
    )
    async def report_tv(
        interaction: discord.Interaction, name: str, issue: str
    ) -> None:
        await bot.handle_report_command(
            interaction, media_type="tv", name=name, issue=issue
        )

    @app_commands.command(
        name="resolve", description="Admin: resolve an open media issue report"
    )
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        report_id="Numeric ID of the report to resolve",
        note="Optional resolution note to share with the reporter",
    )
    async def resolve_command(
        interaction: discord.Interaction, report_id: int, note: str | None = None
    ) -> None:
        await bot.handle_resolve_command(interaction, report_id=report_id, note=note)

    bot.tree.add_command(request_group)
    bot.tree.add_command(sync_group)
    bot.tree.add_command(remove_group)
    bot.tree.add_command(delete_group)
    bot.tree.add_command(report_group)
    bot.tree.add_command(resolve_command)
    bot.tree.add_command(help_command)
    bot.tree.add_command(library_command)
    bot.tree.add_command(users_command)
    bot.tree.on_error = bot.on_app_command_error
