"""Regression tests for the 2026-12-26 timeline bug group.

Covers:
- FB-07 assign_possession_numbers FT trips (skipped/shared numbers)
- FB-08 legacy EvolutionReportService opening snapshot / Q1 first event
- FB-09 numeric/legacy OPP_SCORE.detail across recap, evolution, win prob, game_service
- FB-10 win-probability _seconds_remaining cumulative game_seconds
"""

import json
from types import SimpleNamespace

import pytest

from core import game_recap
from core.game_recap import build_recap
from core.models import Game, GameEvent, db
from core.services.evolution_report_service import EvolutionReportService
from core.services.game_service import (
    _parse_detail_dict,
    _score_delta_for_event,
    assign_possession_numbers,
    create_game_from_live_data,
)
from core.services.schema4_evolution_report_service import (
    Schema4EvolutionReportService,
)
from core.win_probability import (
    _score_delta,
    _seconds_remaining,
    build_win_curve,
    win_probability,
)


def _game(db_session, team_id, **overrides):
    defaults = dict(
        date="10-03-2026",
        opponent="Timeline Opponent",
        team_score=7,
        opponent_score=2,
        result="W",
        game_type="Season",
        sort_date="2026-03-10",
        source="MANUAL",
        team_id=team_id,
    )
    defaults.update(overrides)
    game = Game(**defaults)
    db_session.add(game)
    db_session.flush()
    return game


def _event(game, event_type, **overrides):
    defaults = dict(
        game_id=game.id,
        event_type=event_type,
        quarter=1,
        timestamp=100,
        game_seconds=60,
        time_remaining="9:00",
    )
    defaults.update(overrides)
    event = GameEvent(**defaults)
    db.session.add(event)
    return event


# =============================================================================
# FB-07 — assign_possession_numbers FT trips
# =============================================================================


class TestFB07PossessionNumbers:
    def _assign(self, db_session, game, specs):
        for i, spec in enumerate(specs):
            event_type, player_name, kwargs = spec
            kwargs = dict(kwargs)
            kwargs.setdefault("timestamp", (i + 1) * 100)
            _event(game, event_type, player_name=player_name, **kwargs)
        db_session.commit()
        assign_possession_numbers(game.id)
        events = (
            GameEvent.query.filter_by(game_id=game.id)
            .order_by(GameEvent.timestamp)
            .all()
        )
        return [event.possession_number for event in events]

    def test_mixed_ft_trip_sequence_has_no_gap_or_shared_number(
        self, db_session, default_team
    ):
        game = _game(db_session, default_team.id)
        numbers = self._assign(
            db_session,
            game,
            [
                ("SHOT_2PT", "A", {"shot_attempt": "made"}),
                ("FT_MADE", "A", {}),
                ("SHOT_2PT", "A", {"shot_attempt": "missed"}),
                ("OPP_SCORE", None, {"detail": '{"points": 2}'}),
            ],
        )
        assert numbers == [1, 2, 3, 4]

    def test_consecutive_same_player_frees_share_one_ft_possession(
        self, db_session, default_team
    ):
        game = _game(db_session, default_team.id)
        numbers = self._assign(
            db_session,
            game,
            [
                ("SHOT_2PT", "A", {"shot_attempt": "made"}),
                ("FT_MADE", "A", {}),
                ("FT_MISS", "A", {}),
                ("SHOT_2PT", "A", {"shot_attempt": "missed"}),
                ("OPP_SCORE", None, {"detail": '{"points": 2}'}),
            ],
        )
        assert numbers == [1, 2, 2, 3, 4]

    def test_different_ft_shooters_start_separate_possessions(
        self, db_session, default_team
    ):
        game = _game(db_session, default_team.id)
        numbers = self._assign(
            db_session,
            game,
            [
                ("SHOT_2PT", "A", {"shot_attempt": "made"}),
                ("FT_MADE", "A", {}),
                ("FT_MADE", "B", {}),
                ("SHOT_2PT", "A", {"shot_attempt": "made"}),
            ],
        )
        assert numbers == [1, 2, 3, 4]

    def test_first_event_ft_starts_at_one_and_next_shot_advances(
        self, db_session, default_team
    ):
        game = _game(db_session, default_team.id)
        numbers = self._assign(
            db_session,
            game,
            [
                ("FT_MADE", "A", {}),
                ("FT_MADE", "A", {}),
                ("SHOT_2PT", "A", {"shot_attempt": "missed"}),
                ("OPP_SCORE", None, {"detail": '{"points": 2}'}),
            ],
        )
        assert numbers == [1, 1, 2, 3]

    def test_single_first_event_ft_then_shot(self, db_session, default_team):
        game = _game(db_session, default_team.id)
        numbers = self._assign(
            db_session,
            game,
            [
                ("FT", "A", {"detail": '{"ftm": 1, "fta": 2}'}),
                ("SHOT_2PT", "A", {"shot_attempt": "made"}),
            ],
        )
        assert numbers == [1, 2]


