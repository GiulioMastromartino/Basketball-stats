"""Regression tests for legacy FT/OPP detail parsing and score progression clamping.

Covers FB-03 (legacy FT detail agreement across recap/report/PDF/lineup/win
probability/import), FB-04 (negative team_score clamp in the report timeline),
and FB-06 (OPP_SCORE parsing of dict/Python-literal/numeric details).
"""

from types import SimpleNamespace

import pytest

from core import game_recap
from core.advanced_pdf_reports import _event_team_points as pdf_event_team_points
from core.models import GameEvent, LineupSegment
from core.services.game_service import (
    _score_delta_for_event,
    create_game_from_live_data,
)
from core.services.lineup_service import (
    _parse_opp_score_points,
    parse_ft_event,
    process_game_lineups,
)
from core.services.report_service import (
    _build_time_progression,
    _event_team_points as report_event_team_points,
)
from core.win_probability import _score_delta


# =============================================================================
# FB-03 — legacy FT detail parsing agreement
# =============================================================================

FT_MAKES_1 = ['"1"', "1", 1, '{"ftm": 1}', {"ftm": 1}]
FT_MAKES_2 = ['"2"', "2", 2, '{"ftm": 2}', {"ftm": 2}]


def _ft_event(detail, shot_attempt=None):
    return SimpleNamespace(
        event_type="FT",
        detail=detail,
        shot_attempt=shot_attempt,
        player_name="Shooter",
    )


@pytest.mark.unit
@pytest.mark.parametrize("detail", FT_MAKES_1)
def test_fb03_single_ft_make_consumers_agree(detail):
    event = _ft_event(detail)
    assert game_recap._team_points_for_event(event) == 1
    assert report_event_team_points(event) == 1
    assert pdf_event_team_points(event) == 1
    assert _score_delta_for_event(event) == 1
    assert _score_delta(event) == 1


@pytest.mark.unit
@pytest.mark.parametrize("detail", FT_MAKES_2)
def test_fb03_two_ft_makes_consumers_agree(detail):
    event = _ft_event(detail)
    assert game_recap._team_points_for_event(event) == 2
    assert report_event_team_points(event) == 2
    assert pdf_event_team_points(event) == 2
    assert _score_delta_for_event(event) == 2
    assert _score_delta(event) == 2


@pytest.mark.unit
@pytest.mark.parametrize(
    "detail,expected",
    [
        ('"2"', (2, 2)),
        ("2", (2, 2)),
        (2, (2, 2)),
        ('"1"', (1, 1)),
        ("1", (1, 1)),
        (1, (1, 1)),
        ('{"ftm": 2}', (2, 2)),
        ({"ftm": 2}, (2, 2)),
    ],
)
def test_fb03_parse_ft_event_legacy_numeric(detail, expected):
    assert parse_ft_event(detail) == expected


@pytest.mark.unit
def test_fb03_existing_ft_semantics_preserved():
    assert parse_ft_event({"ftm": 2, "fta": 2}) == (2, 2)
    assert parse_ft_event({"ftm": 0, "fta": 1}) == (0, 1)
    assert parse_ft_event('{"ftm": 2, "fta": 2}') == (2, 2)
    assert parse_ft_event("{'ftm': 1, 'fta': 1}") == (1, 1)
    assert parse_ft_event({"fta": 1}, shot_attempt="made") == (1, 1)
    assert parse_ft_event({"fta": 2}, shot_attempt="missed") == (0, 2)
    assert parse_ft_event({"points": 1}, shot_attempt="made") == (1, 1)
    assert parse_ft_event({"points": 0}, shot_attempt="missed") == (0, 1)
    assert parse_ft_event(None, shot_attempt="made") == (1, 1)
    assert parse_ft_event(None) == (0, 1)
    assert parse_ft_event(float("nan")) == (0, 1)

    # Consumers keep the explicit-dict / shot_attempt fallback and None semantics.
    for detail, shot_attempt, expected in [
        ({"ftm": 2, "fta": 2}, None, 2),
        ({"ftm": 0, "fta": 1}, None, 0),
        ({"points": 1}, "made", 1),
        ({"points": 0}, "missed", 0),
        (None, "made", 1),
        (None, None, 0),
        (float("nan"), None, 0),
    ]:
        event = _ft_event(detail, shot_attempt=shot_attempt)
        assert report_event_team_points(event) == expected
        assert pdf_event_team_points(event) == expected
        assert _score_delta_for_event(event) == expected
        assert _score_delta(event) == expected


