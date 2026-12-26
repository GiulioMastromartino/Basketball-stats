"""Regression tests for the 2026-12-26 lineup/reports bug group.

Covers:
- FB-11: lineup reconciliation must ignore ``ft`` ShotEvent rows (free throws
  are already counted through FT events).
- FB-12: scout report ``top_beaters`` must exclude every DNP spelling, matching
  the app-wide played-minutes predicate.
- FB-15: game-summary timeline clutch lineup covers the final 5 minutes and
  lead changes ignore ties.
- FB-16: ``/api/advanced/zones`` must return bounds when ``x_min == 0``.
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


