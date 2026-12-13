"""Regression tests for located opponent misses.

The live tracker logs every opponent attempt as ``OPP_SCORE`` with a JSON
``detail`` blob carrying ``result`` ("made"/"missed") and ``shot_type``.
Since the miss-location feature, misses can also carry ``x_loc``/``y_loc``
(either inside ``detail`` or mirrored at the top level).

These tests lock two guarantees:
1. The flat LIVE import path persists opponent coordinates/zones that live
   only inside ``detail`` (parity with the nested import path).
2. ``build_game_detail`` surfaces located misses in ``opponent_shots`` with
   their real result instead of dropping them / forcing "made".
"""

import pytest

from core.models import GameEvent
from core.services.analytics_service import AnalyticsService
from core.services.game_service import create_game_from_live_data


def _payload():
    return {
        "date": "2024-05-01",
        "opponent": "Opp Shot Test",
        "team_score": 10,
        "opponent_score": 7,
        "game_type": "Season",
        "schema_version": 1,
        "player_stats": {},
        "shot_locations": [],
        "game_events": [
            {
                "type": "OPP_SCORE",
                "detail": {
                    "points": 2,
                    "shot_type": "2pt",
                    "result": "made",
                    "x_loc": 250,
                    "y_loc": 60,
                },
                "quarter": 1,
                "timestamp": 1000,
            },
            {
                # Location lives only inside detail (rescue-file style).
                "type": "OPP_SCORE",
                "detail": {
                    "points": 0,
                    "shot_type": "2pt",
                    "result": "missed",
                    "x_loc": 120,
                    "y_loc": 180,
                },
                "quarter": 1,
                "timestamp": 2000,
            },
            {
                # Location mirrored at the top level (live-tracker style).
                "type": "OPP_SCORE",
                "detail": {
                    "points": 0,
                    "shot_type": "3pt",
                    "result": "missed",
                },
                "x_loc": 60,
                "y_loc": 300,
                "quarter": 2,
                "timestamp": 3000,
            },
            {
                "type": "OPP_SCORE",
                "detail": {"points": 1, "shot_type": "ft", "result": "made"},
                "quarter": 2,
                "timestamp": 4000,
            },
            {
                "type": "OPP_SCORE",
                "detail": {"points": 0, "shot_type": "ft", "result": "missed"},
                "quarter": 2,
                "timestamp": 5000,
            },
        ],
    }


@pytest.mark.integration
def test_flat_import_persists_detail_only_opponent_location(db_session, default_team):
    game = create_game_from_live_data(_payload(), team_id=default_team.id)

    events = (
        GameEvent.query.filter_by(game_id=game.id)
        .order_by(GameEvent.timestamp)
        .all()
    )
    opp_events = [e for e in events if e.event_type == "OPP_SCORE"]
    assert len(opp_events) == 5

    # 2PT miss carried coordinates only inside detail -> must be persisted.
    detail_only_miss = opp_events[1]
    assert detail_only_miss.x_loc == pytest.approx(120)
    assert detail_only_miss.y_loc == pytest.approx(180)
    assert detail_only_miss.zone is not None

    # 3PT miss carried coordinates at the top level.
    top_level_miss = opp_events[2]
    assert top_level_miss.x_loc == pytest.approx(60)
    assert top_level_miss.y_loc == pytest.approx(300)
    assert top_level_miss.zone is not None

    # Free throws never have a court location.
    for ft_event in opp_events[3:]:
        assert ft_event.x_loc is None
        assert ft_event.y_loc is None


@pytest.mark.integration
def test_game_detail_includes_located_opponent_misses(db_session, default_team):
    game = create_game_from_live_data(_payload(), team_id=default_team.id)

    detail = AnalyticsService.build_game_detail(game.id)
    opponent_shots = detail["opponent_shots"]

    assert len(opponent_shots) == 3, "Only located 2PT/3PT shots are charted"

    results = sorted(shot["result"] for shot in opponent_shots)
    assert results == ["made", "missed", "missed"]

    missed = [s for s in opponent_shots if s["result"] == "missed"]
    assert len(missed) == 2
    for shot in missed:
        assert shot["x"] is not None and shot["y"] is not None
        assert shot["points"] == 0
        assert shot["shot_type"] in {"2pt", "3pt"}
