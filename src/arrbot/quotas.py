"""Rolling-window quota evaluation and per-user request tracking helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from arrbot.config import AppConfig
from arrbot.db import Database, MediaRequest, RequestStatus, UserQuotaUsage
from arrbot.permissions import is_admin

type RequestItemKey = tuple[str, int, str | None, int | None]


def request_item_key(req: MediaRequest) -> RequestItemKey:
    """Return the normalized item key used to group co-requested media."""
    return (req.media_type, req.external_id, req.season_mode, req.season_number)


def format_request_count(value: float) -> str:
    """Format a request count cleanly, dropping '.0' on whole numbers."""
    rounded = round(value, 2)
    if rounded == 0:
        return "0"
    if float(rounded).is_integer():
        return str(int(rounded))
    return f"{rounded:.2f}".rstrip("0").rstrip(".")


@dataclass(frozen=True, slots=True)
class QuotaDecision:
    """Outcome of checking a user's quota before accepting a new request."""

    allowed: bool
    bypassed: bool
    reason: str | None
    usage: UserQuotaUsage
    remaining_requests: float | None
    remaining_gb: float | None
    violation_type: Literal["max_requests", "max_gb"] | None = None


@dataclass(frozen=True, slots=True)
class UserTrackingSummary:
    """Detailed request history and quota status for a single user."""

    usage: UserQuotaUsage
    requests: list[MediaRequest]
    remaining_requests: float | None
    remaining_gb: float | None
    other_requesters_by_item: dict[RequestItemKey, int] = field(default_factory=dict)


class QuotaService:
    """Evaluates rolling-window request/GB quotas and aggregates user tracking data."""

    def __init__(self, *, config: AppConfig, db: Database) -> None:
        self._config = config
        self._db = db

    def _remaining(self, usage: UserQuotaUsage) -> tuple[float | None, float | None]:
        quotas = self._config.quotas
        max_requests = quotas.effective_max_requests
        max_gb = quotas.effective_max_gb
        rem_reqs: float | None = None
        if max_requests is not None:
            raw_rem = max(0.0, max_requests - usage.request_count)
            rem_reqs = round(raw_rem, 2) if quotas.weighted_requests else int(raw_rem)
        rem_gb = (
            max(0.0, round(max_gb - usage.total_gb, 2)) if max_gb is not None else None
        )
        return rem_reqs, rem_gb

    async def get_user_usage(
        self,
        user_id: int,
        *,
        now: datetime | None = None,
    ) -> UserQuotaUsage:
        """Return rolling-window quota usage for a user with configured weighting."""
        return await self._db.get_user_quota_usage(
            user_id,
            window_days=self._config.quotas.effective_window_days,
            now=now,
            weighted=self._config.quotas.weighted_requests,
        )

    async def evaluate_request(
        self,
        user: Any,
        *,
        additional_gb: float = 0.0,
        media_type: str | None = None,
        external_id: int | None = None,
        season_mode: str | None = None,
        season_number: int | None = None,
        now: datetime | None = None,
    ) -> QuotaDecision:
        """Check whether a user is within configured request count and GB limits."""
        if additional_gb < 0:
            raise ValueError("additional_gb cannot be negative.")

        quotas = self._config.quotas
        window = quotas.effective_window_days
        max_requests = quotas.effective_max_requests
        max_gb = quotas.effective_max_gb
        usage = await self.get_user_usage(user.id, now=now)
        rem_reqs, rem_gb = self._remaining(usage)

        if is_admin(user, self._config):
            return QuotaDecision(
                allowed=True,
                bypassed=True,
                reason=None,
                usage=usage,
                remaining_requests=rem_reqs,
                remaining_gb=rem_gb,
            )

        remove_cmd = self._config.text.commands.remove
        if max_gb is not None:
            limit_gb = round(max_gb, 6)
            if round(usage.total_gb, 6) >= limit_gb:
                scope = f" over {window} days" if window is not None else ""
                return QuotaDecision(
                    allowed=False,
                    bypassed=False,
                    reason=(
                        f"Storage quota exceeded: {usage.total_gb:.1f} GB used "
                        f"(limit: {max_gb:.1f} GB{scope}). "
                        f"Remove items with `/{remove_cmd}` until you are below the limit."
                    ),
                    usage=usage,
                    remaining_requests=rem_reqs,
                    remaining_gb=0.0,
                    violation_type="max_gb",
                )

        incoming_weight = 1.0
        if (
            quotas.weighted_requests
            and media_type is not None
            and external_id is not None
        ):
            existing_other_users = await self._db.get_item_distinct_user_count(
                media_type=media_type,
                external_id=external_id,
                season_mode=season_mode,
                season_number=season_number,
                exclude_user_id=user.id,
            )
            incoming_weight = 1.0 / (existing_other_users + 1)

        if (
            max_requests is not None
            and round(usage.request_count + incoming_weight, 6) > max_requests
            and not await self._db.has_deleted_request_since_last_request(user.id)
        ):
            scope = (
                f"requests in the last {window} days"
                if window is not None
                else "active requests"
            )
            used_str = format_request_count(usage.request_count)
            detail = (
                f" (adding {format_request_count(incoming_weight)} would exceed the limit)"
                if round(usage.request_count, 6) < max_requests
                else ""
            )
            return QuotaDecision(
                allowed=False,
                bypassed=False,
                reason=(
                    f"Request limit reached: {used_str}/{max_requests} "
                    f"{scope}{detail}. You need to remove a request with `/{remove_cmd}` before submitting a new one."
                ),
                usage=usage,
                remaining_requests=0,
                remaining_gb=rem_gb,
                violation_type="max_requests",
            )

        return QuotaDecision(
            allowed=True,
            bypassed=False,
            reason=None,
            usage=usage,
            remaining_requests=rem_reqs,
            remaining_gb=rem_gb,
        )

    async def get_user_summary(
        self,
        user_id: int,
        *,
        status: str | None = None,
        exclude_statuses: Sequence[RequestStatus | str] | None = None,
        limit: int | None = None,
        now: datetime | None = None,
    ) -> UserTrackingSummary:
        """Return quota usage and tracked requests for one user."""
        usage = await self.get_user_usage(user_id, now=now)
        requests = await self._db.list_requests(
            user_id=user_id,
            status=status,
            exclude_statuses=exclude_statuses,
            limit=limit,
        )
        rem_reqs, rem_gb = self._remaining(usage)
        other_requesters_by_item = (
            await self._db.get_other_requesters_counts(user_id) if requests else {}
        )
        return UserTrackingSummary(
            usage=usage,
            requests=requests,
            remaining_requests=rem_reqs,
            remaining_gb=rem_gb,
            other_requesters_by_item=other_requesters_by_item,
        )

    async def get_all_users_summary(
        self,
        *,
        all_time: bool = False,
        now: datetime | None = None,
    ) -> list[UserQuotaUsage]:
        """Return aggregated request counts and GB totals across all users."""
        window = None if all_time else self._config.quotas.effective_window_days
        return await self._db.get_all_user_request_counts(
            window_days=window,
            now=now,
            weighted=self._config.quotas.weighted_requests,
        )
