"""Regression tests for UI/UX audit round 2 — Analytics subagent.

Covers:
* /analytics panel surface readability (analytics.css .panel rules).
* /advanced-analytics debug UI removal, zone label formatting, dark tab contrast.
* Season scoping for multi_compare, consistency_leaderboard, role_analysis.
"""

from pathlib import Path

import pytest

from core.models import Game, PlayerStat
from core.services.season_service import create_season

REPO_ROOT = Path(__file__).resolve().parents[1]
ANALYTICS_CSS = REPO_ROOT / "web" / "static" / "css" / "analytics.css"
ADVANCED_TEMPLATE = REPO_ROOT / "web" / "templates" / "advanced_analytics.html"

SEASON_DATES = ["01-11-2024", "08-11-2024", "15-11-2024"]


def _game(db_session, team_id, season_id, date, sort_date, points):
    game = Game(
        team_id=team_id,
        season_id=season_id,
        date=date,
        opponent="Season Opponent",
        team_score=60 + points,
        opponent_score=55,
        result="W",
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
    )
    db_session.add(game)
    db_session.flush()
    db_session.add(
        PlayerStat(
            game_id=game.id,
            player_name="Season Guard",
            minutes="30:00",
            points=points,
            fgm=4,
            fga=8,
            fg_percent=50.0,
            tpm=1,
            tpa=2,
            tp_percent=50.0,
            ftm=1,
            fta=2,
            ft_percent=50.0,
            oreb=1,
            dreb=4,
            reb=5,
            ast=2,
            stl=1,
            blk=0,
            tov=1,
            pf=2,
            plus_minus=5,
        )
    )
    return game


@pytest.fixture
def two_season_analytics_data(db_session, default_team):
    """Two seasons sharing the same DD-MM date labels but different stats.

    Season 1: 3 games × 10 points (ppg 10.0).
    Season 2: 3 games × 30 points (ppg 30.0).
    Dates intentionally collide so an unscoped stat query would leak Season 2
    values into Season 1's comparison chart.
    """
    s1 = create_season(
        default_team.id, "2024/25", "2024-08-01", "2025-07-31"
    )
    s2 = create_season(
        default_team.id,
        "2025/26",
        "2025-08-01",
        "2026-07-31",
        set_active=True,
    )
    for idx, date in enumerate(SEASON_DATES):
        _game(
            db_session,
            default_team.id,
            s1.id,
            date,
            f"2024-11-{1 + idx * 7:02d}",
            10,
        )
        _game(
            db_session,
            default_team.id,
            s2.id,
            date,
            f"2025-11-{1 + idx * 7:02d}",
            30,
        )
    db_session.commit()
    return s1, s2


# ---------------------------------------------------------------------------
# A) Analytics panel readability
# ---------------------------------------------------------------------------


def test_analytics_css_styles_panel_with_readable_surface():
    css = ANALYTICS_CSS.read_text(encoding="utf-8")
    assert ".panel {" in css
    panel_block = css.split(".panel {", 1)[1].split("}", 1)[0]
    assert "background: var(--hs-surface" in panel_block
    assert "color: var(--hs-ink" in panel_block
    assert ".panel .panel-header" in css
    assert ".panel .text-muted" in css


def test_analytics_page_renders_panel_sections(admin_client):
    resp = admin_client.get("/analytics")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert 'class="panel"' in body
    assert "Team Overview" in body


# ---------------------------------------------------------------------------
# B) /advanced-analytics debug UI removed
# ---------------------------------------------------------------------------


def test_advanced_analytics_template_has_no_debug_ui():
    tpl = ADVANCED_TEMPLATE.read_text(encoding="utf-8")
    assert "Debug Log" not in tpl
    assert 'id="debug-log"' not in tpl
    assert "debugEl" not in tpl
    assert ".debug-log" not in tpl


def test_advanced_analytics_page_renders_without_debug_log(
    admin_client, db_session, default_team
):
    resp = admin_client.get("/advanced-analytics")
    assert resp.status_code == 200
    body = resp.get_data(as_text=True)
    assert "Debug Log" not in body
    assert 'id="debug-log"' not in body


# ---------------------------------------------------------------------------
# C) Zone labels replace every underscore
# ---------------------------------------------------------------------------


def test_zone_labels_replace_all_underscores():
    tpl = ADVANCED_TEMPLATE.read_text(encoding="utf-8")
    assert "replace('_', ' ')" not in tpl
    assert "replace(/_/g, ' ')" in tpl
    # Both multi-underscore zone keys must be formatted with all separators.
    assert "Above_Break_3" in tpl
    assert "Corner_3" in tpl


# ---------------------------------------------------------------------------
# D) Dark-theme tab contrast on /advanced-analytics
# ---------------------------------------------------------------------------


