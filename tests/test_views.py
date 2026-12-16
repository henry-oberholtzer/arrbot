"""Unit tests for interactive Discord UI views and season selection controls."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord

from arrbot.arr_service import (
    LibraryItem,
    MediaSearchResult,
    SeasonInfo,
    SeasonSelection,
)
from arrbot.db import MediaReport, ReportStatus
from arrbot.views import (
    DeleteConfirmView,
    DeleteSeasonOption,
    DeleteTarget,
    MediaSelectView,
    RemoveConfirmView,
    RequestConfirmView,
    build_completion_embed,
    build_first_episode_embed,
    build_media_preview_embed,
    build_report_embed,
)


def _make_interaction(user_id: int) -> SimpleNamespace:
    response = SimpleNamespace(
        _done=False,
        is_done=lambda: False,
        defer=AsyncMock(),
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


def test_build_first_episode_embed_formats_poster_overview_and_footer() -> None:
    downloaded_at = datetime(2026, 12, 10, 22, 30, 0, tzinfo=UTC)
    embed = build_first_episode_embed(
        title="Severance",
        media_type="tv",
        external_id=371980,
        year=2022,
        season_label="Season 2",
        description="  " + ("x" * 350),
        poster_url="https://img/severance.jpg",
        downloaded_at=downloaded_at,
    )
    assert embed.title == "Severance (2022) — Season 2"
    assert embed.url == "https://www.thetvdb.com/dereferrer/series/371980"
    assert embed.description == ("x" * 279) + "…"
    assert embed.image.url == "https://img/severance.jpg"
    assert embed.color == discord.Color.blue()
    assert embed.footer.text == "First Episode Downloaded"
    assert embed.timestamp == downloaded_at
    assert embed.fields == []

    no_poster = build_first_episode_embed(
        title="Severance",
        media_type="tv",
        external_id=0,
        poster_url="not-a-url",
        description="   ",
    )
    assert no_poster.url is None
    assert no_poster.image.url is None
    assert no_poster.description is None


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

    season_report = MediaReport(
        id=43,
        reporter_id=101,
        reporter_name="alice",
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        issue="Missing subtitles",
        status=ReportStatus.OPEN,
        message_id=None,
        channel_id=None,
        resolved_by=None,
        resolution_note=None,
        resolved_at=None,
        created_at=created_at,
        season_mode="season",
        season_number=2,
    )
    season_embed = build_report_embed(season_report)
    assert [(f.name, f.value) for f in season_embed.fields] == [
        ("Media", "[TV] Severance"),
        ("Season", "Season 2"),
        ("Reported By", "alice (<@101>)"),
        ("Issue", "Missing subtitles"),
    ]


async def test_delete_confirm_view_lists_only_downloaded_or_in_progress_seasons() -> (
    None
):
    show1 = LibraryItem(
        media_type="tv",
        arr_id=15,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=24.0,
        monitored=True,
        has_file=True,
        poster_url="https://img/sev.jpg",
        overview="Office mystery.",
        seasons=(
            SeasonInfo(0, False, 1, 0, 1, 0.0),
            SeasonInfo(1, True, 9, 9, 9, 18.0),
            SeasonInfo(2, True, 4, 2, 10, 6.0),
            SeasonInfo(3, True, 0, 0, 10, 0.0),
        ),
        series_status="continuing",
    )
    movie = LibraryItem(
        media_type="movie",
        arr_id=44,
        external_id=27205,
        title="Inception",
        year=2010,
        size_on_disk_gb=12.0,
        monitored=True,
        has_file=True,
    )
    deleted: list[tuple[LibraryItem, SeasonSelection | None]] = []

    async def _on_delete(
        inter: discord.Interaction,
        item: LibraryItem,
        season: SeasonSelection | None,
    ) -> None:
        deleted.append((item, season))

    view = DeleteConfirmView(
        requester_id=50, items=[show1, movie], on_submit=_on_delete
    )
    assert view.select.row == 0
    assert view.season_select is not None
    assert view.season_select.row == 1
    assert view.delete_button.row == 2
    assert view.cancel_button.row == 2
    assert view.delete_button.label == "Delete"
    assert view.delete_button.style == discord.ButtonStyle.danger

    # Only seasons with downloaded files (2 and 1), no Future Seasons, no 0-file seasons (0, 3)
    assert [opt.value for opt in view.season_select.options] == ["2", "1"]
    assert "In progress (2/10 eps)" in (view.season_select.options[0].description or "")
    assert "Completed (9/9 eps)" in (view.season_select.options[1].description or "")
    assert view.selected_season == SeasonSelection(season_number=2)

    embed_s2 = build_media_preview_embed(show1, season=view.selected_season)
    assert embed_s2.footer.text == "Season 2 • 2/10 episodes • 6.0 GB"

    # Switch to Season 1 and verify embed footer updates
    s1_inter = _make_interaction(50)
    view.season_select._values = ["1"]
    await view.season_select.callback(s1_inter)
    assert view.selected_season == SeasonSelection(season_number=1)
    edited_embed = s1_inter.response.edit_message.await_args.kwargs["embed"]
    assert edited_embed.footer.text == "Season 1 • 9/9 episodes • 18.0 GB"

    # Switch to movie -> hides season dropdown and moves buttons to row 1
    movie_inter = _make_interaction(50)
    view.select._values = ["1"]
    await view.select.callback(movie_inter)
    assert view.selected_item == movie
    assert view.season_select is None
    assert view.selected_season is None
    assert view.delete_button.row == 1
    movie_embed = movie_inter.response.edit_message.await_args.kwargs["embed"]
    assert movie_embed.footer.text == "On disk: 12.0 GB • No poster available"

    # Switch back to TV and click Delete
    back_inter = _make_interaction(50)
    view.select._values = ["0"]
    await view.select.callback(back_inter)
    del_inter = _make_interaction(50)
    await view.delete_button.callback(del_inter)
    assert deleted == [(show1, SeasonSelection(season_number=2))]
    assert view.delete_button.disabled
    assert view.cancel_button.disabled


async def test_media_select_view_supports_report_season_selection_and_cancel() -> None:
    show = LibraryItem(
        media_type="tv",
        arr_id=15,
        external_id=371980,
        title="Severance",
        year=2022,
        size_on_disk_gb=18.0,
        monitored=True,
        has_file=True,
        seasons=(
            SeasonInfo(1, True, 9, 9, 9, 18.0),
            SeasonInfo(2, True, 2, 0, 10, 0.0),
        ),
        series_status="continuing",
    )
    reported: list[tuple[LibraryItem, SeasonSelection | None]] = []

    async def _on_report(
        inter: discord.Interaction,
        item: LibraryItem,
        season: SeasonSelection | None,
    ) -> None:
        reported.append((item, season))

    view = MediaSelectView(requester_id=77, items=[show], on_select=_on_report)
    assert view.season_select is not None
    # Reports list all library seasons (without Future Seasons) and default to newest with files
    assert [opt.value for opt in view.season_select.options] == ["2", "1"]
    assert "Pending (0/10 eps)" in (view.season_select.options[0].description or "")
    assert view.selected_season == SeasonSelection(season_number=1)

    pick_s2 = _make_interaction(77)
    view.season_select._values = ["2"]
    await view.season_select.callback(pick_s2)
    assert view.selected_season == SeasonSelection(season_number=2)

    submit_inter = _make_interaction(77)
    await view.submit_button.callback(submit_inter)
    assert reported == [(show, SeasonSelection(season_number=2))]

    cancel_view = MediaSelectView(requester_id=77, items=[show], on_select=_on_report)
    cancel_view.message = SimpleNamespace(delete=AsyncMock())
    cancel_inter = _make_interaction(77)
    cancel_inter.delete_original_response = AsyncMock()
    await cancel_view.cancel_button.callback(cancel_inter)
    cancel_inter.delete_original_response.assert_awaited_once()
    await cancel_view.on_timeout()
    cancel_view.message.delete.assert_awaited_once()


async def test_delete_confirm_view_with_delete_targets_labels_pending_items_and_seasons() -> (
    None
):
    pending_movie = DeleteTarget(
        media_type="movie",
        title="Dune",
        external_id=438631,
        year=2021,
        overview="Desert planet.",
        poster_url="https://img/dune.jpg",
        is_pending=True,
        status_summary="Pending (awaiting approval)",
    )
    mixed_tv = DeleteTarget(
        media_type="tv",
        title="Severance",
        external_id=371980,
        arr_id=15,
        year=2022,
        overview="Office.",
        poster_url=None,
        size_on_disk_gb=18.0,
        is_pending=False,
        status_summary="1 completed • 2 pending",
        season_options=(
            DeleteSeasonOption(
                selection=SeasonSelection(future_seasons=True),
                is_pending=True,
                status_label="Pending (awaiting approval)",
                size_gb=0.0,
            ),
            DeleteSeasonOption(
                selection=SeasonSelection(season_number=2),
                is_pending=True,
                status_label="Pending (downloading • 2/10 eps)",
                size_gb=6.0,
            ),
            DeleteSeasonOption(
                selection=SeasonSelection(season_number=1),
                is_pending=False,
                status_label="Completed (9/9 eps) • 18.0 GB",
                size_gb=18.0,
            ),
        ),
    )
    submitted: list[tuple[DeleteTarget | LibraryItem, SeasonSelection | None]] = []

    async def _on_delete(
        inter: discord.Interaction,
        target: LibraryItem | DeleteTarget,
        season: SeasonSelection | None,
    ) -> None:
        submitted.append((target, season))

    view = DeleteConfirmView(
        requester_id=50,
        items=[pending_movie, mixed_tv],
        on_submit=_on_delete,
    )
    assert view.select.options[0].label == "Dune (2021) [Pending]"
    assert view.select.options[0].description == "Pending (awaiting approval)"
    assert view.select.options[1].label == "Severance (2022)"
    assert view.select.options[1].description == "1 completed • 2 pending"
    assert view.season_select is None

    movie_embed = build_media_preview_embed(
        view.selected_item, season=view.selected_season
    )
    assert movie_embed.title == "Dune (2021) [Pending]"
    assert movie_embed.footer.text == "Pending (awaiting approval)"

    # Switch to mixed TV show -> season dropdown shows [Pending] on future and season 2
    switch_inter = _make_interaction(50)
    view.select._values = ["1"]
    await view.select.callback(switch_inter)
    assert view.season_select is not None
    assert [opt.label for opt in view.season_select.options] == [
        "Future Seasons [Pending]",
        "Season 2 [Pending]",
        "Season 1",
    ]
    assert view.selected_season == SeasonSelection(future_seasons=True)
    future_embed = switch_inter.response.edit_message.await_args.kwargs["embed"]
    assert future_embed.title == "Severance (2022) [Pending]"
    assert (
        future_embed.footer.text
        == "Future Seasons • Pending (awaiting approval) • No poster available"
    )

    # Switch to completed Season 1 -> [Pending] disappears from embed title
    s1_inter = _make_interaction(50)
    view.season_select._values = ["1"]
    await view.season_select.callback(s1_inter)
    s1_embed = s1_inter.response.edit_message.await_args.kwargs["embed"]
    assert s1_embed.title == "Severance (2022)"
    assert (
        s1_embed.footer.text
        == "Season 1 • Completed (9/9 eps) • 18.0 GB • No poster available"
    )

    # Click Delete
    del_inter = _make_interaction(50)
    await view.delete_button.callback(del_inter)
    assert submitted == [(mixed_tv, SeasonSelection(season_number=1))]


async def test_remove_confirm_view_uses_remove_button_label() -> None:
    target = DeleteTarget(
        media_type="movie",
        title="Dune",
        external_id=438631,
        year=2021,
        is_pending=False,
        status_summary="Downloaded • 12.0 GB",
    )
    submitted: list[tuple[DeleteTarget | LibraryItem, SeasonSelection | None]] = []

    async def _on_remove(
        inter: discord.Interaction,
        item: LibraryItem | DeleteTarget,
        season: SeasonSelection | None,
    ) -> None:
        submitted.append((item, season))

    view = RemoveConfirmView(requester_id=50, items=[target], on_submit=_on_remove)
    assert isinstance(view, DeleteConfirmView)
    assert view.remove_button.label == "Remove"
    assert view.remove_button.style == discord.ButtonStyle.danger

    rem_inter = _make_interaction(50)
    await view.remove_button.callback(rem_inter)
    assert submitted == [(target, None)]
    assert view.remove_button.disabled
