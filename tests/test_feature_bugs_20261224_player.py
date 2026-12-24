"""Focused regression tests for the 2026-12-24 player bug group.

Covers:
* FB-07: player game-detail quarterly stats count free throws as field goals,
  while preserving legacy FT coverage from GameEvent rows.
* FB-08: public share player season averages include DNP (00:00) rows.
* FB-09: home dashboard player count leaks other teams' players.
"""

import re
from datetime import datetime, timedelta

from core.models import (
    Game,
    GameEvent,
    Player,
    PlayerStat,
    ShareLink,
    ShotEvent,
    Team,
)
from core.services.analytics_service import AnalyticsService


def _make_game(db_session, team_id, sort_date="2024-01-01", opponent="Opponent"):
    game = Game(
        team_id=team_id,
        date="01-01-2024",
        opponent=opponent,
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
    )
    db_session.add(game)
    db_session.flush()
    return game


def _add_stat(db_session, game, name, minutes="20:00", **kwargs):
    stat = PlayerStat(game_id=game.id, player_name=name, minutes=minutes, **kwargs)
    db_session.add(stat)
    db_session.flush()
    return stat


def _add_shot(db_session, game, name, shot_type, result, points, quarter):
    shot = ShotEvent(
        game_id=game.id,
        player_name=name,
        shot_type=shot_type,
        result=result,
        points=points,
        quarter=quarter,
    )
    db_session.add(shot)
    db_session.flush()
    return shot


def _add_event(db_session, game, name, event_type, quarter, detail=None,
               shot_attempt=None):
    event = GameEvent(
        game_id=game.id,
        event_type=event_type,
        player_name=name,
        quarter=quarter,
        detail=detail,
        shot_attempt=shot_attempt,
    )
    db_session.add(event)
    db_session.flush()
    return event


# ---------------------------------------------------------------------------
# FB-07: quarterly stats must not count free throws as field goals
# ---------------------------------------------------------------------------


def test_player_game_detail_quarterly_ft_rows_do_not_count_as_fg(
    db_session, default_team
):
    """Live-v2 persists both GameEvent FT_MADE and ShotEvent shot_type='ft'."""
    game = _make_game(db_session, default_team.id)
    _add_stat(
        db_session, game, "QB Player", minutes="24:00",
        points=12, fgm=4, fga=6, ftm=4, fta=4,
    )

    # Q1: 2/2 FG + 2/2 FT; Q2: 2/4 FG + 2/2 FT
    _add_shot(db_session, game, "QB Player", "2pt", "made", 2, 1)
    _add_shot(db_session, game, "QB Player", "2pt", "made", 2, 1)
    _add_shot(db_session, game, "QB Player", "ft", "made", 1, 1)
    _add_shot(db_session, game, "QB Player", "ft", "made", 1, 1)
    _add_event(db_session, game, "QB Player", "FT_MADE", 1)
    _add_event(db_session, game, "QB Player", "FT_MADE", 1)

    _add_shot(db_session, game, "QB Player", "2pt", "made", 2, 2)
    _add_shot(db_session, game, "QB Player", "2pt", "made", 2, 2)
    _add_shot(db_session, game, "QB Player", "2pt", "missed", 0, 2)
    _add_shot(db_session, game, "QB Player", "2pt", "missed", 0, 2)
    _add_shot(db_session, game, "QB Player", "ft", "made", 1, 2)
    _add_shot(db_session, game, "QB Player", "ft", "made", 1, 2)
    _add_event(db_session, game, "QB Player", "FT_MADE", 2)
    _add_event(db_session, game, "QB Player", "FT_MADE", 2)
    db_session.commit()

    detail = AnalyticsService.build_player_game_detail(
        "QB Player", game_type="ALL", game_id=game.id, team_id=default_team.id
    )
    q1 = detail["quarterly_stats"]["Q1"]
    q2 = detail["quarterly_stats"]["Q2"]

    assert (q1["fgm"], q1["fga"]) == (2, 2)
    assert (q1["ftm"], q1["fta"], q1["pts"]) == (2, 2, 6)
    assert (q2["fgm"], q2["fga"]) == (2, 4)
    assert (q2["ftm"], q2["fta"], q2["pts"]) == (2, 2, 6)
    assert detail["quarter_chart_data"]["fg_pct"][0] == 100.0
    assert detail["quarter_chart_data"]["fg_pct"][1] == 50.0


def test_player_game_detail_quarterly_legacy_game_event_free_throws(
    db_session, default_team
):
    """Legacy /live-game saves FTs only as GameEvent FT detail {ftm, fta}."""
    game = _make_game(db_session, default_team.id)
    _add_stat(
        db_session, game, "Legacy FT", minutes="20:00",
        points=5, fgm=1, fga=2, ftm=3, fta=4,
    )

    _add_shot(db_session, game, "Legacy FT", "2pt", "made", 2, 1)
    _add_event(db_session, game, "Legacy FT", "FT", 1,
               detail='{"ftm": 2, "fta": 2}')

    _add_shot(db_session, game, "Legacy FT", "2pt", "missed", 0, 2)
    _add_event(db_session, game, "Legacy FT", "FT_MISS", 2)
    _add_event(db_session, game, "Legacy FT", "FT_MADE", 2)
    db_session.commit()

    detail = AnalyticsService.build_player_game_detail(
        "Legacy FT", game_type="ALL", game_id=game.id, team_id=default_team.id
    )
    q1 = detail["quarterly_stats"]["Q1"]
    q2 = detail["quarterly_stats"]["Q2"]

    assert (q1["fgm"], q1["fga"]) == (1, 1)
    assert (q1["ftm"], q1["fta"], q1["pts"]) == (2, 2, 4)
    assert (q2["fgm"], q2["fga"]) == (0, 1)
    assert (q2["ftm"], q2["fta"], q2["pts"]) == (1, 2, 1)


