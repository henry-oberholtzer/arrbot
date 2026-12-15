"""Discord interaction response helpers, embed chunking, and formatting utilities."""

from __future__ import annotations

import inspect
import math
from collections.abc import Sequence
from typing import Any

import discord

from arrbot.arr_service import SeasonSelection, format_season_label
from arrbot.views import _truncate

_EMBED_TITLE_MAX = 256
_EMBED_DESCRIPTION_MAX = 4096
_EMBED_FIELD_VALUE_MAX = 1024
_EMBED_TOTAL_CHAR_BUDGET = 5500
_EMBED_MAX_FIELDS = 25


def format_title_with_season(
    title: str,
    *,
    season_mode: str | None = None,
    season_number: int | None = None,
    season: SeasonSelection | None = None,
) -> str:
    """Format a media title with an optional season suffix."""
    label = (
        season.label
        if season is not None
        else format_season_label(season_mode, season_number)
    )
    return f"{title} ({label})" if label else title


def _pluralize_request(count: float) -> str:
    return "request" if math.isclose(count, 1.0, abs_tol=1e-9) else "requests"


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
