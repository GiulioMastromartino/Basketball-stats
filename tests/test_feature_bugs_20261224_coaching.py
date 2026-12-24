"""Regression tests for the 2026-12-24 coaching feature bug group.

Covers:
- FB-10: NL lineup query respects game_type via rank_lineups_for_context.
- FB-11: NL top-scorer query ignores DNP rows.
- FB-12: Development goal progress ignores DNP rows.
- FB-13: Play suggestions rank tried plays before untried plays.
"""

import json

import pytest

from core.dev_goals import goal_progress
from core.models import (
    DevelopmentGoal,
    Game,
    Lineup,
    LineupSegment,
    Play,
    PlayerStat,
    Possession,
)
from core.services.lineup_service import (
    generate_lineup_hash,
    rank_lineups_for_context,
)


def _make_game(db_session, team, *, game_type="Season", date="2024-03-01"):
    game = Game(
        date=date,
        opponent="Test Opponent",
        team_score=75,
        opponent_score=68,
        result="W",
        game_type=game_type,
        sort_date=date,
        source="MANUAL",
        team_id=team.id,
    )
    db_session.add(game)
    db_session.flush()
    return game


def _make_lineup(db_session, team, players, net, game, possessions=45,
                 seconds=900):
    lineup = Lineup(
        lineup_hash=generate_lineup_hash(players),
        players=sorted(players),
        team_id=team.id,
        total_possessions=possessions,
        points_scored=100,
        points_allowed=95,
        ortg=115.0,
        drtg=110.0,
        net_rating=net,
        fgm=20,
        fga=40,
        tpm=6,
        tpa=12,
        tov=5,
        ast=8,
        stl=3,
        blk=2,
        total_seconds=seconds,
        games_played=1,
        segment_count=1,
    )
    db_session.add(lineup)
    db_session.flush()
    segment = LineupSegment(
        game_id=game.id,
        start_timestamp=0,
        end_timestamp=seconds,
        quarter=1,
        players=sorted(players),
        lineup_hash=lineup.lineup_hash,
        lineup_id=lineup.id,
        duration_seconds=seconds,
    )
    db_session.add(segment)
    db_session.commit()
    return lineup


def _nl_query(client, query, game_type="Season"):
    return client.post(
        "/coaching/nl-query",
        data=json.dumps({"query": query, "game_type": game_type}),
        content_type="application/json",
    )