@pytest.mark.unit
@pytest.mark.parametrize(
    "detail",
    [
        {"ftm": "abc"},
        {"ftm": float("nan")},
        {"ftm": float("inf")},
        '{"ftm": "abc"}',
        '{"ftm": NaN}',
        '{"ftm": Infinity}',
    ],
)
def test_fb03_non_convertible_ftm_falls_back_to_shot_attempt(detail):
    event = _ft_event(detail, shot_attempt="made")
    assert report_event_team_points(event) == 1
    assert pdf_event_team_points(event) == 1
    assert _score_delta_for_event(event) == 1
    assert _score_delta(event) == 1
    event_missed = _ft_event(detail, shot_attempt="missed")
    assert report_event_team_points(event_missed) == 0
    assert pdf_event_team_points(event_missed) == 0
    assert _score_delta_for_event(event_missed) == 0
    assert _score_delta(event_missed) == 0


@pytest.mark.unit
@pytest.mark.parametrize("detail", ["²", "² ", "³", "½"])
def test_fb03_unicode_digit_ft_detail_never_crashes(detail):
    """Superscript/fraction digits pass isdigit() but not int(); consumers
    must not raise and must fall back to shot_attempt."""
    event = _ft_event(detail, shot_attempt="made")
    assert report_event_team_points(event) == 1
    assert pdf_event_team_points(event) == 1
    assert _score_delta_for_event(event) == 1
    assert _score_delta(event) == 1
    assert parse_ft_event(detail, shot_attempt="made") == (1, 1)
    event_none = _ft_event(detail, shot_attempt=None)
    assert report_event_team_points(event_none) == 0
    assert pdf_event_team_points(event_none) == 0
    assert _score_delta_for_event(event_none) == 0
    assert _score_delta(event_none) == 0


@pytest.mark.integration
def test_fb03_import_unicode_digit_ft_detail_does_not_crash(db_session):
    payload = {
        "schema_version": 4,
        "game": {
            "date": "2026-04-02",
            "opponent": "Unicode FT Opponent",
            "team_score": 0,
            "opponent_score": 0,
            "game_type": "Season",
        },
        "player_stats": [],
        "shot_locations": [],
        "game_events": [
            {
                "type": "FT",
                "player": "Alice",
                "quarter": 1,
                "clockSeconds": 30,
                "timestamp": 1030,
                "detail": "²",
            }
        ],
    }
    game = create_game_from_live_data(payload)
    assert GameEvent.query.filter_by(game_id=game.id, event_type="FT").count() == 1


@pytest.mark.integration
@pytest.mark.parametrize(
    "detail,expected_attempt",
    [("2", "made"), (2, "made"), ("0", "missed")],
)
def test_fb03_import_numeric_ft_detail_derives_made_attempt(
    db_session, detail, expected_attempt
):
    payload = {
        "schema_version": 4,
        "game": {
            "date": "2026-04-01",
            "opponent": "Legacy FT Opponent",
            "team_score": 2,
            "opponent_score": 0,
            "game_type": "Season",
        },
        "player_stats": [],
        "shot_locations": [],
        "game_events": [
            {
                "type": "FT",
                "player": "Alice",
                "quarter": 1,
                "clockSeconds": 30,
                "timestamp": 1030,
                "detail": detail,
            }
        ],
    }
    game = create_game_from_live_data(payload)
    event = GameEvent.query.filter_by(game_id=game.id, event_type="FT").first()
    assert event is not None
    assert event.shot_attempt == expected_attempt


