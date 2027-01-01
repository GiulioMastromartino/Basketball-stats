"""Regression tests for FB-10 (overtime timeline math) and FB-11
(collection-level shot coordinate normalization).
"""

from types import SimpleNamespace

import pytest

from core.models import Game, GameEvent, db
from core.services.game_service import (
    _clock_seconds_to_time_remaining,
    _derive_timeline_from_quarter_clock,
    _time_remaining_to_clock_seconds,
    create_game_from_live_data,
)
from core.services.schema4_evolution_report_service import (
    Schema4EvolutionReportService,
)
from core.utils import normalize_shot_events


def _game(db_session, **overrides):
    defaults = dict(
        date="20-03-2026",
        opponent="OT Opponent",
        team_score=2,
        opponent_score=0,
        result="W",
        game_type="Season",
        sort_date="2026-03-20",
        source="LIVE",
        schema_version=4,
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
        player_name="A",
        timestamp=1000,
    )
    defaults.update(overrides)
    event = GameEvent(**defaults)
    db.session.add(event)
    return event


# =============================================================================
# FB-10a — Schema4EvolutionReportService overtime timeline
# =============================================================================


class TestFB10Schema4OvertimeTimeline:
    def test_q5_single_event_snapshots(self, db_session):
        game = _game(db_session, team_score=2, opponent_score=0)
        _event(
            game,
            "SHOT_2PT",
            shot_attempt="made",
            quarter=5,
            time_remaining="4:00",
            game_seconds=None,
        )
        db_session.commit()

        report = Schema4EvolutionReportService.build_report(game.id)

        snapshots = [
            (s.game_seconds, s.quarter, s.time_remaining)
            for s in report.team_snapshots
        ]
        assert snapshots == [
            (2400, 5, "05:00"),
            (2460, 5, "4:00"),
            (2700, 5, "0:00"),
        ]

    def test_q4_to_q5_transition_snapshots(self, db_session):
        game = _game(db_session, team_score=4, opponent_score=0)
        _event(
            game,
            "SHOT_2PT",
            shot_attempt="made",
            quarter=4,
            time_remaining="1:40",
            timestamp=1000,
        )
        _event(
            game,
            "SHOT_2PT",
            shot_attempt="made",
            quarter=5,
            time_remaining="4:00",
            timestamp=2000,
        )
        db_session.commit()

        report = Schema4EvolutionReportService.build_report(game.id)

        snapshots = [
            (s.game_seconds, s.quarter, s.time_remaining)
            for s in report.team_snapshots
        ]
        assert snapshots == [
            (1800, 4, "10:00"),
            (2300, 4, "1:40"),
            (2400, 4, "0:00"),
            (2400, 5, "05:00"),
            (2460, 5, "4:00"),
            (2700, 5, "0:00"),
        ]

    def test_q5_to_q6_transition_and_final_snapshots(self, db_session):
        game = _game(db_session, team_score=4, opponent_score=0)
        _event(
            game,
            "SHOT_2PT",
            shot_attempt="made",
            quarter=5,
            time_remaining="4:00",
            timestamp=1000,
        )
        _event(
            game,
            "SHOT_2PT",
            shot_attempt="made",
            quarter=6,
            time_remaining="4:30",
            timestamp=2000,
        )
        db_session.commit()

        report = Schema4EvolutionReportService.build_report(game.id)

        snapshots = [
            (s.game_seconds, s.quarter, s.time_remaining)
            for s in report.team_snapshots
        ]
        assert snapshots == [
            (2400, 5, "05:00"),
            (2460, 5, "4:00"),
            (2700, 5, "0:00"),
            (2700, 6, "05:00"),
            (2730, 6, "4:30"),
            (3000, 6, "0:00"),
        ]

    @pytest.mark.parametrize(
        "quarter,time_remaining,expected_seconds",
        [
            (4, "4:00", 2160),
            (5, "4:00", 2460),
            (5, "0:00", 2700),
            (6, "4:30", 2730),
            (6, "0:00", 3000),
        ],
    )
    def test_resolved_game_seconds_overtime(
        self, quarter, time_remaining, expected_seconds
    ):
        event = SimpleNamespace(
            quarter=quarter,
            game_seconds=None,
            time_remaining=time_remaining,
        )
        assert (
            Schema4EvolutionReportService._resolved_game_seconds(event)
            == expected_seconds
        )

    @pytest.mark.parametrize(
        "quarter,game_seconds,expected",
        [
            (5, 2400, "5:00"),
            (5, 2460, "4:00"),
            (5, 2700, "0:00"),
            (6, 2700, "5:00"),
            (6, 2730, "4:30"),
            (6, 3000, "0:00"),
        ],
    )
    def test_resolved_time_remaining_overtime(self, quarter, game_seconds, expected):
        event = SimpleNamespace(
            quarter=quarter,
            game_seconds=game_seconds,
            time_remaining=None,
        )
        assert (
            Schema4EvolutionReportService._resolved_time_remaining(
                event, quarter, game_seconds
            )
            == expected
        )

    def test_resolved_quarter_from_overtime_game_seconds(self):
        assert (
            Schema4EvolutionReportService._resolved_quarter(
                SimpleNamespace(quarter=None, game_seconds=2400)
            )
            == 5
        )
        assert (
            Schema4EvolutionReportService._resolved_quarter(
                SimpleNamespace(quarter=None, game_seconds=2700)
            )
            == 6
        )

    @pytest.mark.parametrize(
        "quarter,expected_start,expected_length,expected_label",
        [
            (1, 0, 600, "10:00"),
            (4, 1800, 600, "10:00"),
            (5, 2400, 300, "05:00"),
            (6, 2700, 300, "05:00"),
            (7, 3000, 300, "05:00"),
        ],
    )
    def test_period_helpers(
        self, quarter, expected_start, expected_length, expected_label
    ):
        assert Schema4EvolutionReportService._period_start(quarter) == expected_start
        assert Schema4EvolutionReportService._period_length(quarter) == expected_length
        assert (
            Schema4EvolutionReportService._period_start_label(quarter)
            == expected_label
        )


