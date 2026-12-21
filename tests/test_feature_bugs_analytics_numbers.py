"""Regression tests for analytics number bugs (FB-17 .. FB-20).

Covers:
* FB-17: player_progression FG% returned on a 0-100 scale, not x100.
* FB-18: multi_compare shooting percentages returned on a 0-100 scale.
* FB-19: development-goal shooting percentages weighted by makes/attempts.
* FB-20: game-detail USG% uses play usage (no -OREB) and renders usg_pct.
"""

import pytest

from core.dev_goals import goal_progress
from core.models import DevelopmentGoal, Game, PlayerStat
from core.services.analytics_service import AnalyticsService


def _make_game(db_session, team_id, date, sort_date):
    game = Game(
        team_id=team_id,
        date=date,
        opponent="Analytics Opponent",
        team_score=70,
        opponent_score=60,
        result="W",
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
    )
    db_session.add(game)
    db_session.flush()
    return game


# ---------------------------------------------------------------------------
# FB-17: player_progression FG% scaling
# ---------------------------------------------------------------------------


def test_player_progression_fg_pct_is_0_100_scale(
    admin_client, sample_game, sample_player_stats
):
    resp = admin_client.get(
        "/api/analytics/player_progression?player=John%20Doe"
    )
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["fg_pct"] == [pytest.approx(50.0)]
    assert all(0.0 <= v <= 100.0 for v in data["fg_pct"])


# ---------------------------------------------------------------------------
# FB-18: multi_compare shooting percentage scaling
# ---------------------------------------------------------------------------


def test_multi_compare_shooting_percentages_are_0_100_scale(
    admin_client, sample_game, sample_player_stats
):
    resp = admin_client.get(
        "/api/analytics/multi_compare"
        "?players=John%20Doe"
        "&stats=fg_pct&stats=3p_pct&stats=ft_pct"
    )
    assert resp.status_code == 200
    datasets = {d["label"]: d["data"] for d in resp.get_json()["datasets"]}
    assert datasets["John Doe (FG_PCT)"] == [pytest.approx(50.0)]
    assert datasets["John Doe (3P_PCT)"] == [pytest.approx(40.0)]
    assert datasets["John Doe (FT_PCT)"] == [pytest.approx(66.7)]


def test_percentage_fallbacks_stay_float_when_stored_value_missing(
    admin_client, db_session, default_team
):
    game = _make_game(db_session, default_team.id, "04-03-2024", "2024-03-04")
    db_session.add(
        PlayerStat(
            game_id=game.id,
            player_name="Null Pct",
            minutes="20:00",
            fg_percent=None,
            tp_percent=None,
            ft_percent=None,
        )
    )
    db_session.commit()

    progression = admin_client.get(
        "/api/analytics/player_progression?player=Null%20Pct"
    ).get_json()
    assert progression["fg_pct"] == [0.0]
    assert isinstance(progression["fg_pct"][0], float)

    datasets = {
        d["label"]: d["data"]
        for d in admin_client.get(
            "/api/analytics/multi_compare"
            "?players=Null%20Pct"
            "&stats=fg_pct&stats=3p_pct&stats=ft_pct"
        ).get_json()["datasets"]
    }
    for label in ("Null Pct (FG_PCT)", "Null Pct (3P_PCT)", "Null Pct (FT_PCT)"):
        assert datasets[label] == [0.0]
        assert isinstance(datasets[label][0], float)


# ---------------------------------------------------------------------------
# FB-19: development goal percentages weighted by makes/attempts
# ---------------------------------------------------------------------------


def test_goal_progress_fg_percent_is_attempt_weighted(
    db_session, default_team
):
    g1 = _make_game(db_session, default_team.id, "01-03-2024", "2024-03-01")
    g2 = _make_game(db_session, default_team.id, "02-03-2024", "2024-03-02")
    db_session.add_all([
        PlayerStat(
            game_id=g1.id,
            player_name="Goal Guy",
            minutes="20:00",
            fgm=1,
            fga=2,
            fg_percent=50.0,
        ),
        PlayerStat(
            game_id=g2.id,
            player_name="Goal Guy",
            minutes="20:00",
            fgm=9,
            fga=10,
            fg_percent=90.0,
        ),
    ])
    goal = DevelopmentGoal(
        team_id=default_team.id,
        player_name="Goal Guy",
        metric="fg_percent",
        target=75.0,
        window=5,
    )
    db_session.add(goal)
    db_session.commit()

    progress = goal_progress(goal)
    # (1 + 9) / (2 + 10) * 100 = 83.3%, not mean(50, 90) = 70.0%
    assert progress["current"] == 83.3
    assert progress["achieved"] is True
    assert progress["remaining"] == 0.0
    assert progress["games_used"] == 2


