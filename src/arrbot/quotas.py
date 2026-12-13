"""Rolling-window quota evaluation and per-user request tracking helpers."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal

from arrbot.config import AppConfig
from arrbot.db import Database, MediaRequest, RequestStatus, UserQuotaUsage
from arrbot.permissions import is_admin


@dataclass(frozen=True, slots=True)
class QuotaDecision:
    """Outcome of checking a user's quota before accepting a new request."""

    allowed: bool
    bypassed: bool
    reason: str | None
    usage: UserQuotaUsage
    remaining_requests: int | None
    remaining_gb: float | None
    violation_type: Literal["max_requests", "max_gb"] | None = None


@dataclass(frozen=True, slots=True)
class UserTrackingSummary:
    """Detailed request history and quota status for a single user."""

    usage: UserQuotaUsage
    requests: list[MediaRequest]
    remaining_requests: int | None
    remaining_gb: float | None


class QuotaService:
    """Evaluates rolling-window request/GB quotas and aggregates user tracking data."""

    def __init__(self, *, config: AppConfig, db: Database) -> None:
        self._config = config
        self._db = db

    def _remaining(self, usage: UserQuotaUsage) -> tuple[int | None, float | None]:
        quotas = self._config.quotas
        max_requests = quotas.effective_max_requests
        max_gb = quotas.effective_max_gb
        rem_reqs = (
            max(0, max_requests - usage.request_count)
            if max_requests is not None
            else None
        )
        rem_gb = (
            max(0.0, round(max_gb - usage.total_gb, 2)) if max_gb is not None else None
        )
        return rem_reqs, rem_gb

    async def evaluate_request(
        self,
        user: Any,
        *,
        additional_gb: float = 0.0,
        now: datetime | None = None,
    ) -> QuotaDecision:
        """Check whether a user is within configured request count and GB limits."""
        if additional_gb < 0:
            raise ValueError("additional_gb cannot be negative.")

        quotas = self._config.quotas
        window = quotas.effective_window_days
        max_requests = quotas.effective_max_requests
        max_gb = quotas.effective_max_gb
        usage = await self._db.get_user_quota_usage(
            user.id, window_days=window, now=now
        )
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

        if max_requests is not None and usage.request_count + 1 > max_requests:
            scope = (
                f"requests in the last {window} days"
                if window is not None
                else "active requests"
            )
            return QuotaDecision(
                allowed=False,
                bypassed=False,
                reason=(
                    f"Request limit reached: {usage.request_count}/{max_requests} "
                    f"{scope}."
                ),
                usage=usage,
                remaining_requests=0,
                remaining_gb=rem_gb,
                violation_type="max_requests",
            )

        if max_gb is not None:
            projected_gb = round(usage.total_gb + additional_gb, 6)
            limit_gb = round(max_gb, 6)
            already_at_or_over = round(usage.total_gb, 6) >= limit_gb
            if already_at_or_over or projected_gb > limit_gb:
                scope = f" over {window} days" if window is not None else ""
                return QuotaDecision(
                    allowed=False,
                    bypassed=False,
                    reason=(
                        f"Storage quota exceeded: {usage.total_gb:.1f} GB used + "
                        f"{additional_gb:.1f} GB > {max_gb:.1f} GB limit"
                        f"{scope}."
                    ),
                    usage=usage,
                    remaining_requests=rem_reqs,
                    remaining_gb=0.0 if already_at_or_over else rem_gb,
                    violation_type="max_gb",
                )

        return QuotaDecision(
            allowed=True,
            bypassed=False,
            reason=None,
            usage=usage,
            remaining_requests=rem_reqs,
            remaining_gb=rem_gb,
        )

    async def get_oldest_counted_request(
        self,
        user_id: int,
        *,
        now: datetime | None = None,
    ) -> MediaRequest | None:
        """Return the user's oldest request counting toward their quota."""
        return await self._db.get_oldest_counted_request(
            user_id, window_days=self._config.quotas.effective_window_days, now=now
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
        usage = await self._db.get_user_quota_usage(
            user_id, window_days=self._config.quotas.effective_window_days, now=now
        )
        requests = await self._db.list_requests(
            user_id=user_id,
            status=status,
            exclude_statuses=exclude_statuses,
            limit=limit,
        )
        rem_reqs, rem_gb = self._remaining(usage)
        return UserTrackingSummary(
            usage=usage,
            requests=requests,
            remaining_requests=rem_reqs,
            remaining_gb=rem_gb,
        )

    async def get_all_users_summary(
        self,
        *,
        all_time: bool = False,
        now: datetime | None = None,
    ) -> list[UserQuotaUsage]:
        """Return aggregated request counts and GB totals across all users."""
        window = None if all_time else self._config.quotas.effective_window_days
        return await self._db.get_all_user_request_counts(window_days=window, now=now)