# =============================================================================
# FB-08 — legacy EvolutionReportService opening snapshot
# =============================================================================


class TestFB08LegacyOpeningSnapshot:
    def test_legacy_report_saves_zero_zero_opening_snapshot_and_keeps_first_event(
        self, db_session, default_team
    ):
        game = _game(
            db_session,
            default_team.id,
            schema_version=1,
            team_score=7,
            opponent_score=2,
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=1,
            timestamp=100,
            game_seconds=60,
        )
        _event(
            game,
            "SHOT_3PT",
            player_name="A",
            shot_attempt="made",
            quarter=1,
            timestamp=200,
            game_seconds=120,
        )
        _event(
            game,
            "OPP_SCORE",
            detail='{"points": 2}',
            quarter=2,
            timestamp=300,
            game_seconds=660,
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=2,
            timestamp=400,
            game_seconds=720,
        )
        db_session.commit()

        report = EvolutionReportService.build_report(game.id)

        opening = report.team_snapshots[0]
        assert (opening.game_seconds, opening.quarter) == (0, 1)
        assert (opening.team_score, opening.opp_score) == (0, 0)
        assert opening.fga == 0 and opening.fta == 0

        assert (report.quarter_summaries[1].team_pts, report.quarter_summaries[1].opp_pts) == (5, 0)
        assert (report.quarter_summaries[2].team_pts, report.quarter_summaries[2].opp_pts) == (2, 2)

    def test_opening_snapshot_uses_first_event_quarter(
        self, db_session, default_team
    ):
        game = _game(
            db_session,
            default_team.id,
            schema_version=1,
            team_score=2,
            opponent_score=0,
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=2,
            timestamp=300,
            game_seconds=660,
        )
        db_session.commit()

        report = EvolutionReportService.build_report(game.id)

        opening = report.team_snapshots[0]
        assert (opening.game_seconds, opening.quarter) == (600, 2)
        assert (opening.team_score, opening.opp_score) == (0, 0)
        assert report.quarter_summaries[2].team_pts == 2


# =============================================================================
# FB-09 — numeric/legacy OPP_SCORE.detail
# =============================================================================


