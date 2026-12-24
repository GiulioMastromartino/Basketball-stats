"""Regression tests for the 2026-12-24 feature bug group (evolution report)."""

from core.evolution_report import TeamSnapshot
from core.services.evolution_report_service import EvolutionReportService


def _snap(game_seconds: int, quarter: int, team_score: int, opp_score: int) -> TeamSnapshot:
    return TeamSnapshot(
        game_seconds=game_seconds,
        quarter=quarter,
        time_remaining="10:00",
        team_score=team_score,
        opp_score=opp_score,
    )


class TestFB01MaxDeficit:
    def test_max_deficit_uses_worst_deficit_not_final_margin(self):
        # 0-0, 5-15, 10-18, 20-22: trailed by 10 early, lost by only 2.
        snapshots = [
            _snap(0, 1, 0, 0),
            _snap(60, 1, 5, 15),
            _snap(120, 1, 10, 18),
            _snap(180, 1, 20, 22),
        ]
        max_lead, max_deficit, _ = EvolutionReportService._calculate_key_moments(
            snapshots
        )
        assert max_lead == 0
        assert max_deficit == 10

    def test_max_deficit_ignores_team_lead_margins(self):
        snapshots = [
            _snap(0, 1, 5, 0),
            _snap(60, 1, 7, 3),
            _snap(120, 1, 9, 8),
        ]
        _, max_deficit, _ = EvolutionReportService._calculate_key_moments(snapshots)
        assert max_deficit == 0


class TestFB02LeadChanges:
    def test_tracks_both_directions_and_ignores_ties(self):
        # tie -> team lead -> opp lead -> team lead = 2 lead changes.
        snapshots = [
            _snap(0, 1, 0, 0),
            _snap(60, 1, 2, 0),
            _snap(120, 1, 2, 5),
            _snap(180, 1, 6, 5),
        ]
        _, _, lead_changes = EvolutionReportService._calculate_key_moments(snapshots)
        assert lead_changes == 2

    def test_tie_interposed_between_leaders_counts_as_one_change(self):
        # team +5 -> tie 0 -> opp -3 is one change of hands.
        snapshots = [
            _snap(0, 1, 5, 0),
            _snap(60, 1, 5, 5),
            _snap(120, 1, 5, 8),
        ]
        _, _, lead_changes = EvolutionReportService._calculate_key_moments(snapshots)
        assert lead_changes == 1

    def test_initial_tie_to_opponent_lead_is_not_a_change(self):
        snapshots = [
            _snap(0, 1, 0, 0),
            _snap(60, 1, 0, 2),
        ]
        _, _, lead_changes = EvolutionReportService._calculate_key_moments(snapshots)
        assert lead_changes == 0


class TestFB03ClutchWindow:
    def test_early_q4_snapshots_are_not_clutch(self):
        # Early Q4 tie/lead at 1800s/1860s; only 2160s is inside last 5:00 of Q4.
        snapshots = [
            _snap(1800, 4, 60, 60),
            _snap(1860, 4, 62, 60),
            _snap(2160, 4, 80, 78),
        ]
        result = EvolutionReportService._calculate_clutch_time(snapshots)
        assert result is not None
        assert result["start_seconds"] == 2160

    def test_only_early_q4_close_game_returns_none(self):
        snapshots = [
            _snap(1800, 4, 60, 60),
            _snap(1860, 4, 62, 60),
            _snap(1920, 4, 64, 63),
        ]
        assert EvolutionReportService._calculate_clutch_time(snapshots) is None

    def test_last_five_minutes_q4_is_clutch(self):
        snapshots = [
            _snap(2100, 4, 80, 78),
            _snap(2160, 4, 82, 80),
            _snap(2220, 4, 84, 83),
        ]
        result = EvolutionReportService._calculate_clutch_time(snapshots)
        assert result is not None
        assert result["start_seconds"] == 2100

    def test_overtime_is_always_clutch_when_close(self):
        snapshots = [
            _snap(2400, 5, 90, 90),
            _snap(2460, 5, 93, 91),
        ]
        result = EvolutionReportService._calculate_clutch_time(snapshots)
        assert result is not None
        assert result["start_seconds"] == 2400
        assert result["quarter"] == 5
