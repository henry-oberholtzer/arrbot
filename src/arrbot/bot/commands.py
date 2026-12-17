"""Slash command tree registration for ArrBot."""

from __future__ import annotations

from typing import Any

import discord
from discord import app_commands


def register_bot_commands(bot: Any) -> None:
    """Register slash command groups, commands, and global error handler on ``bot.tree``."""
    radarr_label: str = bot.config.radarr.request_label
    sonarr_label: str = bot.config.sonarr.request_label
    hints = bot.config.text.hint

    def _hint(template: str) -> str:
        return template.format(radarr_label=radarr_label, sonarr_label=sonarr_label)

    request_group = app_commands.Group(
        name="request",
        description=_hint(hints.request),
    )

    @request_group.command(
        name=sonarr_label,
        description=_hint(hints.request_tv),
    )
    @app_commands.describe(name=_hint(hints.request_tv_name))
    async def request_tv(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_request_command(interaction, media_type="tv", name=name)

    @request_group.command(
        name=radarr_label,
        description=_hint(hints.request_movie),
    )
    @app_commands.describe(name=_hint(hints.request_movie_name))
    async def request_movie(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_request_command(interaction, media_type="movie", name=name)

    sync_group = app_commands.Group(
        name="sync",
        description=_hint(hints.sync),
        default_permissions=discord.Permissions(administrator=True),
    )

    @sync_group.command(
        name=sonarr_label,
        description=_hint(hints.sync_tv),
    )
    async def sync_tv(interaction: discord.Interaction) -> None:
        await bot.handle_request_sync_command(interaction, media_type="tv")

    @sync_group.command(
        name=radarr_label,
        description=_hint(hints.sync_movie),
    )
    async def sync_movie(interaction: discord.Interaction) -> None:
        await bot.handle_request_sync_command(interaction, media_type="movie")

    remove_group = app_commands.Group(
        name="remove",
        description=_hint(hints.remove),
    )

    @remove_group.command(
        name=sonarr_label,
        description=_hint(hints.remove_tv),
    )
    @app_commands.describe(name=_hint(hints.remove_tv_name))
    async def remove_tv(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_remove_command(interaction, media_type="tv", name=name)

    @remove_group.command(
        name=radarr_label,
        description=_hint(hints.remove_movie),
    )
    @app_commands.describe(name=_hint(hints.remove_movie_name))
    async def remove_movie(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_remove_command(interaction, media_type="movie", name=name)

    delete_group = app_commands.Group(
        name="delete",
        description=_hint(hints.delete),
        default_permissions=discord.Permissions(administrator=True),
    )

    @delete_group.command(
        name=sonarr_label,
        description=_hint(hints.delete_tv),
    )
    @app_commands.describe(name=_hint(hints.delete_tv_name))
    async def delete_tv(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_delete_command(interaction, media_type="tv", name=name)

    @delete_group.command(
        name=radarr_label,
        description=_hint(hints.delete_movie),
    )
    @app_commands.describe(name=_hint(hints.delete_movie_name))
    async def delete_movie(interaction: discord.Interaction, name: str) -> None:
        await bot.handle_delete_command(interaction, media_type="movie", name=name)

    @app_commands.command(name="help", description=_hint(hints.help))
    async def help_command(interaction: discord.Interaction) -> None:
        await bot.handle_help_command(interaction)

    @app_commands.command(
        name="library",
        description=_hint(hints.library),
    )
    @app_commands.describe(status=_hint(hints.library_status))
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
            user=_hint(hints.users_user),
            all_time=_hint(hints.users_all_time),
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
            user=_hint(hints.users_user),
        )
        async def _users_callback(
            interaction: discord.Interaction,
            user: discord.User | None = None,
        ) -> None:
            await bot.handle_admin_user_requests_command(interaction, target_user=user)

    users_command = app_commands.command(
        name="users",
        description=_hint(hints.users),
    )(app_commands.default_permissions(administrator=True)(_users_callback))

    report_group = app_commands.Group(
        name="report",
        description=_hint(hints.report),
    )

    @report_group.command(
        name=radarr_label,
        description=_hint(hints.report_movie),
    )
    @app_commands.describe(
        name=_hint(hints.report_movie_name),
        issue=_hint(hints.report_movie_issue),
    )
    async def report_movie(
        interaction: discord.Interaction, name: str, issue: str
    ) -> None:
        await bot.handle_report_command(
            interaction, media_type="movie", name=name, issue=issue
        )

    @report_group.command(
        name=sonarr_label,
        description=_hint(hints.report_tv),
    )
    @app_commands.describe(
        name=_hint(hints.report_tv_name),
        issue=_hint(hints.report_tv_issue),
    )
    async def report_tv(
        interaction: discord.Interaction, name: str, issue: str
    ) -> None:
        await bot.handle_report_command(
            interaction, media_type="tv", name=name, issue=issue
        )

    @app_commands.command(name="resolve", description=_hint(hints.resolve))
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        report_id=_hint(hints.resolve_report_id),
        note=_hint(hints.resolve_note),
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