# =============================================================================
# FB-10b — game_service overtime clock helpers
# =============================================================================


class TestFB10GameServiceOvertimeClock:
    def test_legacy_time_remaining_default_quarter(self):
        assert _time_remaining_to_clock_seconds("4:00") == 360
        assert _clock_seconds_to_time_remaining(60) == "9:00"

    @pytest.mark.parametrize(
        "quarter,time_remaining,expected_elapsed",
        [
            (4, "4:00", 360),
            (5, "4:00", 60),
            (5, "0:00", 300),
            (6, "4:00", 60),
        ],
    )
    def test_time_remaining_to_clock_seconds_quarter(
        self, quarter, time_remaining, expected_elapsed
    ):
        assert (
            _time_remaining_to_clock_seconds(time_remaining, quarter)
            == expected_elapsed
        )

    @pytest.mark.parametrize(
        "quarter,clock_seconds,expected",
        [
            (4, 60, "9:00"),
            (5, 0, "5:00"),
            (5, 60, "4:00"),
            (6, 60, "4:00"),
        ],
    )
    def test_clock_seconds_to_time_remaining_quarter(
        self, quarter, clock_seconds, expected
    ):
        assert _clock_seconds_to_time_remaining(clock_seconds, quarter) == expected

    def test_derive_timeline_overtime_quarters(self):
        assert _derive_timeline_from_quarter_clock(5, 60) == {
            "game_seconds": 2460,
            "time_remaining": "4:00",
        }
        assert _derive_timeline_from_quarter_clock(6, 60) == {
            "game_seconds": 2760,
            "time_remaining": "4:00",
        }
        assert _derive_timeline_from_quarter_clock(5, 0) == {
            "game_seconds": 2400,
            "time_remaining": "5:00",
        }

    def test_derive_timeline_legacy_and_missing(self):
        assert _derive_timeline_from_quarter_clock(1, 60) == {
            "game_seconds": 60,
            "time_remaining": "9:00",
        }
        assert _derive_timeline_from_quarter_clock(None, 60) == {
            "game_seconds": None,
            "time_remaining": None,
        }

    def test_create_game_from_live_data_derives_overtime_timeline(self, db_session):
        payload = {
            "schema_version": 4,
            "game": {
                "date": "2026-03-01",
                "opponent": "OT Opponent",
                "team_score": 2,
                "opponent_score": 0,
                "game_type": "Season",
            },
            "player_stats": [],
            "shot_locations": [],
            "game_events": [
                {
                    "type": "SHOT_2PT",
                    "player": "Alice",
                    "quarter": 5,
                    "time_remaining": "4:00",
                    "timestamp": 1000,
                    "shot_attempt": "made",
                    "score_margin": 2,
                }
            ],
            "starting_lineup": ["Alice", "Bob", "Carol", "Diana", "Eve"],
        }

        game = create_game_from_live_data(payload)
        event = GameEvent.query.filter_by(game_id=game.id).one()

        assert event.game_seconds == 2460
        assert event.time_remaining == "4:00"


# =============================================================================
# FB-11 — collection-level coordinate normalization
# =============================================================================


class TestFB11NormalizeShotEvents:
    @staticmethod
    def _shot(x, y, **overrides):
        defaults = dict(
            game="game-marker",
            x_loc=x,
            y_loc=y,
            result="made",
            shot_type="3pt",
            points=3,
        )
        defaults.update(overrides)
        return SimpleNamespace(**defaults)

    def test_mixed_raw_list_scales_all_rows(self):
        rows = [self._shot(250, 50), self._shot(20, 50)]

        normalized = normalize_shot_events(rows)

        assert len(normalized) == 2
        assert normalized[0].x_loc == pytest.approx(50.0)
        assert normalized[0].y_loc == pytest.approx(50.0 / 470.0 * 100.0)
        assert normalized[1].x_loc == pytest.approx(4.0)
        assert normalized[1].y_loc == pytest.approx(50.0 / 470.0 * 100.0)
        assert normalized[1].game == "game-marker"
        assert normalized[1].result == "made"
        assert normalized[1].shot_type == "3pt"
        assert normalized[1].points == 3

    def test_already_normalized_list_is_preserved(self):
        rows = [self._shot(50, 25), self._shot(20, 80)]

        normalized = normalize_shot_events(rows)

        assert [(r.x_loc, r.y_loc) for r in normalized] == [
            (50.0, 25.0),
            (20.0, 80.0),
        ]

    def test_normalized_zero_to_one_list_scales_to_percent(self):
        rows = [self._shot(0.5, 0.25)]

        normalized = normalize_shot_events(rows)

        assert normalized[0].x_loc == pytest.approx(50.0)
        assert normalized[0].y_loc == pytest.approx(25.0)

    def test_missing_coordinates_are_preserved(self):
        rows = [self._shot(None, None)]

        normalized = normalize_shot_events(rows)

        assert normalized[0].x_loc is None
        assert normalized[0].y_loc is None