def test_player_game_detail_quarterly_ft_shot_events_without_game_events(
    db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    _add_stat(
        db_session, game, "FT Shots Only", minutes="20:00",
        points=3, fgm=1, fga=1, ftm=1, fta=2,
    )
    _add_shot(db_session, game, "FT Shots Only", "2pt", "made", 2, 1)
    _add_shot(db_session, game, "FT Shots Only", "ft", "made", 1, 1)
    _add_shot(db_session, game, "FT Shots Only", "ft", "missed", 0, 1)
    db_session.commit()

    detail = AnalyticsService.build_player_game_detail(
        "FT Shots Only", game_type="ALL", game_id=game.id, team_id=default_team.id
    )
    q1 = detail["quarterly_stats"]["Q1"]

    assert (q1["fgm"], q1["fga"]) == (1, 1)
    assert (q1["ftm"], q1["fta"], q1["pts"]) == (1, 2, 3)
    assert detail["quarter_chart_data"]["fg_pct"][0] == 100.0


def test_player_game_detail_quarterly_without_free_throws(
    db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    _add_stat(
        db_session, game, "No FT", minutes="20:00",
        points=5, fgm=2, fga=3, tpm=1, tpa=2,
    )
    _add_shot(db_session, game, "No FT", "3pt", "made", 3, 1)
    _add_shot(db_session, game, "No FT", "3pt", "missed", 0, 1)
    _add_shot(db_session, game, "No FT", "2pt", "made", 2, 1)
    db_session.commit()

    detail = AnalyticsService.build_player_game_detail(
        "No FT", game_type="ALL", game_id=game.id, team_id=default_team.id
    )
    q1 = detail["quarterly_stats"]["Q1"]

    assert (q1["fgm"], q1["fga"]) == (2, 3)
    assert (q1["tpm"], q1["tpa"]) == (1, 2)
    assert (q1["ftm"], q1["fta"], q1["pts"]) == (0, 0, 5)
    assert detail["quarter_chart_data"]["fg_pct"][0] == 66.7
    assert detail["quarter_chart_data"]["tp_pct"][0] == 50.0


# ---------------------------------------------------------------------------
# FB-08: public share player averages exclude DNP rows
# ---------------------------------------------------------------------------


def test_public_share_player_averages_exclude_dnp_rows(
    client, db_session, default_team
):
    player = Player(
        team_id=default_team.id,
        name="Share DNP",
        email="secret-share@example.com",
    )
    db_session.add(player)
    db_session.flush()

    played_game = _make_game(db_session, default_team.id, "2024-02-01")
    dnp_game = _make_game(db_session, default_team.id, "2024-02-02")
    zero_game = _make_game(db_session, default_team.id, "2024-02-03")

    _add_stat(
        db_session, played_game, "Share DNP", minutes="20:00",
        points=12, reb=4, ast=2, stl=1, blk=1, tov=1,
    )
    _add_stat(db_session, dnp_game, "Share DNP", minutes="00:00", points=0)
    _add_stat(db_session, zero_game, "Share DNP", minutes="0", points=0)

    link = ShareLink(
        team_id=default_team.id,
        target_type="player",
        target_id=player.id,
        token="fb08-dnp-token",
        expires_at=datetime.utcnow() + timedelta(days=7),
        revoked=False,
    )
    db_session.add(link)
    db_session.commit()

    resp = client.get("/s/fb08-dnp-token")
    assert resp.status_code == 200
    payload = resp.get_json()
    averages = payload["season_averages"]

    assert averages["games_played"] == 1
    assert averages["points"] == 12.0
    assert averages["reb"] == 4.0
    assert averages["ast"] == 2.0
    assert averages["stl"] == 1.0
    assert averages["blk"] == 1.0
    assert averages["tov"] == 1.0
    assert "secret-share@example.com" not in resp.get_data(as_text=True)


# ---------------------------------------------------------------------------
# FB-09: home dashboard player count is team-scoped
# ---------------------------------------------------------------------------


def test_home_dashboard_player_count_excludes_other_team_players(
    admin_client, db_session, default_team, default_org
):
    own_game = _make_game(db_session, default_team.id, "2024-03-01")
    for name in ("Alpha", "Beta", "Gamma"):
        _add_stat(db_session, own_game, name, minutes="20:00", points=5)

    other_team = Team(
        name="Other Team", organization_id=default_org.id, slug="other-team"
    )
    db_session.add(other_team)
    db_session.flush()
    other_game = _make_game(
        db_session, other_team.id, "2024-03-02", opponent="Us"
    )
    _add_stat(db_session, other_game, "Outside Star", minutes="20:00", points=9)
    db_session.commit()

    resp = admin_client.get("/")
    assert resp.status_code == 200
    html = resp.get_data(as_text=True)
    match = re.search(
        r"Active Players\s*</div>\s*<div class=\"value\">(\d+)</div>", html
    )
    assert match is not None
    assert int(match.group(1)) == 3
    assert "Outside Star" not in html
