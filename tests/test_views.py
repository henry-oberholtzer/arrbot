"""Unit tests for interactive Discord UI views and season selection controls."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from arrbot.arr_service import MediaSearchResult, SeasonInfo, SeasonSelection
from arrbot.db import MediaReport, ReportStatus
from arrbot.views import (
    RequestConfirmView,
    build_completion_embed,
    build_media_preview_embed,
    build_report_embed,
)


def _make_interaction(user_id: int) -> SimpleNamespace:
    response = SimpleNamespace(
        _done=False,
        is_done=lambda: False,
        send_message=AsyncMock(),
        edit_message=AsyncMock(),
    )
    followup = SimpleNamespace(send=AsyncMock())
    return SimpleNamespace(
        user=SimpleNamespace(id=user_id),
        response=response,
        followup=followup,
    )


def _tv_result(
    *,
    external_id: int = 371980,
    title: str = "Severance",
    seasons: tuple[SeasonInfo, ...],
    status: str | None = "continuing",
    in_library: bool = False,
) -> MediaSearchResult:
    return MediaSearchResult(
        media_type="tv",
        external_id=external_id,
        title=title,
        year=2022,
        overview="Office mystery.",
        poster_url="https://img/sev.jpg",
        estimated_size_gb=10.0,
        in_library=in_library,
        arr_id=42 if in_library else None,
        raw={"tvdbId": external_id, "title": title},
        seasons=seasons,
        series_status=status,
    )


async def test_tv_request_confirm_view_shows_and_updates_season_dropdown() -> None:
    show1 = _tv_result(
        external_id=101,
        title="Show One",
        status="continuing",
        in_library=True,
        seasons=(
            SeasonInfo(0, False, 2, 0, 2, 0.0),
            SeasonInfo(1, True, 10, 10, 10, 12.0),
            SeasonInfo(2, False, 8, 2, 10, 2.0),
        ),
    )
    show2 = _tv_result(
        external_id=102,
        title="Show Two (Ended)",
        status="ended",
        seasons=(
            SeasonInfo(1, False, 6, 0, 6, 0.0),
            SeasonInfo(2, False, 6, 0, 6, 0.0),
        ),
    )
    submitted: list[tuple[MediaSearchResult, SeasonSelection | None]] = []

    async def _on_submit(
        inter: discord.Interaction,
        item: MediaSearchResult,
        season: SeasonSelection | None,
    ) -> None:
        submitted.append((item, season))

    view = RequestConfirmView(
        requester_id=50, items=[show1, show2], on_submit=_on_submit
    )

    assert view.select.row == 0
    assert view.season_select is not None
    assert view.season_select.row == 1
    assert view.submit_button.row == 2
    assert view.cancel_button.row == 2

    # Show 1 (< 24 seasons, continuing): Future Seasons at top, then descending (2, 1, 0)
    assert [opt.value for opt in view.season_select.options] == [
        "future",
        "2",
        "1",
        "0",
    ]
    assert all(opt.description is None for opt in view.season_select.options)
    # Default picks first incomplete regular season (Season 2)
    assert view.selected_season == SeasonSelection(season_number=2)

    # Unauthorized user cannot interact with season dropdown
    other_inter = _make_interaction(999)
    view.season_select._values = ["future"]
    await view.season_select.callback(other_inter)
    other_inter.response.send_message.assert_awaited_once()
    assert view.selected_season == SeasonSelection(season_number=2)

    # Authorized user picks Future Seasons
    owner_inter = _make_interaction(50)
    view.season_select._values = ["future"]
    await view.season_select.callback(owner_inter)
    assert view.selected_season == SeasonSelection(future_seasons=True)
    edited_embed = owner_inter.response.edit_message.await_args.kwargs["embed"]
    assert edited_embed.footer.text is None

    # Switching to Show 2 (ended) rebuilds season dropdown descending without Future Seasons
    switch_inter = _make_interaction(50)
    view.select._values = ["1"]
    await view.select.callback(switch_inter)
    assert view.selected_item == show2
    assert view.season_select is not None
    assert [opt.value for opt in view.season_select.options] == ["2", "1"]
    assert all(opt.description is None for opt in view.season_select.options)
    assert view.selected_season == SeasonSelection(season_number=2)

    # Pick Season 1 and submit
    pick_s1_inter = _make_interaction(50)
    view.season_select._values = ["1"]
    await view.season_select.callback(pick_s1_inter)
    submit_inter = _make_interaction(50)
    await view.submit_button.callback(submit_inter)
    assert submitted == [(show2, SeasonSelection(season_number=1))]


async def test_tv_season_dropdown_truncates_over_24_seasons_and_keeps_season_0_under_24() -> (
    None
):
    async def _noop(inter, item, season) -> None:
        return None

    # 23 seasons including Season 0 (< 24): Future Seasons at top, then 22..0 = 24 options
    under_24 = _tv_result(
        status="continuing",
        seasons=tuple(SeasonInfo(n, False, 10, 0, 10, 0.0) for n in range(23)),
    )
    view_under = RequestConfirmView(requester_id=1, items=[under_24], on_submit=_noop)
    assert view_under.season_select is not None
    values_under = [opt.value for opt in view_under.season_select.options]
    assert values_under == ["future"] + [str(n) for n in range(22, -1, -1)]
    assert len(values_under) == 24

    # 30 seasons (0..29) + continuing: Future Seasons at top, then most recent 24 descending (29..6) = 25 options
    over_24 = _tv_result(
        status="continuing",
        seasons=tuple(SeasonInfo(n, False, 10, 0, 10, 0.0) for n in range(30)),
    )
    view_over = RequestConfirmView(requester_id=1, items=[over_24], on_submit=_noop)
    assert view_over.season_select is not None
    values_over = [opt.value for opt in view_over.season_select.options]
    assert values_over == ["future"] + [str(n) for n in range(29, 5, -1)]
    assert len(values_over) == 25

    # 30 seasons + ended: most recent 24 descending (29..6) and omits Future Seasons
    ended_over_24 = _tv_result(
        status="ended",
        seasons=tuple(SeasonInfo(n, False, 10, 0, 10, 0.0) for n in range(30)),
    )
    view_ended = RequestConfirmView(
        requester_id=1, items=[ended_over_24], on_submit=_noop
    )
    assert view_ended.season_select is not None
    assert [opt.value for opt in view_ended.season_select.options] == [
        str(n) for n in range(29, 5, -1)
    ]


async def test_movie_request_confirm_view_has_no_season_dropdown() -> None:
    movie = MediaSearchResult(
        media_type="movie",
        external_id=27205,
        title="Inception",
        year=2010,
        overview="Dreams.",
        poster_url="https://img/inc.jpg",
        estimated_size_gb=12.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27205, "title": "Inception"},
    )

    async def _noop(inter, item, season) -> None:
        return None

    view = RequestConfirmView(requester_id=1, items=[movie], on_submit=_noop)
    assert view.season_select is None
    assert view.selected_season is None
    assert view.submit_button.row == 1
    embed = build_media_preview_embed(movie)
    assert embed.fields == []
    assert embed.footer.text is None

    no_poster_movie = MediaSearchResult(
        media_type="movie",
        external_id=27206,
        title="No Poster Movie",
        year=2025,
        overview="Mystery.",
        poster_url=None,
        estimated_size_gb=0.0,
        in_library=False,
        arr_id=None,
        raw={"tmdbId": 27206, "title": "No Poster Movie"},
    )
    assert (
        build_media_preview_embed(no_poster_movie).footer.text == "No poster available"
    )

    no_poster_tv = MediaSearchResult(
        media_type="tv",
        external_id=103,
        title="No Poster Show",
        year=2025,
        overview="Mystery.",
        poster_url=None,
        estimated_size_gb=0.0,
        in_library=False,
        arr_id=None,
        raw={"tvdbId": 103, "title": "No Poster Show"},
    )
    tv_no_poster_embed = build_media_preview_embed(no_poster_tv)
    assert tv_no_poster_embed.footer.text == "No poster available"


def test_build_completion_embed_includes_season_label_when_provided() -> None:
    embed = build_completion_embed(
        title="Severance",
        media_type="tv",
        external_id=371980,
        year=2022,
        season_label="Season 2",
    )
    assert embed.title == "Severance (2022) — Season 2"


def test_build_report_embed_open_and_resolved_states() -> None:
    created_at = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    open_report = MediaReport(
        id=42,
        reporter_id=101,
        reporter_name="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=12,
        issue="Wrong audio track",
        status=ReportStatus.OPEN,
        message_id=None,
        channel_id=None,
        resolved_by=None,
        resolution_note=None,
        resolved_at=None,
        created_at=created_at,
    )
    open_embed = build_report_embed(open_report)
    assert open_embed.title == "Media Report #42 — Open"
    assert open_embed.color == discord.Color.orange()
    assert [(f.name, f.value) for f in open_embed.fields] == [
        ("Media", "[MOVIE] Inception"),
        ("Reported By", "alice (<@101>)"),
        ("Issue", "Wrong audio track"),
    ]

    resolved_report = MediaReport(
        id=42,
        reporter_id=101,
        reporter_name="alice",
        media_type="movie",
        title="Inception",
        external_id=27205,
        arr_id=12,
        issue="Wrong audio track",
        status=ReportStatus.RESOLVED,
        message_id=9001,
        channel_id=8001,
        resolved_by=999,
        resolution_note="Swapped release",
        resolved_at=datetime(2026, 12, 10, 14, 0, tzinfo=UTC),
        created_at=created_at,
    )
    resolved_embed = build_report_embed(resolved_report, resolved_by="admin (<@999>)")
    assert resolved_embed.title == "Media Report #42 — Resolved"
    assert resolved_embed.color == discord.Color.green()
    assert [(f.name, f.value) for f in resolved_embed.fields] == [
        ("Media", "[MOVIE] Inception"),
        ("Reported By", "alice (<@101>)"),
        ("Issue", "Wrong audio track"),
        ("Resolved By", "admin (<@999>)"),
        ("Note", "Swapped release"),
    ]
