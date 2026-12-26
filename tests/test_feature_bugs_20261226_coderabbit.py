"""Regression tests for CodeRabbit CLI review findings (2026-12-26).

1. Visual report: downward margin correction must be reflected in the
   quarterly-flow delta (same actual change as the score worm).
2. Legacy evolution report: opening snapshot must stay chronological when the
   first event has no game_seconds (derive its quarter start).
3. Numeric detail parsers must reject non-finite JSON/Python numbers
   (NaN/Infinity) instead of raising during report/recap/curve generation.
4. Prior-season averages must retain populated legacy box scores with missing
   minutes while still excluding explicit DNP rows.
"""

import json
from types import SimpleNamespace

import pytest

from core.advanced_pdf_reports import AdvancedPDFReports, _parse_event_detail
from core.game_recap import _parse_detail_ftm, _parse_detail_points
from core.models import Game, PlayerStat
from core.services.evolution_report_service import EvolutionReportService
from core.services.game_service import _parse_detail_dict
from core.services.schema4_evolution_report_service import (
    Schema4EvolutionReportService,
)
from core.win_probability import _opponent_points_from_detail
from web.routes.main import _calculate_player_season_averages


# ---------------------------------------------------------------------------
# 1. Visual report downward margin correction
# ---------------------------------------------------------------------------


def test_downward_margin_correction_updates_quarterly_flow_delta():
    events = [
        SimpleNamespace(
            event_type="SHOT_3PT",
            player_name="Shooter",
            quarter=1,
            timestamp=1,
            game_seconds=10,
            time_remaining="09:50",
            detail=None,
            shot_attempt="made",
            score_margin=None,
        ),
        SimpleNamespace(
            event_type="OPP_SCORE",
            player_name=None,
            quarter=1,
            timestamp=2,
            game_seconds=20,
            time_remaining="09:40",
            detail=json.dumps(
                {"points": 2, "shot_type": "2pt", "result": "made"}
            ),
            shot_attempt=None,
            score_margin=0,
        ),
    ]
    game = SimpleNamespace(team_score=2, opponent_score=2, id=1)

    worm = AdvancedPDFReports._build_score_worm(events, game)
    flow = AdvancedPDFReports._build_quarterly_flow(events, [], game)

    # Worm: 3-0 after the three -> 2-2 after downward correction (-1 team pt)
    # -> final 2-2.
    assert [p["team_score"] for p in worm["progression"]] == [3, 2, 2]
    assert [p["opp_score"] for p in worm["progression"]] == [0, 2, 2]
    # Quarterly flow accumulates the actual delta (3 - 1 = 2), matching worm.
    assert flow["team_scores"] == [2, 0, 0, 0]
    assert flow["opp_scores"] == [2, 0, 0, 0]
    assert flow["quarters"][1] == {"team": 2, "opp": 2}


# ---------------------------------------------------------------------------
# 2. Legacy evolution baseline chronological with missing game_seconds
# ---------------------------------------------------------------------------


def test_legacy_evolution_baseline_chronological_when_first_event_lacks_seconds():
    events = [
        SimpleNamespace(
            event_type="SHOT_2PT",
            player_name="Scorer",
            quarter=2,
            game_seconds=None,
            time_remaining=None,
            detail=None,
            shot_attempt="made",
        )
    ]

    team_snaps, _ = EvolutionReportService._process_events(events, 60)

    times = [snap.game_seconds for snap in team_snaps]
    assert times == sorted(times), times
    assert team_snaps[0].game_seconds == 600
    assert team_snaps[0].quarter == 2
    assert team_snaps[0].time_remaining == "10:00"
    assert team_snaps[0].team_score == 0
    # The first processed event is normalized to the same Q2 start (600), not 0.
    assert any(
        snap.game_seconds == 600 and snap.team_score == 2 for snap in team_snaps
    )
    assert all(snap.game_seconds >= 0 for snap in team_snaps)


def test_legacy_evolution_resolves_and_sorts_missing_time_events_chronologically():
    events = [
        SimpleNamespace(
            event_type="SHOT_2PT",
            player_name="Q2 Scorer",
            quarter=2,
            game_seconds=None,
            time_remaining=None,
            detail=None,
            shot_attempt="made",
        ),
        SimpleNamespace(
            event_type="SHOT_2PT",
            player_name="Q1 Scorer",
            quarter=1,
            game_seconds=30,
            time_remaining="09:30",
            detail=None,
            shot_attempt="made",
        ),
    ]

    team_snaps, _ = EvolutionReportService._process_events(events, 60)

    times = [snap.game_seconds for snap in team_snaps]
    assert times == sorted(times), times
    assert (team_snaps[0].game_seconds, team_snaps[0].quarter) == (0, 1)
    # The earlier Q1 event (30s) is processed before the Q2 event whose missing
    # time resolved to the Q2 start (600s).
    assert any(
        snap.quarter == 1 and snap.team_score == 2 and snap.opp_score == 0
        for snap in team_snaps
    )
    assert any(
        snap.quarter == 2 and snap.team_score == 4 for snap in team_snaps
    )


