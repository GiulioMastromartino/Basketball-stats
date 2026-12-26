"""Regression tests for the 2026-12-26 lineup/reports bug group.

Covers:
- FB-11: lineup reconciliation must ignore ``ft`` ShotEvent rows (free throws
  are already counted through FT events).
- FB-12: scout report ``top_beaters`` must exclude every DNP spelling, matching
  the app-wide played-minutes predicate.
- FB-15: game-summary timeline clutch lineup covers the final 5 minutes and
  lead changes ignore ties.
- FB-16: ``/api/advanced/zones`` must return bounds when ``x_min == 0``.
- FB-13: ``/api/advanced/player/<name>/usage`` must exclude DNP rows.
"""

import json

import pytest

from core.models import (
    Game,
    GameEvent,
    Lineup,
    LineupSegment,
    PlayerLineupStats,
    PlayerStat,
    ShotZone,
)
from core.scout_report import build_scout
from core.services.game_service import create_game_from_live_data
from core.services.lineup_service import generate_lineup_hash
from core.services.report_service import _build_time_progression


# ---------------------------------------------------------------------------
# FB-11: FT ShotEvents double-counted by lineup reconciliation
# ---------------------------------------------------------------------------


def test_lineup_reconciliation_ignores_ft_shot_event(db_session, default_team):
    starters = ["A", "B", "C", "D", "E"]
    payload = {
        "schema_version": 4,
        "game": {
            "opponent": "FT Recon Opp",
            "date": "2026-03-20",
            "team_score": 3,
            "opponent_score": 0,
            "game_type": "Season",
        },
        "starting_lineup": starters,
        "player_stats": [
            {
                "player_name": "A",
                "minutes": "10:00",
                "points": 2,
                "fgm": 1,
                "fga": 1,
                "reb": 0,
            },
            {
                "player_name": "B",
                "minutes": "10:00",
                "points": 1,
                "ftm": 1,
                "fta": 1,
                "reb": 0,
            },
        ],
        "game_events": [
            {
                "type": "SHOT_2PT",
                "player_name": "A",
                "quarter": 1,
                "clock_seconds": 60,
                "timestamp": 1000,
                "shot_attempt": "made",
            },
            {
                "type": "FT_MADE",
                "player_name": "B",
                "quarter": 1,
                "clock_seconds": 90,
                "timestamp": 2000,
            },
        ],
        "shot_events": [
            {
                "player_name": "A",
                "quarter": 1,
                "shot_type": "2pt",
                "result": "made",
                "points": 2,
                "x_loc": 250,
                "y_loc": 80,
            },
            {
                "player_name": "B",
                "quarter": 1,
                "shot_type": "ft",
                "result": "made",
                "points": 1,
            },
        ],
    }

    game = create_game_from_live_data(payload, team_id=default_team.id)
    db_session.commit()

    segments = LineupSegment.query.filter_by(game_id=game.id).all()
    assert segments
    assert game.team_score == 3
    assert sum(s.points_scored or 0 for s in segments) == 3

    rows = PlayerLineupStats.query.filter(
        PlayerLineupStats.lineup_segment_id.in_([s.id for s in segments])
    ).all()
    points_by_player = {}
    for row in rows:
        points_by_player[row.player_name] = (
            points_by_player.get(row.player_name, 0) + (row.points or 0)
        )
    assert points_by_player.get("A", 0) == 2
    assert points_by_player.get("B", 0) == 1

    lineup = Lineup.query.filter_by(team_id=default_team.id).one()
    assert lineup.points_scored == 3
    assert lineup.ortg == pytest.approx(150.0)


# ---------------------------------------------------------------------------
# FB-12: scout report top_beaters includes DNP rows
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dnp_minutes", ["0:00", "0.0", "00:00:00", "DNP"])
def test_scout_top_beaters_excludes_dnp_rows(
    db_session, default_team, dnp_minutes
):
    for i in range(3):
        game = Game(
            date=f"0{i + 1}-03-2026",
            opponent="Scout Opp",
            team_score=80,
            opponent_score=70,
            result="W",
            game_type="Season",
            sort_date=f"2026-03-0{i + 1}",
            source="MANUAL",
            team_id=default_team.id,
        )
        db_session.add(game)
        db_session.flush()
        db_session.add(
            PlayerStat(
                game_id=game.id,
                player_name="Star",
                minutes="28:00",
                points=20,
                fgm=8,
                fga=15,
                tpm=2,
                tpa=5,
                ftm=2,
                fta=2,
                oreb=1,
                dreb=4,
                reb=5,
                ast=3,
                stl=1,
                blk=0,
                tov=1,
                pf=1,
            )
        )

    dnp_game = Game(
        date="04-03-2026",
        opponent="Scout Opp",
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date="2026-03-04",
        source="MANUAL",
        team_id=default_team.id,
    )
    db_session.add(dnp_game)
    db_session.flush()
    for name in ("Star", "BenchOnly"):
        db_session.add(
            PlayerStat(
                game_id=dnp_game.id,
                player_name=name,
                minutes=dnp_minutes,
                points=0,
                fgm=0,
                fga=0,
                tpm=0,
                tpa=0,
                ftm=0,
                fta=0,
                oreb=0,
                dreb=0,
                reb=0,
                ast=0,
                stl=0,
                blk=0,
                tov=0,
                pf=0,
            )
        )
    db_session.commit()

    scout = build_scout("Scout Opp", default_team.id, 5)
    top = scout["top_beaters"]
    assert [entry["player_name"] for entry in top] == ["Star"]
    assert top[0]["games"] == 3
    assert top[0]["avg_gmsc"] == pytest.approx(16.3)
    assert top[0]["avg_pts"] == pytest.approx(20.0)