class TestFB09NumericOppScoreDetail:
    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}', {"points": 2}])
    def test_recap_parse_detail_points_accepts_numeric_and_dict(self, detail):
        assert game_recap._parse_detail_points(detail) == 2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["2", 2, '{"ftm": 2, "fta": 2}', {"ftm": 2}])
    def test_recap_parse_detail_ftm_accepts_numeric_and_dict(self, detail):
        assert game_recap._parse_detail_ftm(detail) == 2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}', {"points": 2}])
    def test_game_service_score_delta_numeric_and_dict(self, detail):
        event = SimpleNamespace(event_type="OPP_SCORE", detail=detail)
        assert _score_delta_for_event(event) == -2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["'2'", " '2' "])
    def test_game_service_quoted_digit_ast_detail(self, detail):
        assert _parse_detail_dict(detail) == {"points": 2}
        event = SimpleNamespace(event_type="OPP_SCORE", detail=detail)
        assert _score_delta_for_event(event) == -2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["'abc'", "'2.5'", "True", "'True'", "[]", "None"])
    def test_game_service_quoted_non_digit_ast_detail_returns_empty(self, detail):
        assert _parse_detail_dict(detail) == {}
        event = SimpleNamespace(event_type="OPP_SCORE", detail=detail)
        assert _score_delta_for_event(event) == 0

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}', {"points": 2}])
    def test_win_probability_score_delta_numeric_and_dict(self, detail):
        event = SimpleNamespace(event_type="OPP_SCORE", detail=detail)
        assert _score_delta(event) == -2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}', {"points": 2}])
    def test_schema4_opp_points_delta_numeric_and_dict(self, detail):
        event = SimpleNamespace(
            event_type="OPP_SCORE", detail=detail, score_margin=None
        )
        assert Schema4EvolutionReportService._opp_points_delta(event) == 2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["'2'", " '2' "])
    def test_schema4_quoted_digit_ast_detail(self, detail):
        assert Schema4EvolutionReportService._parse_detail(detail) == {"points": 2}
        event = SimpleNamespace(
            event_type="OPP_SCORE", detail=detail, score_margin=None
        )
        assert Schema4EvolutionReportService._opp_points_delta(event) == 2

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["'abc'", "'2.5'", "True", "'True'", "[]", "None"])
    def test_schema4_quoted_non_digit_ast_detail_returns_empty(self, detail):
        assert Schema4EvolutionReportService._parse_detail(detail) == {}
        event = SimpleNamespace(
            event_type="OPP_SCORE", detail=detail, score_margin=None
        )
        assert Schema4EvolutionReportService._opp_points_delta(event) == 0

    @pytest.mark.unit
    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}', {"points": 2}])
    def test_legacy_process_events_numeric_opp_score_detail(self, detail):
        event = SimpleNamespace(
            event_type="OPP_SCORE",
            player_name=None,
            quarter=1,
            game_seconds=60,
            time_remaining="9:00",
            detail=detail,
            shot_attempt=None,
        )
        snapshots, _ = EvolutionReportService._process_events([event], 60)
        assert snapshots[-1].opp_score == 2

    def test_legacy_evolution_counts_numeric_after_dict_detail(
        self, db_session, default_team
    ):
        game = _game(
            db_session,
            default_team.id,
            schema_version=1,
            team_score=0,
            opponent_score=4,
            result="L",
        )
        _event(
            game,
            "OPP_SCORE",
            detail='{"points": 2}',
            quarter=1,
            timestamp=100,
            game_seconds=60,
        )
        _event(
            game,
            "OPP_SCORE",
            detail="2",
            quarter=1,
            timestamp=200,
            game_seconds=120,
        )
        db_session.commit()

        report = EvolutionReportService.build_report(game.id)

        assert report.team_snapshots[-1].opp_score == 4
        assert report.quarter_summaries[1].opp_pts == 4

    def test_schema4_numeric_opp_scores_stay_in_their_quarters(
        self, db_session, default_team
    ):
        game = _game(
            db_session,
            default_team.id,
            schema_version=4,
            team_score=4,
            opponent_score=4,
            result="L",
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=1,
            timestamp=100,
            game_seconds=60,
        )
        _event(
            game,
            "OPP_SCORE",
            detail="2",
            quarter=1,
            timestamp=200,
            game_seconds=120,
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=2,
            timestamp=300,
            game_seconds=660,
        )
        _event(
            game,
            "OPP_SCORE",
            detail="2",
            quarter=2,
            timestamp=400,
            game_seconds=720,
        )
        db_session.commit()

        report = Schema4EvolutionReportService.build_report(game.id)

        assert (report.quarter_summaries[1].team_pts, report.quarter_summaries[1].opp_pts) == (2, 2)
        assert (report.quarter_summaries[2].team_pts, report.quarter_summaries[2].opp_pts) == (2, 2)

    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}'])
    def test_recap_route_quarter_shape_numeric_opp_detail(
        self, auth_client, db_session, default_team, detail
    ):
        game = _game(
            db_session,
            default_team.id,
            team_score=4,
            opponent_score=4,
            result="L",
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=1,
            timestamp=100,
            game_seconds=60,
            detail=None,
        )
        _event(
            game,
            "OPP_SCORE",
            detail=detail,
            quarter=1,
            timestamp=200,
            game_seconds=120,
        )
        _event(
            game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=2,
            timestamp=300,
            game_seconds=660,
            detail=None,
        )
        _event(
            game,
            "OPP_SCORE",
            detail=detail,
            quarter=2,
            timestamp=400,
            game_seconds=720,
        )
        db_session.commit()

        bullet = build_recap(game.id, default_team.id)["bullets"][3]
        assert "Q1 2-2" in bullet and "Q2 2-2" in bullet

        response = auth_client.get(f"/reports/recap/{game.id}")
        assert response.status_code == 200
        route_bullet = response.get_json()["bullets"][3]
        assert "Q1 2-2" in route_bullet and "Q2 2-2" in route_bullet

    @pytest.mark.parametrize("detail", ["2", 2, '{"points": 2}'])
    def test_win_curve_numeric_opp_score_detail(
        self, db_session, sample_game, detail
    ):
        sample_game.team_score = 2
        sample_game.opponent_score = 2
        _event(
            sample_game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=1,
            timestamp=100,
            time_remaining="09:00",
            game_seconds=60,
            score_margin=None,
        )
        _event(
            sample_game,
            "OPP_SCORE",
            detail=detail,
            quarter=1,
            timestamp=200,
            time_remaining="08:00",
            game_seconds=120,
            score_margin=None,
        )
        db_session.commit()

        curve = build_win_curve(sample_game.id, sample_game.team_id)

        assert [point["margin"] for point in curve] == [2, 0, 0]
        assert curve[1]["clock_label"] == "Q1 08:00"

    def test_import_backfills_numeric_opp_score_margin(
        self, db_session, default_team
    ):
        payload = {
            "date": "2024-03-01",
            "opponent": "Numeric Opp",
            "team_score": 0,
            "opponent_score": 2,
            "game_type": "Season",
            "schema_version": 2,
            "player_stats": {},
            "game_events": [
                {
                    "type": "OPP_SCORE",
                    "quarter": 1,
                    "timestamp": 100,
                    "detail": "2",
                }
            ],
        }
        game = create_game_from_live_data(payload, team_id=default_team.id)
        event = GameEvent.query.filter_by(game_id=game.id).one()
        assert event.score_margin == -2