class TestNLQueryLineupGameType:
    """FB-10: Season NL lineup query must ignore Friendly-only lineups."""

    def test_season_query_uses_only_season_lineups(
            self, admin_client, db_session, default_team):
        season_game = _make_game(db_session, default_team,
                                 game_type="Season", date="2024-03-01")
        friendly_game = _make_game(db_session, default_team,
                                   game_type="Friendly", date="2024-03-02")
        season_lineup = _make_lineup(
            db_session, default_team, ["A", "B", "C", "D", "E"],
            net=5.0, game=season_game)
        friendly_lineup = _make_lineup(
            db_session, default_team, ["A", "B", "C", "D", "F"],
            net=25.0, game=friendly_game)

        resp = _nl_query(admin_client, "best lineup vs zone", "Season")
        assert resp.status_code == 200
        data = json.loads(resp.data)
        assert data["intent"] == "lineup"
        top = data["data"]["lineups"][0]
        assert top["lineup_id"] == season_lineup.id
        assert top["players"] == ["A", "B", "C", "D", "E"]
        assert "A, B, C, D, E" in data["answer"]

        # Friendly-only scope sees the Friendly lineup; ALL keeps both.
        friendly = json.loads(
            _nl_query(admin_client, "best lineup", "Friendly").data)
        assert friendly["data"]["lineups"][0]["lineup_id"] == friendly_lineup.id
        every = json.loads(_nl_query(admin_client, "best lineup", "ALL").data)
        assert every["data"]["lineups"][0]["lineup_id"] == friendly_lineup.id
        assert len(every["data"]["lineups"]) == 2

    def test_rank_lineups_for_context_filters_by_game_type(
            self, db_session, default_team):
        season_game = _make_game(db_session, default_team,
                                 game_type="Season", date="2024-03-01")
        friendly_game = _make_game(db_session, default_team,
                                   game_type="Friendly", date="2024-03-02")
        season_lineup = _make_lineup(
            db_session, default_team, ["A", "B", "C", "D", "E"],
            net=5.0, game=season_game)
        friendly_lineup = _make_lineup(
            db_session, default_team, ["A", "B", "C", "D", "F"],
            net=25.0, game=friendly_game)

        season = rank_lineups_for_context(
            default_team.id, "balanced", "Season")
        assert [item["lineup_id"] for item in season["lineups"]] == [season_lineup.id]
        friendly = rank_lineups_for_context(
            default_team.id, "balanced", "Friendly")
        assert [item["lineup_id"] for item in friendly["lineups"]] == [
            friendly_lineup.id]
        every = rank_lineups_for_context(default_team.id, "balanced")
        assert [item["lineup_id"] for item in every["lineups"]] == [
            friendly_lineup.id, season_lineup.id]

    def test_invalid_game_type_returns_400(self, admin_client):
        resp = _nl_query(admin_client, "best lineup", "Bogus")
        assert resp.status_code == 400
        data = json.loads(resp.data)
        assert "game_type" in data["error"]
        assert "allowed" not in data["error"].lower()

    def test_no_games_for_requested_game_type_reports_type(
            self, admin_client, db_session, default_team):
        season_game = _make_game(db_session, default_team,
                                 game_type="Season", date="2024-03-01")
        _make_lineup(db_session, default_team, ["A", "B", "C", "D", "E"],
                     net=5.0, game=season_game)

        direct = rank_lineups_for_context(
            default_team.id, "balanced", "Friendly")
        assert direct["lineups"] == []
        assert "Friendly" in direct["reason"]
        assert "Insufficient" not in direct["reason"]

        data = json.loads(_nl_query(
            admin_client, "best lineup", "Friendly").data)
        assert data["intent"] == "lineup"
        assert data["data"]["lineups"] == []
        assert "Friendly" in data["answer"]
        assert "Insufficient" not in data["answer"]

    def test_games_without_lineup_segments_reports_game_type(
            self, admin_client, db_session, default_team):
        season_game = _make_game(db_session, default_team,
                                 game_type="Season", date="2024-03-01")
        _make_game(db_session, default_team,
                   game_type="Friendly", date="2024-03-02")
        _make_lineup(db_session, default_team, ["A", "B", "C", "D", "E"],
                     net=5.0, game=season_game)

        direct = rank_lineups_for_context(
            default_team.id, "balanced", "Friendly")
        assert direct["lineups"] == []
        assert "Friendly" in direct["reason"]
        assert "Insufficient" not in direct["reason"]

        data = json.loads(_nl_query(
            admin_client, "best lineup", "Friendly").data)
        assert data["data"]["lineups"] == []
        assert "Friendly" in data["answer"]
        assert "Insufficient" not in data["answer"]

    def test_rank_lineups_for_context_unknown_game_type_is_safe(
            self, db_session, default_team):
        season_game = _make_game(db_session, default_team,
                                 game_type="Season", date="2024-03-01")
        _make_lineup(db_session, default_team, ["A", "B", "C", "D", "E"],
                     net=5.0, game=season_game)

        result = rank_lineups_for_context(default_team.id, "balanced", "Bogus")
        assert result["lineups"] == []
        assert "Unknown game type" in result["reason"]
        assert "Bogus" in result["reason"]

    def test_lineup_answer_surfaces_no_games_reason(self, admin_client):
        data = json.loads(_nl_query(
            admin_client, "best lineup", "Season").data)
        assert data["intent"] == "lineup"
        assert data["data"]["lineups"] == []
        assert "No Season games tracked" in data["answer"]

    def test_lineup_answer_surfaces_insufficient_reason(
            self, admin_client, db_session, default_team):
        season_game = _make_game(db_session, default_team,
                                 game_type="Season", date="2024-03-01")
        _make_lineup(db_session, default_team, ["A", "B", "C", "D", "E"],
                     net=5.0, game=season_game, possessions=5)

        data = json.loads(_nl_query(
            admin_client, "best lineup", "Season").data)
        assert data["data"]["lineups"] == []
        assert "Insufficient lineup data" in data["answer"]


