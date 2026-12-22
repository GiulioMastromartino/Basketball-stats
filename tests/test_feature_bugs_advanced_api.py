"""Regression tests for advanced analytics API feature bugs.

Covers FB-10 (usage minutes string SUM), FB-11 (game_type filtering),
FB-12 (clutch free throws / turnovers) and FB-13 (auditor write guard).
"""

import pytest

from core.advanced_analytics import ClutchPerformance, LineupAnalytics
from core.models import (
    Game,
    GameEvent,
    LineupSegment,
    PlayerStat,
    Possession,
    db,
)


def _make_game(
    db_session,
    team,
    *,
    game_type="Season",
    opponent="Test Opponent",
    date="2024-03-01",
    team_score=70,
    opponent_score=65,
):
    game = Game(
        date=date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result="W",
        game_type=game_type,
        sort_date=date,
        source="MANUAL",
        team_id=team.id,
    )
    db_session.add(game)
    db_session.flush()
    return game


class TestUsageRateMinutesParsing:
    """FB-10: usage rate must parse MM:SS minutes instead of SQL SUM."""

    @pytest.mark.integration
    def test_usage_rate_with_seconds_in_minutes(
        self, auth_client, db_session, default_team
    ):
        # Player: FGA 10 + 0.44*FTA 2 + TOV 3 = 13.88 possessions.
        # Team totals: FGA 64, FTA 13, TOV 12 = 81.72 team possessions.
        # Minutes 10:30 = 10.5 (SQL SUM would coerce the string to 10.0).
        game = _make_game(db_session, default_team)
        db_session.add_all(
            [
                PlayerStat(
                    game_id=game.id,
                    player_name="Usage Guy",
                    minutes="10:30",
                    points=12,
                    fgm=4,
                    fga=10,
                    fta=2,
                    tov=3,
                ),
                PlayerStat(
                    game_id=game.id,
                    player_name="Usage Teammate",
                    minutes="30:00",
                    points=20,
                    fgm=8,
                    fga=54,
                    fta=11,
                    tov=9,
                ),
            ]
        )
        db_session.commit()

        response = auth_client.get("/api/advanced/player/Usage%20Guy/usage")

        assert response.status_code == 200
        data = response.get_json()
        assert data["player_name"] == "Usage Guy"
        assert data["games"] == 1
        assert data["player_possessions"] == pytest.approx(13.88)

        # Hand-computed:
        # round(poss * (team_minutes / 5) / (minutes * team_poss) * 100, 1)
        expected = round(
            13.88 * (200.0 / 5) / (10.5 * (64 + 0.44 * 13 + 12)) * 100, 1
        )
        assert expected == 64.7
        assert data["usage_rate"] == expected
        # The previous SQL SUM('10:30') == 10.0 produced 67.9.
        assert data["usage_rate"] != 67.9

    @pytest.mark.integration
    def test_usage_rate_falls_back_when_minutes_missing(
        self, auth_client, db_session, default_team
    ):
        # No minutes recorded anywhere -> fallback minutes = games * 25.
        game = _make_game(db_session, default_team)
        db_session.add_all(
            [
                PlayerStat(
                    game_id=game.id,
                    player_name="No Minutes Guy",
                    minutes=None,
                    fga=10,
                    fta=2,
                    tov=3,
                ),
                PlayerStat(
                    game_id=game.id,
                    player_name="No Minutes Teammate",
                    minutes=None,
                    fga=54,
                    fta=11,
                    tov=9,
                ),
            ]
        )
        db_session.commit()

        response = auth_client.get(
            "/api/advanced/player/No%20Minutes%20Guy/usage"
        )

        assert response.status_code == 200
        data = response.get_json()
        expected = round(
            13.88 * (200.0 / 5) / (25.0 * (64 + 0.44 * 13 + 12)) * 100, 1
        )
        assert data["usage_rate"] == expected