# =============================================================================
# FB-10 — win-probability _seconds_remaining with cumulative game_seconds
# =============================================================================


class TestFB10SecondsRemaining:
    @pytest.mark.unit
    @pytest.mark.parametrize(
        "period,game_seconds,expected",
        [
            (1, 300, 2100),
            (2, 720, 1680),
            (3, 1320, 1080),
            (4, 1800, 600),
            (4, 2100, 300),
            (5, 2400, 300),
            (5, 2580, 120),
            (6, 2700, 300),
            (6, 2850, 150),
        ],
    )
    def test_cumulative_game_seconds_remaining(self, period, game_seconds, expected):
        assert _seconds_remaining(period, None, game_seconds) == expected

    @pytest.mark.unit
    @pytest.mark.parametrize(
        "period,time_remaining,game_seconds,expected",
        [
            (1, "09:00", 300, 3 * 600 + 540),
            (2, "05:00", 720, 2 * 600 + 300),
            (4, "05:00", 2100, 300),
            (5, "04:00", 2400, 240),
        ],
    )
    def test_explicit_time_remaining_takes_precedence(
        self, period, time_remaining, game_seconds, expected
    ):
        assert (
            _seconds_remaining(period, time_remaining, game_seconds) == expected
        )

    @pytest.mark.unit
    def test_no_clock_fallback_unchanged(self):
        assert _seconds_remaining(2, None, None) == 2 * 600 + 300
        assert _seconds_remaining(5, None, None) == 150

    def test_build_win_curve_q4_game_seconds_2100_margin_two(
        self, db_session, sample_game
    ):
        sample_game.team_score = 2
        sample_game.opponent_score = 0
        _event(
            sample_game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=4,
            timestamp=100,
            time_remaining=None,
            game_seconds=2100,
            score_margin=None,
        )
        db_session.commit()

        curve = build_win_curve(sample_game.id, sample_game.team_id)

        expected_prob = round(win_probability(2, 300), 4)
        assert expected_prob == pytest.approx(0.566, abs=1e-3)
        assert curve[0] == {
            "clock_label": "Q4 --:--",
            "margin": 2,
            "prob": expected_prob,
        }
        assert curve[0]["prob"] != 0.99

    def test_win_probability_endpoint_q4_2100_game_seconds(
        self, auth_client, db_session, sample_game
    ):
        sample_game.team_score = 2
        sample_game.opponent_score = 0
        _event(
            sample_game,
            "SHOT_2PT",
            player_name="A",
            shot_attempt="made",
            quarter=4,
            timestamp=100,
            time_remaining=None,
            game_seconds=2100,
            score_margin=None,
        )
        db_session.commit()

        response = auth_client.get(
            f"/api/live-v2/win-probability?game_id={sample_game.id}"
        )
        assert response.status_code == 200
        data = response.get_json()
        expected_prob = round(win_probability(2, 300), 4)
        assert data["curve"][0]["clock_label"] == "Q4 --:--"
        assert data["curve"][0]["margin"] == 2
        assert data["curve"][0]["prob"] == expected_prob
        assert data["curve"][0]["prob"] == pytest.approx(0.566, abs=1e-3)