class TestNLQueryTopScorerDNP:
    """FB-11: top-scorer PPG must exclude DNP rows (00:00 / blank minutes)."""

    def test_top_scorer_ignores_dnp_rows(
            self, admin_client, db_session, default_team):
        played = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-01")
        missed = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-02")
        db_session.add_all([
            PlayerStat(game_id=played.id, player_name="A",
                       minutes="24:00", points=20),
            PlayerStat(game_id=missed.id, player_name="A",
                       minutes="00:00", points=0),
            PlayerStat(game_id=played.id, player_name="B",
                       minutes="30:00", points=12),
        ])
        db_session.commit()

        data = json.loads(_nl_query(
            admin_client, "who is our top scorer?", "Season").data)
        assert data["data"] == {"player": "A", "ppg": 20.0, "games": 1}

    @pytest.mark.parametrize("dnp_minutes", ["00:00", "0", "0:00", "", None])
    def test_dnp_minutes_variants_excluded(
            self, admin_client, db_session, default_team, dnp_minutes):
        played = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-01")
        missed = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-02")
        db_session.add_all([
            PlayerStat(game_id=played.id, player_name="A",
                       minutes="24:00", points=20),
            PlayerStat(game_id=missed.id, player_name="A",
                       minutes=dnp_minutes, points=0),
            PlayerStat(game_id=played.id, player_name="B",
                       minutes="30:00", points=12),
        ])
        db_session.commit()

        data = json.loads(_nl_query(
            admin_client, "who is our top scorer?", "Season").data)
        assert data["data"] == {"player": "A", "ppg": 20.0, "games": 1}

    @pytest.mark.parametrize(
        "legacy_dnp", ["0.0", "0:0", "00:00:00", "0:60", "DNP"])
    def test_legacy_dnp_excluded_by_top_scorer_and_goal_progress(
            self, admin_client, db_session, default_team, legacy_dnp):
        played = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-01")
        missed = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-02")
        db_session.add_all([
            PlayerStat(game_id=played.id, player_name="A",
                       minutes="24:00", points=20),
            PlayerStat(game_id=missed.id, player_name="A",
                       minutes=legacy_dnp, points=0),
        ])
        goal = DevelopmentGoal(
            team_id=default_team.id,
            player_name="A",
            metric="points",
            target=10,
            window=10,
        )
        db_session.add(goal)
        db_session.commit()

        data = json.loads(_nl_query(
            admin_client, "who is our top scorer?", "Season").data)
        assert data["data"] == {"player": "A", "ppg": 20.0, "games": 1}
        progress = goal_progress(goal)
        assert progress["current"] == 20.0
        assert progress["games_used"] == 1
        assert progress["achieved"] is True