# ---------------------------------------------------------------------------
# FB-15: clutch lineup window and lead changes across ties
# ---------------------------------------------------------------------------


def _make_timeline_game(db_session, team, date):
    game = Game(
        date=date,
        opponent="Timeline Opp",
        team_score=4,
        opponent_score=2,
        result="W",
        game_type="Season",
        sort_date=date,
        source="MANUAL",
        team_id=team.id,
    )
    db_session.add(game)
    db_session.flush()
    return game


def test_time_progression_clutch_lineup_uses_final_five_minutes(
    db_session, default_team
):
    players = ["S1", "S2", "S3", "S4", "S5"]
    game = _make_timeline_game(db_session, default_team, "2026-01-04")
    game.team_score = 2
    game.opponent_score = 0
    db_session.add(
        LineupSegment(
            game_id=game.id,
            start_timestamp=1,
            end_timestamp=9,
            quarter=1,
            players=players,
            lineup_hash=generate_lineup_hash(players),
            duration_seconds=480,
            possessions=10,
        )
    )
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="SHOT_2PT",
            player_name="S1",
            shot_attempt="made",
            quarter=4,
            time_remaining="03:00",
            score_margin=2,
            timestamp=1000,
            game_seconds=2220,
        )
    )
    db_session.commit()

    events = (
        GameEvent.query.filter_by(game_id=game.id)
        .order_by(GameEvent.timestamp)
        .all()
    )
    progression = _build_time_progression(events, game)

    assert sorted(progression["lineup_snapshots"]["clutch"]) == sorted(players)


def test_time_progression_lead_changes_ignore_ties(db_session, default_team):
    game = _make_timeline_game(db_session, default_team, "2026-01-05")
    db_session.add_all(
        [
            GameEvent(
                game_id=game.id,
                event_type="OPP_SCORE",
                quarter=1,
                timestamp=100,
                time_remaining="09:00",
                game_seconds=60,
                score_margin=-2,
                detail=json.dumps(
                    {"points": 2, "shot_type": "2pt", "result": "made"}
                ),
            ),
            GameEvent(
                game_id=game.id,
                event_type="SHOT_2PT",
                player_name="S1",
                shot_attempt="made",
                quarter=1,
                timestamp=200,
                time_remaining="08:00",
                game_seconds=120,
                score_margin=0,
            ),
            GameEvent(
                game_id=game.id,
                event_type="SHOT_2PT",
                player_name="S1",
                shot_attempt="made",
                quarter=1,
                timestamp=300,
                time_remaining="07:00",
                game_seconds=180,
                score_margin=2,
            ),
        ]
    )
    db_session.commit()

    events = (
        GameEvent.query.filter_by(game_id=game.id)
        .order_by(GameEvent.timestamp)
        .all()
    )
    progression = _build_time_progression(events, game)

    assert [p["margin"] for p in progression["score_progression"]] == [-2, 0, 2]
    assert progression["lead_changes"] == 1


# ---------------------------------------------------------------------------
# FB-16: /api/advanced/zones drops bounds when x_min == 0
# ---------------------------------------------------------------------------


def test_advanced_zones_returns_bounds_with_zero_x_min(
    auth_client, db_session
):
    db_session.add_all(
        [
            ShotZone(
                zone_name="TestRim",
                zone_type="Paint",
                expected_value=1.20,
                x_min=210,
                x_max=290,
                y_min=0,
                y_max=100,
            ),
            ShotZone(
                zone_name="TestMidrange",
                zone_type="Midrange",
                expected_value=0.75,
                x_min=0,
                x_max=500,
                y_min=100,
                y_max=350,
            ),
            ShotZone(
                zone_name="TestFT",
                zone_type="FT",
                expected_value=0.75,
                x_min=None,
                x_max=None,
                y_min=None,
                y_max=None,
            ),
        ]
    )
    db_session.commit()

    response = auth_client.get("/api/advanced/zones")
    assert response.status_code == 200
    zones = {z["name"]: z for z in response.get_json()["zones"]}

    assert zones["TestRim"]["bounds"] == {
        "x_min": 210.0,
        "x_max": 290.0,
        "y_min": 0.0,
        "y_max": 100.0,
    }
    assert zones["TestMidrange"]["bounds"] == {
        "x_min": 0.0,
        "x_max": 500.0,
        "y_min": 100.0,
        "y_max": 350.0,
    }
    assert zones["TestFT"]["bounds"] is None