def test_goal_progress_ft_percent_is_attempt_weighted(
    db_session, default_team
):
    g1 = _make_game(db_session, default_team.id, "01-03-2024", "2024-03-01")
    g2 = _make_game(db_session, default_team.id, "02-03-2024", "2024-03-02")
    db_session.add_all([
        PlayerStat(
            game_id=g1.id,
            player_name="Ft Guy",
            minutes="20:00",
            ftm=1,
            fta=2,
            ft_percent=50.0,
        ),
        PlayerStat(
            game_id=g2.id,
            player_name="Ft Guy",
            minutes="20:00",
            ftm=9,
            fta=10,
            ft_percent=90.0,
        ),
    ])
    goal = DevelopmentGoal(
        team_id=default_team.id,
        player_name="Ft Guy",
        metric="ft_percent",
        target=75.0,
        window=5,
    )
    db_session.add(goal)
    db_session.commit()

    progress = goal_progress(goal)
    assert progress["current"] == 83.3
    assert progress["achieved"] is True
    assert progress["games_used"] == 2


def test_goal_progress_counting_metric_remains_arithmetic_mean(
    db_session, default_team
):
    g1 = _make_game(db_session, default_team.id, "01-03-2024", "2024-03-01")
    g2 = _make_game(db_session, default_team.id, "02-03-2024", "2024-03-02")
    db_session.add_all([
        PlayerStat(game_id=g1.id, player_name="Pts Guy", minutes="20:00", points=10),
        PlayerStat(game_id=g2.id, player_name="Pts Guy", minutes="20:00", points=30),
    ])
    goal = DevelopmentGoal(
        team_id=default_team.id,
        player_name="Pts Guy",
        metric="points",
        target=20.0,
        window=5,
    )
    db_session.add(goal)
    db_session.commit()

    progress = goal_progress(goal)
    assert progress["current"] == 20.0
    assert progress["achieved"] is True


# ---------------------------------------------------------------------------
# FB-20: game-detail USG% formula and rendering
# ---------------------------------------------------------------------------


@pytest.fixture
def usage_game(db_session, default_team):
    game = _make_game(db_session, default_team.id, "05-03-2024", "2024-03-05")
    db_session.add_all([
        PlayerStat(
            game_id=game.id,
            player_name="Usage A",
            minutes="30:00",
            points=12,
            fgm=5,
            fga=10,
            fg_percent=50.0,
            tpm=1,
            tpa=3,
            tp_percent=33.3,
            ftm=1,
            fta=2,
            ft_percent=50.0,
            oreb=5,
            dreb=3,
            reb=8,
            ast=2,
            stl=1,
            blk=0,
            tov=3,
            pf=1,
            plus_minus=0,
        ),
        PlayerStat(
            game_id=game.id,
            player_name="Usage B",
            minutes="28:00",
            points=30,
            fgm=12,
            fga=20,
            fg_percent=60.0,
            tpm=3,
            tpa=8,
            tp_percent=37.5,
            ftm=3,
            fta=4,
            ft_percent=75.0,
            oreb=1,
            dreb=4,
            reb=5,
            ast=3,
            stl=0,
            blk=1,
            tov=2,
            pf=2,
            plus_minus=0,
        ),
    ])
    db_session.commit()
    return game


def test_game_detail_usg_pct_uses_play_usage_not_dean_oliver_possessions(
    db_session, usage_game
):
    detail = AnalyticsService.build_game_detail(usage_game.id)
    by_name = {p.player_name: p for p in detail["stats"]}

    # Plays used = FGA + 0.44*FTA + TOV (no -OREB).
    # A: 10 + 0.44*2 + 3 = 13.88; B: 20 + 0.44*4 + 2 = 23.76; total 37.64
    assert by_name["Usage A"].usage_possessions == pytest.approx(13.88)
    assert by_name["Usage B"].usage_possessions == pytest.approx(23.76)
    assert by_name["Usage A"].usg_pct == pytest.approx(36.9)
    assert by_name["Usage B"].usg_pct == pytest.approx(63.1)
    assert sum(p.usg_pct for p in detail["stats"]) == pytest.approx(100.0, abs=0.2)

    # Dean Oliver possessions remain unchanged for ORTG / PPP / Poss/40.
    assert by_name["Usage A"].possessions == pytest.approx(8.88)
    assert by_name["Usage B"].possessions == pytest.approx(22.76)


def test_game_detail_renders_usg_pct_column(admin_client, usage_game):
    resp = admin_client.get(f"/game/{usage_game.id}")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    advanced = html.split('id="advanced"', 1)[1].split("<!-- Tab 3:", 1)[0]

    assert ">36.9%<" in advanced
    assert ">63.1%<" in advanced
    assert ">100.0%<" in advanced
    # Old template rendered poss_per_40 (A: 11.84 -> 11.8, B: 32.51 -> 32.5)
    assert ">11.8<" not in advanced
    assert ">32.5<" not in advanced