class TestDevGoalProgressDNP:
    """FB-12: development goal progress must not count DNP rows."""

    @pytest.mark.parametrize("dnp_minutes", ["00:00", "0", "0:00", "", None])
    def test_counting_goal_excludes_dnp_rows(
            self, db_session, default_team, dnp_minutes):
        played = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-01")
        missed = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-02")
        db_session.add_all([
            PlayerStat(game_id=played.id, player_name="P",
                       minutes="25:00", points=12),
            PlayerStat(game_id=missed.id, player_name="P",
                       minutes=dnp_minutes, points=0),
        ])
        goal = DevelopmentGoal(
            team_id=default_team.id,
            player_name="P",
            metric="points",
            target=10,
            window=10,
        )
        db_session.add(goal)
        db_session.commit()

        progress = goal_progress(goal)
        assert progress["current"] == 12.0
        assert progress["games_used"] == 1
        assert progress["achieved"] is True

    def test_percentage_goal_excludes_dnp_rows(
            self, db_session, default_team):
        played = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-01")
        missed = _make_game(db_session, default_team,
                            game_type="Season", date="2024-03-02")
        db_session.add_all([
            PlayerStat(game_id=played.id, player_name="P",
                       minutes="20:00", fgm=3, fga=4),
            PlayerStat(game_id=missed.id, player_name="P",
                       minutes="00:00", fgm=0, fga=0),
        ])
        goal = DevelopmentGoal(
            team_id=default_team.id,
            player_name="P",
            metric="fg_percent",
            target=60,
            window=10,
        )
        db_session.add(goal)
        db_session.commit()

        progress = goal_progress(goal)
        assert progress["current"] == 75.0
        assert progress["games_used"] == 1
        assert progress["achieved"] is True


class TestPlaySuggesterTriedBeforeUntried:
    """FB-13: tried plays must outrank untried plays with context boosts."""

    def _seed_plays(self, db_session, default_team, game):
        tried = Play(team_id=default_team.id, name="Tried",
                     play_type="Offense")
        untried_zone = Play(team_id=default_team.id, name="Untried Zone",
                            play_type="Zone Offense")
        untried_plain = Play(team_id=default_team.id, name="Untried Plain",
                             play_type="Offense")
        db_session.add_all([tried, untried_zone, untried_plain])
        db_session.flush()
        # 11 possessions, 1 point total => 0.091 PPP (cold).
        # 3 of those possessions are in Q4 for 0 points => 0.0 Q4 PPP.
        for i in range(8):
            db_session.add(Possession(
                game_id=game.id, start_event_id=100 + i, quarter=1,
                points=1 if i == 0 else 0, play_id=tried.id))
        for i in range(3):
            db_session.add(Possession(
                game_id=game.id, start_event_id=200 + i, quarter=4,
                points=0, play_id=tried.id))
        db_session.commit()
        return tried, untried_zone, untried_plain

    def test_untried_context_boost_does_not_outrank_tried_play(
            self, admin_client, db_session, default_team):
        game = _make_game(db_session, default_team,
                          game_type="Season", date="2024-03-01")
        self._seed_plays(db_session, default_team, game)

        resp = admin_client.get("/coaching/play-suggestions?situation=vs+zone")
        assert resp.status_code == 200
        plays = json.loads(resp.data)["plays"]
        names = [p["name"] for p in plays]
        assert names == ["Tried", "Untried Zone", "Untried Plain"]
        assert plays[0]["verdict"] == "cold"
        assert plays[0]["score"] == 0.091
        assert plays[1]["verdict"] == "untried"
        assert plays[1]["score"] == 0.15
        assert plays[2]["verdict"] == "untried"
        assert plays[2]["score"] == 0.0

    def test_untried_still_trails_with_quarter_param(
            self, admin_client, db_session, default_team):
        game = _make_game(db_session, default_team,
                          game_type="Season", date="2024-03-01")
        self._seed_plays(db_session, default_team, game)

        resp = admin_client.get(
            "/coaching/play-suggestions?situation=vs+zone&quarter=4")
        assert resp.status_code == 200
        plays = json.loads(resp.data)["plays"]
        assert [p["name"] for p in plays] == [
            "Tried", "Untried Zone", "Untried Plain"]
        assert plays[0]["ppp"] == 0.0
        assert plays[0]["score"] == 0.0
        assert "quarter split" in plays[0]["reason"]
        assert plays[1]["verdict"] == "untried"
        assert plays[1]["score"] == 0.15
