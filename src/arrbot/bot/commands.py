"""Slash command tree registration for ArrBot."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import discord
from discord import app_commands

from arrbot.config import MediaTarget


def _register_media_command(
    tree: app_commands.CommandTree[Any],
    *,
    name: str,
    description: str,
    targets: tuple[MediaTarget, ...],
    build_command: Callable[
        [MediaTarget, str, str], app_commands.Command[Any, ..., Any]
    ],
    subcommand_description: Callable[[MediaTarget], str],
    admin_only: bool = False,
) -> None:
    """Register a flat Command for one service, or a Group of labeled subcommands."""
    admin_perms = discord.Permissions(administrator=True)
    if len(targets) == 1:
        cmd = build_command(targets[0], name, description)
        if admin_only:
            cmd.default_permissions = admin_perms
        tree.add_command(cmd)
        return

    group = (
        app_commands.Group(
            name=name,
            description=description,
            default_permissions=admin_perms,
        )
        if admin_only
        else app_commands.Group(name=name, description=description)
    )
    for target in targets:
        group.add_command(
            build_command(target, target.request_label, subcommand_description(target))
        )
    tree.add_command(group)


def register_bot_commands(bot: Any) -> None:
    """Register slash command groups, commands, and global error handler on ``bot.tree``."""
    targets: tuple[MediaTarget, ...] = bot.config.media_targets
    cmds = bot.config.text.commands
    hints = bot.config.text.hint

    def _service_suffix(target: MediaTarget) -> str:
        return "movie" if target.media_type == "movie" else "tv"

    def _make_name_command(
        handler: Callable[..., Any],
        prefix: str,
    ) -> Callable[[MediaTarget, str, str], app_commands.Command[Any, ..., Any]]:
        def _build(
            target: MediaTarget, cmd_name: str, cmd_description: str
        ) -> app_commands.Command[Any, ..., Any]:
            name_hint = getattr(hints, f"{prefix}_{_service_suffix(target)}_name")

            @app_commands.describe(name=name_hint)
            async def _callback(interaction: discord.Interaction, name: str) -> None:
                await handler(interaction, media_type=target.media_type, name=name)

            return app_commands.Command(
                name=cmd_name, description=cmd_description, callback=_callback
            )

        return _build

    def _make_sync_command(
        target: MediaTarget, cmd_name: str, cmd_description: str
    ) -> app_commands.Command[Any, ..., Any]:
        async def _callback(interaction: discord.Interaction) -> None:
            await bot.handle_request_sync_command(
                interaction, media_type=target.media_type
            )

        return app_commands.Command(
            name=cmd_name, description=cmd_description, callback=_callback
        )

    def _make_report_command(
        target: MediaTarget, cmd_name: str, cmd_description: str
    ) -> app_commands.Command[Any, ..., Any]:
        suffix = _service_suffix(target)
        name_hint = getattr(hints, f"report_{suffix}_name")
        issue_hint = getattr(hints, f"report_{suffix}_issue")

        @app_commands.describe(name=name_hint, issue=issue_hint)
        async def _callback(
            interaction: discord.Interaction, name: str, issue: str
        ) -> None:
            await bot.handle_report_command(
                interaction, media_type=target.media_type, name=name, issue=issue
            )

        return app_commands.Command(
            name=cmd_name, description=cmd_description, callback=_callback
        )

    for cmd_key, handler, admin_only in (
        ("request", bot.handle_request_command, False),
        ("remove", bot.handle_remove_command, False),
        ("delete", bot.handle_delete_command, True),
    ):
        _register_media_command(
            bot.tree,
            name=getattr(cmds, cmd_key),
            description=getattr(hints, cmd_key),
            targets=targets,
            build_command=_make_name_command(handler, cmd_key),
            subcommand_description=lambda t, p=cmd_key: getattr(
                hints, f"{p}_{_service_suffix(t)}"
            ),
            admin_only=admin_only,
        )

    _register_media_command(
        bot.tree,
        name=cmds.sync,
        description=hints.sync,
        targets=targets,
        build_command=_make_sync_command,
        subcommand_description=lambda t: getattr(hints, f"sync_{_service_suffix(t)}"),
        admin_only=True,
    )

    _register_media_command(
        bot.tree,
        name=cmds.report,
        description=hints.report,
        targets=targets,
        build_command=_make_report_command,
        subcommand_description=lambda t: getattr(hints, f"report_{_service_suffix(t)}"),
    )

    @app_commands.command(name=cmds.help, description=hints.help)
    async def help_command(interaction: discord.Interaction) -> None:
        await bot.handle_help_command(interaction)

    @app_commands.command(
        name=cmds.library,
        description=hints.library,
    )
    @app_commands.describe(status=hints.library_status)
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
            user=hints.users_user,
            all_time=hints.users_all_time,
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
            user=hints.users_user,
        )
        async def _users_callback(
            interaction: discord.Interaction,
            user: discord.User | None = None,
        ) -> None:
            await bot.handle_admin_user_requests_command(interaction, target_user=user)

    users_command = app_commands.command(
        name=cmds.users,
        description=hints.users,
    )(app_commands.default_permissions(administrator=True)(_users_callback))

    @app_commands.command(name=cmds.resolve, description=hints.resolve)
    @app_commands.default_permissions(administrator=True)
    @app_commands.describe(
        report_id=hints.resolve_report_id,
        note=hints.resolve_note,
    )
    async def resolve_command(
        interaction: discord.Interaction, report_id: int, note: str | None = None
    ) -> None:
        await bot.handle_resolve_command(interaction, report_id=report_id, note=note)

    bot.tree.add_command(resolve_command)
    bot.tree.add_command(help_command)
    bot.tree.add_command(library_command)
    bot.tree.add_command(users_command)
    bot.tree.on_error = bot.on_app_command_error
