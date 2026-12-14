"""Admin Radarr/Sonarr tag synchronization command handler for ArrBot."""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

import discord

from arrbot.arr_service import LibraryItem, is_series_ended
from arrbot.bot.base import ArrBotBase
from arrbot.bot.constants import REQUEST_DISMISS_AFTER_SECONDS
from arrbot.bot.messaging import _send_interaction_message
from arrbot.db import RequestStatus
from arrbot.logger import log_api_error
from arrbot.permissions import is_admin


class SyncCommandsMixin(ArrBotBase):
    """Slash command handler for ``/sync movie|tv``."""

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

        if item.monitor_new_items == "all" and not is_series_ended(item.series_status):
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

    async def _cleanup_stale_pending_future_requests(
        self, item: LibraryItem, *, cancelled_by: int
    ) -> int:
        """Hard-delete pending future-season requests for ended TV series."""
        if not is_series_ended(item.series_status):
            return 0
        stale = await self.db.find_active_requests(
            media_type="tv",
            external_id=item.external_id,
            statuses=(
                RequestStatus.PENDING,
                RequestStatus.PENDING_APPROVAL,
                RequestStatus.APPROVED,
            ),
            season_mode="future",
        )
        deleted = 0
        for req in stale:
            await self._cancel_pending_approvals_for_request(
                req.id, cancelled_by=cancelled_by
            )
            if await self.db.delete_request(req.id):
                deleted += 1
        return deleted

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
        deleted_stale = 0

        for item in library_items:
            if media_type == "tv":
                deleted_stale += await self._cleanup_stale_pending_future_requests(
                    item, cancelled_by=interaction.user.id
                )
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
        if media_type == "tv":
            embed.add_field(
                name="Stale Future Requests Deleted",
                value=str(deleted_stale),
                inline=True,
            )
        self._log.info(
            "Library sync completed service=%s scanned=%d created=%d skipped=%d unclaimed_added=%d unclaimed_removed=%d deleted_stale=%d",
            service_name.lower(),
            len(library_items),
            total_created,
            skipped_existing,
            unclaimed_added,
            unclaimed_removed,
            deleted_stale,
        )
        await _send_interaction_message(interaction, embed=embed, ephemeral=True)