def test_legacy_evolution_opening_snapshot_uses_overtime_period_length():
    events = [
        SimpleNamespace(
            event_type="SHOT_3PT",
            player_name="OT Scorer",
            quarter=6,
            game_seconds=2710,
            time_remaining="04:50",
            detail=None,
            shot_attempt="made",
        )
    ]

    team_snaps, _ = EvolutionReportService._process_events(events, 60)

    times = [snap.game_seconds for snap in team_snaps]
    assert times == sorted(times), times
    # Q6 (second overtime) starts at 2400 + (6 - 5) * 300 = 2700, not 3000,
    # and overtime periods start with a five-minute clock.
    assert (team_snaps[0].game_seconds, team_snaps[0].quarter) == (2700, 6)
    assert team_snaps[0].time_remaining == "05:00"
    assert any(
        snap.quarter == 6 and snap.team_score == 3 and snap.game_seconds >= 2710
        for snap in team_snaps
    )


# ---------------------------------------------------------------------------
# 3. Non-finite numeric detail values never raise
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_detail",
    ["NaN", "Infinity", "-Infinity", float("nan"), float("inf")],
)
def test_schema4_parse_detail_rejects_non_finite_numbers(bad_detail):
    assert Schema4EvolutionReportService._parse_detail(bad_detail) == {}
    event = SimpleNamespace(event_type="OPP_SCORE", detail=bad_detail)
    assert Schema4EvolutionReportService._opp_points_delta(event) == 0


@pytest.mark.parametrize(
    "bad_detail",
    ["NaN", "Infinity", "-Infinity", float("nan"), float("inf")],
)
def test_all_numeric_detail_parsers_reject_non_finite_numbers(bad_detail):
    assert _parse_event_detail(bad_detail) == {}
    assert _parse_detail_points(bad_detail) == 0
    assert _parse_detail_ftm(bad_detail) == 0
    assert _parse_detail_dict(bad_detail) == {}
    assert _opponent_points_from_detail(bad_detail) == 0


def test_numeric_detail_parsers_still_accept_finite_values():
    assert Schema4EvolutionReportService._parse_detail("2") == {"points": 2}
    assert Schema4EvolutionReportService._parse_detail("'2'") == {"points": 2}
    assert Schema4EvolutionReportService._parse_detail(2) == {"points": 2}
    assert _parse_detail_points("2") == 2
    assert _parse_detail_points(2) == 2
    assert _parse_detail_dict("2") == {"points": 2}
    assert _parse_detail_dict("'2'") == {"points": 2}
    assert _opponent_points_from_detail("2") == 2
    assert _parse_event_detail("2") == {"points": 2}


# ---------------------------------------------------------------------------
# 4. Legacy missing-minutes played rows vs explicit DNP
# ---------------------------------------------------------------------------


def _make_game(db_session, team_id, sort_date, opponent):
    game = Game(
        date=sort_date,
        opponent=opponent,
        team_score=60,
        opponent_score=50,
        result="W",
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
        team_id=team_id,
    )
    db_session.add(game)
    db_session.flush()
    return game


def test_legacy_missing_minutes_populated_box_score_counts_but_blank_zero_dnp_excluded(
    db_session, default_team
):
    g1 = _make_game(db_session, default_team.id, "2024-04-01", "Legacy Opp 1")
    g2 = _make_game(db_session, default_team.id, "2024-04-02", "Legacy Opp 2")
    g3 = _make_game(db_session, default_team.id, "2024-04-03", "Legacy Opp 3")
    db_session.add_all(
        [
            PlayerStat(
                game_id=g1.id,
                player_name="Legacy Guy",
                minutes=None,
                points=12,
                reb=4,
                ast=2,
                fgm=5,
                fga=10,
            ),
            # Blank minutes with an all-zero box score is still DNP.
            PlayerStat(
                game_id=g2.id,
                player_name="Legacy Guy",
                minutes="",
                points=0,
                reb=0,
                ast=0,
                fgm=0,
                fga=0,
            ),
        ]
    )
    db_session.commit()

    avg = _calculate_player_season_averages("Legacy Guy", g3.id)

    assert avg["points"] == pytest.approx(12.0)
    assert avg["reb"] == pytest.approx(4.0)
    assert avg["ast"] == pytest.approx(2.0)
    assert avg["fg_percent"] == pytest.approx(50.0)


def test_legacy_missing_minutes_reb_conceded_counts_as_played_appearance(
    db_session, default_team
):
    g1 = _make_game(db_session, default_team.id, "2024-04-11", "Reb Opp 1")
    g2 = _make_game(db_session, default_team.id, "2024-04-12", "Reb Opp 2")
    g3 = _make_game(db_session, default_team.id, "2024-04-13", "Reb Opp 3")
    db_session.add_all(
        [
            PlayerStat(
                game_id=g1.id,
                player_name="Rebounder",
                minutes="30:00",
                points=12,
            ),
            # Missing minutes with only reb_conceded set is still a played row.
            PlayerStat(
                game_id=g2.id,
                player_name="Rebounder",
                minutes=None,
                points=0,
                reb_conceded=1,
            ),
        ]
    )
    db_session.commit()

    avg = _calculate_player_season_averages("Rebounder", g3.id)

    assert avg["points"] == pytest.approx(6.0)


def test_explicit_zero_minutes_row_excluded_even_if_populated(
    db_session, default_team
):
    g1 = _make_game(db_session, default_team.id, "2024-04-01", "DNP Opp 1")
    g2 = _make_game(db_session, default_team.id, "2024-04-02", "DNP Opp 2")
    db_session.add(
        PlayerStat(
            game_id=g1.id,
            player_name="Explicit DNP",
            minutes="00:00",
            points=12,
            fgm=5,
            fga=10,
        )
    )
    db_session.commit()

    avg = _calculate_player_season_averages("Explicit DNP", g2.id)

    assert avg["points"] == 0.0
    assert avg["fga"] == 0.0