# ---------------------------------------------------------------------------
# FB-13: /api/advanced/player/<name>/usage counts DNP rows as games
# ---------------------------------------------------------------------------


def _make_usage_game(db_session, team, date, opponent):
    game = Game(
        date=date,
        opponent=opponent,
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date=date,
        source="MANUAL",
        team_id=team.id,
    )
    db_session.add(game)
    db_session.flush()
    return game


def _usage_stat(game_id, player_name, *, minutes, fga=0, fta=0, tov=0, points=0):
    return PlayerStat(
        game_id=game_id,
        player_name=player_name,
        minutes=minutes,
        points=points,
        fga=fga,
        fta=fta,
        tov=tov,
    )


def test_usage_endpoint_excludes_dnp_rows_and_matches_played_only(
    auth_client, db_session, default_team
):
    g1 = _make_usage_game(db_session, default_team, "2026-01-01", "Usage Opp")
    g2 = _make_usage_game(db_session, default_team, "2026-01-02", "Usage Opp")

    db_session.add_all(
        [
            # G1: identical played lines for the DNP-case player and the
            # played-only control.
            _usage_stat(g1.id, "Usage DNP", minutes="30:00", fga=10, fta=2, tov=3, points=12),
            _usage_stat(g1.id, "Usage Control", minutes="30:00", fga=10, fta=2, tov=3, points=12),
            _usage_stat(g1.id, "Usage Teammate", minutes="30:00", fga=54, fta=11, tov=9, points=20),
            # Missing-minutes variant: fallback must use played games only.
            _usage_stat(g1.id, "No Minutes DNP", minutes=None, fga=10, fta=2, tov=3, points=12),
            _usage_stat(g1.id, "No Minutes Control", minutes=None, fga=10, fta=2, tov=3, points=12),
            # G2: DNP rows for both DNP-case players; teammate played.
            _usage_stat(g2.id, "Usage DNP", minutes="00:00"),
            _usage_stat(g2.id, "No Minutes DNP", minutes="00:00"),
            _usage_stat(g2.id, "Usage Teammate", minutes="30:00", fga=54, fta=11, tov=9, points=20),
            # All-DNP player: must behave like a player with no games.
            _usage_stat(g2.id, "Bench Only", minutes="00:00"),
        ]
    )
    db_session.commit()

    dnp = auth_client.get("/api/advanced/player/Usage%20DNP/usage")
    control = auth_client.get("/api/advanced/player/Usage%20Control/usage")
    assert dnp.status_code == 200
    assert control.status_code == 200
    dnp_data = dnp.get_json()
    control_data = control.get_json()
    assert dnp_data["games"] == 1
    assert control_data["games"] == 1
    assert dnp_data["player_possessions"] == pytest.approx(13.88)
    assert dnp_data["usage_rate"] == pytest.approx(control_data["usage_rate"])

    no_min_dnp = auth_client.get("/api/advanced/player/No%20Minutes%20DNP/usage")
    no_min_control = auth_client.get("/api/advanced/player/No%20Minutes%20Control/usage")
    assert no_min_dnp.status_code == 200
    assert no_min_control.status_code == 200
    no_min_dnp_data = no_min_dnp.get_json()
    no_min_control_data = no_min_control.get_json()
    assert no_min_dnp_data["games"] == 1
    assert no_min_dnp_data["usage_rate"] == pytest.approx(
        no_min_control_data["usage_rate"]
    )
    assert no_min_dnp_data["usage_rate"] > 0


def test_usage_endpoint_all_dnp_player_returns_404(
    auth_client, db_session, default_team
):
    game = _make_usage_game(db_session, default_team, "2026-01-03", "DNP Opp")
    db_session.add_all(
        [
            _usage_stat(game.id, "Bench Only", minutes="00:00"),
            _usage_stat(
                game.id, "Played Teammate", minutes="30:00",
                fga=10, fta=2, tov=3, points=12,
            ),
        ]
    )
    db_session.commit()

    response = auth_client.get("/api/advanced/player/Bench%20Only/usage")
    assert response.status_code == 404
    assert response.get_json() == {"error": "No data found"}