# =============================================================================
# FB-04 — negative team_score clamp in report timeline
# =============================================================================


@pytest.mark.unit
def test_fb04_time_progression_clamps_negative_team_score(db_session, sample_game):
    events = [
        SimpleNamespace(
            id=1,
            event_type="OPP_SCORE",
            detail='{"points": 0}',
            score_margin=-3,
            quarter=1,
            timestamp=100,
            time_remaining="10:00",
            game_seconds=None,
            shot_attempt=None,
            player_name=None,
            possession_number=None,
        ),
        SimpleNamespace(
            id=2,
            event_type="OPP_SCORE",
            detail='{"points": 2}',
            score_margin=0,
            quarter=1,
            timestamp=200,
            time_remaining="09:00",
            game_seconds=None,
            shot_attempt=None,
            player_name=None,
            possession_number=None,
        ),
    ]
    result = _build_time_progression(events, sample_game)
    progression = result["score_progression"]
    assert [entry["team_score"] for entry in progression] == [0, 2, 2]
    assert [entry["opp_score"] for entry in progression] == [0, 0, 2]
    assert all(entry["team_score"] >= 0 for entry in progression)


# =============================================================================
# FB-06 — _parse_opp_score_points handles dict / Python-literal / numeric
# =============================================================================


@pytest.mark.unit
@pytest.mark.parametrize(
    "detail",
    [
        {"points": 3},
        "{'points': 3}",
        '{"points": 3}',
        "3",
        3,
        3.0,
        "3.0",
    ],
)
def test_fb06_parse_opp_score_points_three(detail):
    assert _parse_opp_score_points(detail) == 3


@pytest.mark.unit
@pytest.mark.parametrize(
    "detail",
    [
        None, "", "not-a-dict", "{}", "[]", float("nan"), "NaN",
        {"points": float("inf")}, {"points": float("nan")},
        "{'points': 1e309}",
    ],
)
def test_fb06_parse_opp_score_points_fallbacks_to_two(detail):
    assert _parse_opp_score_points(detail) == 2


def _evt(db_session, game, **kw):
    base = dict(
        game_id=game.id,
        quarter=1,
        timestamp=1000,
        game_seconds=60,
        time_remaining="9:00",
        score_margin=0,
    )
    base.update(kw)
    evt = GameEvent(**base)
    db_session.add(evt)
    return evt


@pytest.mark.integration
def test_fb06_lineup_segment_python_literal_opp_score_three(db_session, sample_game):
    starters = ["S1", "S2", "S3", "S4", "S5"]
    _evt(
        db_session,
        sample_game,
        event_type="OPP_SCORE",
        detail="{'points': 3, 'shot_type': '3pt', 'result': 'made'}",
        timestamp=1200,
        game_seconds=180,
        possession_number=1,
    )
    for i, s in enumerate(starters):
        _evt(
            db_session,
            sample_game,
            event_type="SUB_OUT",
            player_name=s,
            timestamp=2000 + i * 10,
            game_seconds=300 + i * 10,
        )
        _evt(
            db_session,
            sample_game,
            event_type="SUB_IN",
            player_name=f"B{i}",
            timestamp=2001 + i * 10,
            game_seconds=300 + i * 10,
        )
    db_session.commit()
    events = (
        GameEvent.query.filter_by(game_id=sample_game.id)
        .order_by(GameEvent.timestamp)
        .all()
    )
    process_game_lineups(sample_game.id, events, None, sample_game.team_id)
    seg = (
        LineupSegment.query.filter_by(game_id=sample_game.id)
        .order_by(LineupSegment.start_timestamp)
        .first()
    )
    assert seg is not None
    assert seg.points_allowed == 3