class TestGameTypeFiltering:
    """FB-11: game_type=Friendly must not leak Season games."""

    @pytest.mark.integration
    def test_clutch_season_filters_friendly_games(
        self, auth_client, db_session, default_team
    ):
        season_game = _make_game(
            db_session,
            default_team,
            game_type="Season",
            opponent="Season Opp",
            date="2024-03-01",
        )
        friendly_game = _make_game(
            db_session,
            default_team,
            game_type="Friendly",
            opponent="Friendly Opp",
            date="2024-03-02",
        )
        db_session.add_all(
            [
                GameEvent(
                    game_id=season_game.id,
                    event_type="SHOT_2PT",
                    player_name="Season Player",
                    shot_attempt="made",
                    score_margin=2,
                    time_remaining="04:00",
                    quarter=4,
                    timestamp=1,
                ),
                GameEvent(
                    game_id=friendly_game.id,
                    event_type="SHOT_2PT",
                    player_name="Friendly Player",
                    shot_attempt="made",
                    score_margin=2,
                    time_remaining="04:00",
                    quarter=4,
                    timestamp=1,
                ),
            ]
        )
        db_session.commit()

        friendly = auth_client.get(
            "/api/advanced/clutch/season?game_type=Friendly"
        )
        assert friendly.status_code == 200
        friendly_players = [
            p["player"] for p in friendly.get_json()["players"]
        ]
        assert friendly_players == ["Friendly Player"]

        season = auth_client.get("/api/advanced/clutch/season?game_type=Season")
        assert season.status_code == 200
        season_players = [p["player"] for p in season.get_json()["players"]]
        assert season_players == ["Season Player"]

        both = auth_client.get("/api/advanced/clutch/season?game_type=ALL")
        assert both.status_code == 200
        assert {p["player"] for p in both.get_json()["players"]} == {
            "Season Player",
            "Friendly Player",
        }

    @pytest.mark.integration
    def test_lineup_on_off_filters_games_by_type(
        self, auth_client, db_session, default_team
    ):
        season_game = _make_game(
            db_session,
            default_team,
            game_type="Season",
            opponent="Season Opp",
            date="2024-03-01",
        )
        friendly_game = _make_game(
            db_session,
            default_team,
            game_type="Friendly",
            opponent="Friendly Opp",
            date="2024-03-02",
        )
        players = ["Shared Player", "B", "C", "D", "E"]
        lineup_hash = LineupAnalytics.generate_lineup_hash(players)
        db_session.add_all(
            [
                LineupSegment(
                    game_id=season_game.id,
                    start_timestamp=1,
                    end_timestamp=2,
                    quarter=1,
                    players=players,
                    lineup_hash=lineup_hash,
                    points_scored=11,
                    points_allowed=5,
                    possessions=10,
                    duration_seconds=300,
                ),
                LineupSegment(
                    game_id=friendly_game.id,
                    start_timestamp=1,
                    end_timestamp=2,
                    quarter=1,
                    players=players,
                    lineup_hash=lineup_hash,
                    points_scored=22,
                    points_allowed=7,
                    possessions=20,
                    duration_seconds=300,
                ),
            ]
        )
        db_session.commit()

        season = auth_client.get(
            "/api/advanced/lineup/on-off/Shared%20Player?game_type=Season"
        )
        assert season.status_code == 200
        season_on = season.get_json()["on_court"]
        assert season_on["points_scored"] == 11
        assert season_on["possessions"] == 10

        friendly = auth_client.get(
            "/api/advanced/lineup/on-off/Shared%20Player?game_type=Friendly"
        )
        assert friendly.status_code == 200
        friendly_on = friendly.get_json()["on_court"]
        assert friendly_on["points_scored"] == 22
        assert friendly_on["possessions"] == 20