def test_advanced_analytics_tabs_use_light_dark_theme_colors():
    tpl = ADVANCED_TEMPLATE.read_text(encoding="utf-8")
    assert "#6c757d; font-weight: 500" not in tpl.split("nav-tabs-analytics", 1)[1][:400]
    assert "color: #cbd5e1" in tpl
    active_rule = (
        ".nav-tabs-analytics .nav-link.active { color: var(--hs-cool"
    )
    assert active_rule in tpl


# ---------------------------------------------------------------------------
# E) Season scoping of analytics APIs
# ---------------------------------------------------------------------------


def _assert_multi_compare(resp, points):
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["labels"] == SEASON_DATES
    datasets = {d["label"]: d["data"] for d in data["datasets"]}
    assert datasets["Season Guard (POINTS)"] == [points, points, points]


def test_multi_compare_respects_query_season(
    admin_client, two_season_analytics_data
):
    s1, s2 = two_season_analytics_data
    r1 = admin_client.get(
        "/api/analytics/multi_compare"
        f"?players=Season%20Guard&stats=points&season={s1.id}"
    )
    _assert_multi_compare(r1, 10)
    r2 = admin_client.get(
        "/api/analytics/multi_compare"
        f"?players=Season%20Guard&stats=points&season={s2.id}"
    )
    _assert_multi_compare(r2, 30)


def test_multi_compare_respects_session_season(
    admin_client, two_season_analytics_data
):
    s1, s2 = two_season_analytics_data
    with admin_client.session_transaction() as sess:
        sess["current_season_id"] = s1.id
    _assert_multi_compare(
        admin_client.get(
            "/api/analytics/multi_compare"
            "?players=Season%20Guard&stats=points&game_type=ALL"
        ),
        10,
    )
    with admin_client.session_transaction() as sess:
        sess["current_season_id"] = s2.id
    _assert_multi_compare(
        admin_client.get(
            "/api/analytics/multi_compare"
            "?players=Season%20Guard&stats=points&game_type=ALL"
        ),
        30,
    )


def _assert_consistency(resp, ppg):
    assert resp.status_code == 200
    data = resp.get_json()
    consistent = data["consistent"]
    assert len(consistent) == 1
    assert consistent[0]["player"] == "Season Guard"
    assert consistent[0]["games"] == 3
    assert consistent[0]["ppg"] == ppg
    assert data["volatile"][0]["player"] == "Season Guard"
    assert data["volatile"][0]["games"] == 3
    assert data["volatile"][0]["ppg"] == ppg


def test_consistency_leaderboard_respects_query_season(
    admin_client, two_season_analytics_data
):
    s1, s2 = two_season_analytics_data
    _assert_consistency(
        admin_client.get(
            f"/api/analytics/consistency_leaderboard"
            f"?game_type=ALL&season={s1.id}"
        ),
        10.0,
    )
    _assert_consistency(
        admin_client.get(
            f"/api/analytics/consistency_leaderboard"
            f"?game_type=ALL&season={s2.id}"
        ),
        30.0,
    )


def test_consistency_leaderboard_respects_session_season(
    admin_client, two_season_analytics_data
):
    s1, s2 = two_season_analytics_data
    with admin_client.session_transaction() as sess:
        sess["current_season_id"] = s1.id
    _assert_consistency(
        admin_client.get(
            "/api/analytics/consistency_leaderboard?game_type=ALL"
        ),
        10.0,
    )
    with admin_client.session_transaction() as sess:
        sess["current_season_id"] = s2.id
    _assert_consistency(
        admin_client.get(
            "/api/analytics/consistency_leaderboard?game_type=ALL"
        ),
        30.0,
    )


def _assert_roles(resp, ppg):
    assert resp.status_code == 200
    players = resp.get_json()["players"]
    assert len(players) == 1
    assert players[0]["player"] == "Season Guard"
    assert players[0]["ppg"] == ppg


def test_role_analysis_respects_query_season(
    admin_client, two_season_analytics_data
):
    s1, s2 = two_season_analytics_data
    _assert_roles(
        admin_client.get(
            f"/api/analytics/role_analysis?game_type=ALL&season={s1.id}"
        ),
        10.0,
    )
    _assert_roles(
        admin_client.get(
            f"/api/analytics/role_analysis?game_type=ALL&season={s2.id}"
        ),
        30.0,
    )


def test_role_analysis_respects_session_season(
    admin_client, two_season_analytics_data
):
    s1, s2 = two_season_analytics_data
    with admin_client.session_transaction() as sess:
        sess["current_season_id"] = s1.id
    _assert_roles(
        admin_client.get("/api/analytics/role_analysis?game_type=ALL"),
        10.0,
    )
    with admin_client.session_transaction() as sess:
        sess["current_season_id"] = s2.id
    _assert_roles(
        admin_client.get("/api/analytics/role_analysis?game_type=ALL"),
        30.0,
    )