class TestClutchSeasonTotals:
    """FB-12: season clutch stats include FT_MADE points and turnovers."""

    @pytest.mark.integration
    def test_clutch_season_counts_free_throws_and_turnovers(
        self, auth_client, db_session, default_team
    ):
        game = _make_game(db_session, default_team, game_type="Season")
        db_session.add_all(
            [
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_2PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    score_margin=2,
                    time_remaining="04:30",
                    quarter=4,
                    timestamp=1,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_3PT",
                    player_name="Clutch Guy",
                    shot_attempt="missed",
                    score_margin=-3,
                    time_remaining="03:00",
                    quarter=4,
                    timestamp=2,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="FT_MADE",
                    player_name="Clutch Guy",
                    score_margin=1,
                    time_remaining="02:10",
                    quarter=4,
                    timestamp=3,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="TURNOVER",
                    player_name="Clutch Guy",
                    score_margin=0,
                    time_remaining="01:00",
                    quarter=4,
                    timestamp=4,
                ),
                # Not clutch: margin outside 5 and time outside 5:00.
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_3PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    score_margin=10,
                    time_remaining="04:00",
                    quarter=4,
                    timestamp=5,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_2PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    score_margin=2,
                    time_remaining="06:00",
                    quarter=4,
                    timestamp=6,
                ),
            ]
        )
        db_session.commit()

        response = auth_client.get("/api/advanced/clutch/season?game_type=Season")
        assert response.status_code == 200
        data = response.get_json()
        row = next(
            p for p in data["players"] if p["player"] == "Clutch Guy"
        )

        assert row["clutch_plays"] == 4
        assert row["clutch_fga"] == 2
        assert row["clutch_fgm"] == 1
        assert row["clutch_points"] == 3  # 2PT made (2) + FT_MADE (1)
        assert row["clutch_tov"] == 1
        assert row["clutch_fg_pct"] == 50.0

        single_game = ClutchPerformance.get_clutch_stats(
            game.id, player_name="Clutch Guy"
        )
        assert single_game["clutch_points"] == row["clutch_points"]
        assert single_game["clutch_tov"] == row["clutch_tov"]
        assert single_game["clutch_plays"] == row["clutch_plays"]


class TestReconstructPossessionsAuditorGuard:
    """FB-13: auditor cannot POST possession reconstruction."""

    @pytest.mark.integration
    def test_auditor_forbidden_and_no_possessions_written(
        self, auth_client, db_session, default_team, editor_user
    ):
        game = _make_game(db_session, default_team)
        event = GameEvent(
            game_id=game.id,
            event_type="SHOT_2PT",
            player_name="Auditor Player",
            shot_attempt="made",
            quarter=1,
            timestamp=1,
        )
        db_session.add(event)
        db_session.flush()
        db_session.add(Possession(game_id=game.id, start_event_id=event.id))
        db_session.commit()

        editor_user.is_auditor = True
        db_session.commit()

        response = auth_client.post(
            f"/api/advanced/possessions/reconstruct/{game.id}"
        )

        assert response.status_code == 403
        assert response.get_json() == {
            "error": "Auditors have read-only access"
        }
        # Guard must run before save_possessions clears/replaces rows.
        assert Possession.query.filter_by(game_id=game.id).count() == 1

    @pytest.mark.integration
    def test_non_auditor_can_reconstruct(self, auth_client, db_session, default_team):
        game = _make_game(db_session, default_team)

        response = auth_client.post(
            f"/api/advanced/possessions/reconstruct/{game.id}"
        )

        assert response.status_code == 200
        data = response.get_json()
        assert data["game_id"] == game.id
        assert "possessions_created" in data


class TestClassifyShotRobustness:
    """Small robustness guard: invalid/empty JSON body returns 400."""

    @pytest.mark.integration
    def test_null_json_body_returns_400_not_500(self, auth_client):
        response = auth_client.post(
            "/api/advanced/zones/classify",
            data="null",
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "error" in response.get_json()

    @pytest.mark.integration
    def test_empty_body_returns_400_not_500(self, auth_client):
        response = auth_client.post(
            "/api/advanced/zones/classify",
            data="",
            content_type="application/json",
        )

        assert response.status_code == 400
        assert "error" in response.get_json()
