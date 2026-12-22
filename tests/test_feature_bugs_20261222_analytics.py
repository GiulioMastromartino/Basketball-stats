"""Regression tests for analytics feature bugs (2026-12-22 analytics group).

Covers:
- FB-03: game_type=Playoff honored across analytics endpoints and PDF reports
- FB-04: clutch only counts Q4/OT (not Q1-Q3 final five minutes); game report
  includes overtime clutch events
- FB-05: /api/advanced/player/<name>/advanced returns true usage rate (USG%)
- FB-06: usage endpoints scale by team games in scope, not player games
"""

import pytest

from core.advanced_analytics import ClutchPerformance
from core.advanced_pdf_reports import AdvancedPDFReports
from core.models import Game, GameEvent, LineupSegment, PlayerStat, Season, ShotEvent


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_game(
    db_session,
    team,
    *,
    game_type="Season",
    opponent="Test Opp",
    date="2026-01-01",
    sort_date=None,
    team_score=80,
    opponent_score=70,
):
    game = Game(
        date=date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result="W" if team_score >= opponent_score else "L",
        game_type=game_type,
        sort_date=sort_date or date,
        source="MANUAL",
        team_id=team.id,
    )
    db_session.add(game)
    db_session.flush()
    return game


def _make_stat(
    db_session,
    game,
    player_name,
    *,
    points=10,
    minutes="30:00",
    fgm=4,
    fga=8,
    tpm=1,
    tpa=2,
    ftm=1,
    fta=2,
    oreb=1,
    dreb=4,
    reb=5,
    ast=2,
    stl=1,
    blk=0,
    tov=1,
    pf=1,
):
    stat = PlayerStat(
        game_id=game.id,
        player_name=player_name,
        minutes=minutes,
        points=points,
        fgm=fgm,
        fga=fga,
        fg_percent=50.0,
        tpm=tpm,
        tpa=tpa,
        tp_percent=40.0,
        ftm=ftm,
        fta=fta,
        ft_percent=66.7,
        oreb=oreb,
        dreb=dreb,
        reb=reb,
        ast=ast,
        stl=stl,
        blk=blk,
        tov=tov,
        pf=pf,
        plus_minus=0,
    )
    db_session.add(stat)
    db_session.flush()
    return stat


def _mock_pdf_html(mocker, module, captured):
    html_instance = mocker.MagicMock()
    html_instance.write_pdf.return_value = b"%PDF-1.4\nmock"
    mocker.patch.object(module, "HTML", return_value=html_instance)

    def fake_render(template_name, **context):
        captured["template_name"] = template_name
        captured["context"] = context
        return "<html></html>"

    mocker.patch.object(module, "render_template", side_effect=fake_render)


def _seed_game_types(db_session, team):
    """3 games of each type with distinct scores, players and clutch events."""
    games = {}
    specs = [
        ("Season", "Season", 80, 70, 10, "01"),
        ("Friendly", "Friendly", 90, 60, 20, "02"),
        ("Playoff", "Playoff", 100, 95, 30, "03"),
    ]
    for gtype, prefix, team_score, opp_score, pts, month in specs:
        games[gtype] = []
        for idx in range(3):
            day = idx + 1
            date = f"2026-{month}-{day:02d}"
            game = _make_game(
                db_session,
                team,
                game_type=gtype,
                opponent=f"{prefix} Opp {idx}",
                date=date,
                sort_date=date,
                team_score=team_score,
                opponent_score=opp_score,
            )
            _make_stat(
                db_session,
                game,
                f"{prefix}Only",
                points=pts,
                fgm=4,
                fga=10,
                tpm=1,
                tpa=2,
                ftm=1,
                fta=2,
            )
            games[gtype].append(game)
        db_session.add(
            GameEvent(
                game_id=games[gtype][0].id,
                event_type="SHOT_2PT",
                player_name=f"{prefix}Clutch",
                shot_attempt="made",
                quarter=4,
                time_remaining="3:00",
                score_margin=-2,
                timestamp=1,
            )
        )
    db_session.commit()
    return games


# ---------------------------------------------------------------------------
# FB-03: Playoff filter across analytics endpoints and reports
# ---------------------------------------------------------------------------


class TestPlayoffFilterAnalyticsEndpoints:
    @pytest.mark.integration
    def test_team_overview_filters_playoff(
        self, auth_client, db_session, default_team
    ):
        _seed_game_types(db_session, default_team)
        resp = auth_client.get("/api/analytics/team_overview?game_type=Playoff")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["metrics"]["ppg"] == 100.0
        assert data["metrics"]["win_pct"] == 100.0
        # Trend must contain only the three Playoff games.
        assert len(data["trend"]["labels"]) == 3
        assert all(label.startswith("2026-03-") for label in data["trend"]["labels"])

    @pytest.mark.integration
    def test_player_progression_filters_playoff(
        self, auth_client, db_session, default_team
    ):
        _seed_game_types(db_session, default_team)

        playoff = auth_client.get(
            "/api/analytics/player_progression?player=PlayoffOnly&game_type=Playoff"
        )
        assert playoff.status_code == 200
        data = playoff.get_json()
        assert data["ppg"] == [30, 30, 30]
        assert len(data["dates"]) == 3

        season_in_playoff = auth_client.get(
            "/api/analytics/player_progression?player=SeasonOnly&game_type=Playoff"
        )
        assert season_in_playoff.status_code == 200
        assert "error" in season_in_playoff.get_json()

    @pytest.mark.integration
    def test_multi_compare_filters_playoff(
        self, auth_client, db_session, default_team
    ):
        _seed_game_types(db_session, default_team)
        resp = auth_client.get(
            "/api/analytics/multi_compare?players=PlayoffOnly&stats=points&game_type=Playoff"
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["labels"]) == 3
        assert all(label.startswith("2026-03-") for label in data["labels"])
        dataset = data["datasets"][0]
        assert dataset["label"] == "PlayoffOnly (POINTS)"
        assert dataset["data"] == [30, 30, 30]

    @pytest.mark.integration
    def test_consistency_and_role_filter_playoff(
        self, auth_client, db_session, default_team
    ):
        _seed_game_types(db_session, default_team)

        consistency = auth_client.get(
            "/api/analytics/consistency_leaderboard?game_type=Playoff"
        )
        assert consistency.status_code == 200
        cdata = consistency.get_json()
        assert {row["player"] for row in cdata["consistent"]} == {"PlayoffOnly"}
        assert {row["player"] for row in cdata["volatile"]} == {"PlayoffOnly"}

        roles = auth_client.get("/api/analytics/role_analysis?game_type=Playoff")
        assert roles.status_code == 200
        players = [row["player"] for row in roles.get_json()["players"]]
        assert players == ["PlayoffOnly"]


class TestPlayoffFilterReports:
    @pytest.mark.integration
    def test_team_report_pdf_filters_playoff(
        self, auth_client, db_session, default_team, mocker
    ):
        _seed_game_types(db_session, default_team)
        captured = {}

        def fake_render_pdf(html_cls, html, **kwargs):
            captured["html"] = html
            return b"%PDF-1.4\nmock"

        mocker.patch("web.routes.reports.render_pdf", side_effect=fake_render_pdf)

        resp = auth_client.get("/reports/team/report.pdf?game_type=Playoff")
        assert resp.status_code == 200, resp.data[:300]
        assert resp.data.startswith(b"%PDF")
        html = captured["html"]
        assert "PlayoffOnly" in html
        assert "Playoff Opp 0" in html
        assert "SeasonOnly" not in html
        assert "Season Opp 0" not in html

    @pytest.mark.integration
    def test_clutch_report_pdf_filters_friendly_and_playoff(
        self, auth_client, db_session, default_team, mocker
    ):
        from core import advanced_pdf_reports

        _seed_game_types(db_session, default_team)
        captured = {}
        _mock_pdf_html(mocker, advanced_pdf_reports, captured)

        friendly = auth_client.get("/reports/clutch/report.pdf?game_type=Friendly")
        assert friendly.status_code == 200, friendly.data[:300]
        players = [r["player"] for r in captured["context"]["clutch_stats"]]
        assert players == ["FriendlyClutch"]

        playoff = auth_client.get("/reports/clutch/report.pdf?game_type=Playoff")
        assert playoff.status_code == 200, playoff.data[:300]
        players = [r["player"] for r in captured["context"]["clutch_stats"]]
        assert players == ["PlayoffClutch"]

    @pytest.mark.integration
    def test_season_trends_pdf_filters_playoff(
        self, auth_client, db_session, default_team, mocker
    ):
        from core import advanced_pdf_reports

        _seed_game_types(db_session, default_team)
        captured = {}
        _mock_pdf_html(mocker, advanced_pdf_reports, captured)

        resp = auth_client.get("/reports/season/trends.pdf?game_type=Playoff")
        assert resp.status_code == 200, resp.data[:300]
        context = captured["context"]
        assert context["total_games"] == 3
        assert set(context["player_trends"]) == {"PlayoffOnly"}
        assert context["player_trends"]["PlayoffOnly"]["points"] == [30, 30, 30]

    @pytest.mark.integration
    def test_scouting_card_pdf_filters_playoff(
        self, db_session, default_team, mocker
    ):
        from core import advanced_pdf_reports

        season_game = _make_game(
            db_session,
            default_team,
            game_type="Season",
            opponent="Season Opp",
            date="2026-01-01",
        )
        playoff_game = _make_game(
            db_session,
            default_team,
            game_type="Playoff",
            opponent="Playoff Opp",
            date="2026-02-01",
            team_score=100,
            opponent_score=95,
        )
        _make_stat(db_session, season_game, "Scout Player", points=10)
        _make_stat(db_session, playoff_game, "Scout Player", points=30)
        db_session.add_all(
            [
                ShotEvent(
                    game_id=season_game.id,
                    player_name="Scout Player",
                    shot_type="2pt",
                    result="made",
                    points=2,
                    x_loc=250,
                    y_loc=120,
                    quarter=1,
                ),
                ShotEvent(
                    game_id=playoff_game.id,
                    player_name="Scout Player",
                    shot_type="3pt",
                    result="made",
                    points=3,
                    x_loc=430,
                    y_loc=280,
                    quarter=1,
                ),
            ]
        )
        db_session.commit()

        captured = {}
        _mock_pdf_html(mocker, advanced_pdf_reports, captured)
        AdvancedPDFReports.generate_player_scouting_card(
            "Scout Player", game_type="Playoff", team_id=default_team.id
        )
        context = captured["context"]
        assert context["stats"]["games"] == 1
        assert context["stats"]["points"] == 30
        assert context["games_played"] == 1
        assert context["shot_quality"]["total_shots"] == 1


# ---------------------------------------------------------------------------
# FB-04: clutch quarter scoping (Q4/OT only) and OT in game report
# ---------------------------------------------------------------------------


class TestClutchQuarterScoping:
    @pytest.mark.unit
    def test_is_clutch_situation_requires_fourth_quarter_or_overtime(self):
        assert ClutchPerformance.is_clutch_situation(2, 240, quarter=1) is False
        assert ClutchPerformance.is_clutch_situation(2, 240, quarter=2) is False
        assert ClutchPerformance.is_clutch_situation(2, 240, quarter=3) is False
        assert ClutchPerformance.is_clutch_situation(2, 240, quarter=4) is True
        assert ClutchPerformance.is_clutch_situation(2, 240, quarter=5) is True
        assert ClutchPerformance.is_clutch_situation(-1, 60, quarter=6) is True
        # Backwards-compatible two-argument call keeps prior semantics.
        assert ClutchPerformance.is_clutch_situation(2, 240) is True
        assert ClutchPerformance.is_clutch_situation(10, 240) is False

    @pytest.mark.integration
    def test_clutch_stats_and_season_api_exclude_early_quarters(
        self, auth_client, db_session, default_team
    ):
        game = _make_game(db_session, default_team, game_type="Season")
        db_session.add_all(
            [
                # Q1 close game, final 5 minutes: NOT clutch per docs.
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_2PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=1,
                    time_remaining="4:00",
                    score_margin=2,
                    timestamp=100,
                ),
                # Q4 close game, final 5 minutes: clutch (3PT).
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_3PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=4,
                    time_remaining="2:00",
                    score_margin=1,
                    timestamp=200,
                ),
                # OT close game, under 5 minutes: clutch (FT).
                GameEvent(
                    game_id=game.id,
                    event_type="FT_MADE",
                    player_name="Clutch Guy",
                    quarter=5,
                    time_remaining="1:00",
                    score_margin=-1,
                    timestamp=300,
                ),
            ]
        )
        db_session.commit()

        single = auth_client.get(f"/api/advanced/clutch/{game.id}")
        assert single.status_code == 200
        stats = single.get_json()["clutch_stats"]
        assert stats["clutch_plays"] == 2
        assert stats["clutch_points"] == 4
        assert stats["clutch_fga"] == 1
        assert stats["clutch_fgm"] == 1
        assert stats["clutch_tov"] == 0

        direct = ClutchPerformance.get_clutch_stats(game.id, player_name="Clutch Guy")
        assert direct["clutch_plays"] == 2
        assert direct["clutch_points"] == 4
        assert direct["clutch_fga"] == 1

        season = auth_client.get("/api/advanced/clutch/season?game_type=Season")
        assert season.status_code == 200
        row = next(
            p for p in season.get_json()["players"] if p["player"] == "Clutch Guy"
        )
        assert row["clutch_plays"] == 2
        assert row["clutch_points"] == 4
        assert row["clutch_fga"] == 1
        assert row["clutch_fgm"] == 1

    @pytest.mark.integration
    def test_clutch_report_pdf_excludes_early_quarters(
        self, db_session, default_team, mocker
    ):
        from core import advanced_pdf_reports

        game = _make_game(db_session, default_team, game_type="Season")
        db_session.add_all(
            [
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_2PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=1,
                    time_remaining="4:00",
                    score_margin=2,
                    timestamp=100,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_3PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=4,
                    time_remaining="2:00",
                    score_margin=1,
                    timestamp=200,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="FT_MADE",
                    player_name="Clutch Guy",
                    quarter=5,
                    time_remaining="1:00",
                    score_margin=-1,
                    timestamp=300,
                ),
            ]
        )
        db_session.commit()

        captured = {}
        _mock_pdf_html(mocker, advanced_pdf_reports, captured)
        advanced_pdf_reports.generate_clutch_report_bytes(
            "Season", team_id=default_team.id
        )
        rows = captured["context"]["clutch_stats"]
        assert len(rows) == 1
        assert rows[0]["player"] == "Clutch Guy"
        assert rows[0]["clutch_plays"] == 2
        assert rows[0]["clutch_points"] == 4

    @pytest.mark.integration
    def test_game_report_api_counts_overtime_clutch(
        self, auth_client, db_session, default_team
    ):
        game = _make_game(db_session, default_team, game_type="Season")
        _make_stat(db_session, game, "Clutch Guy", points=5, fgm=2, fga=2)
        db_session.add_all(
            [
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_2PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=1,
                    time_remaining="4:00",
                    score_margin=2,
                    timestamp=100,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_3PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=4,
                    time_remaining="2:00",
                    score_margin=1,
                    timestamp=200,
                ),
                GameEvent(
                    game_id=game.id,
                    event_type="SHOT_2PT",
                    player_name="Clutch Guy",
                    shot_attempt="made",
                    quarter=5,
                    time_remaining="1:00",
                    score_margin=-1,
                    timestamp=300,
                ),
            ]
        )
        db_session.commit()

        resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
        assert resp.status_code == 200
        clutch = resp.get_json()["clutch"]
        assert clutch["plays"] == 2
        assert clutch["points"] == 5
        assert clutch["fga"] == 2
        assert clutch["fgm"] == 2

    @pytest.mark.unit
    def test_report_service_clutch_flags_pass_quarter(self):
        from core.services.report_service import _clutch_flags

        events = [
            GameEvent(
                game_id=1,
                event_type="SHOT_2PT",
                quarter=1,
                time_remaining="4:00",
                score_margin=2,
            ),
            GameEvent(
                game_id=1,
                event_type="SHOT_2PT",
                quarter=4,
                time_remaining="4:00",
                score_margin=2,
            ),
            GameEvent(
                game_id=1,
                event_type="SHOT_2PT",
                quarter=5,
                time_remaining="1:00",
                score_margin=-1,
            ),
        ]
        assert _clutch_flags(events) == [False, True, True]


# ---------------------------------------------------------------------------
# FB-05 / FB-06: true usage rate and team-games team_minutes
# ---------------------------------------------------------------------------


class TestTrueUsageRate:
    @pytest.mark.integration
    def test_advanced_and_usage_agree_with_team_games(
        self, auth_client, db_session, default_team
    ):
        # 2 Season team games; Player A only appears in game 1.
        # Player A: 14 FGA, 3 FTA, 2 TOV, 30:00.
        # Team totals: 58 FGA, 10 FTA, 8 TOV over 2 games.
        game1 = _make_game(
            db_session,
            default_team,
            game_type="Season",
            opponent="Opp 1",
            date="2026-01-01",
        )
        game2 = _make_game(
            db_session,
            default_team,
            game_type="Season",
            opponent="Opp 2",
            date="2026-01-02",
        )
        _make_stat(
            db_session,
            game1,
            "Player A",
            points=20,
            minutes="30:00",
            fgm=7,
            fga=14,
            tpm=2,
            tpa=5,
            ftm=4,
            fta=3,
            tov=2,
        )
        _make_stat(
            db_session,
            game1,
            "Player B",
            points=10,
            minutes="30:00",
            fgm=18,
            fga=44,
            tpm=0,
            tpa=0,
            ftm=1,
            fta=7,
            tov=6,
        )
        _make_stat(
            db_session,
            game2,
            "Player B",
            points=0,
            minutes="30:00",
            fgm=0,
            fga=0,
            tpm=0,
            tpa=0,
            ftm=0,
            fta=0,
            tov=0,
        )
        db_session.commit()

        # USG = 17.32 * (2*200/5) / (30 * (58 + 0.44*10 + 8)) * 100
        expected = round(
            17.32 * (400.0 / 5) / (30.0 * (58 + 0.44 * 10 + 8)) * 100, 1
        )
        assert expected == 65.6

        usage = auth_client.get("/api/advanced/player/Player%20A/usage?game_type=Season")
        assert usage.status_code == 200
        assert usage.get_json()["usage_rate"] == pytest.approx(expected, abs=0.05)

        advanced = auth_client.get(
            "/api/advanced/player/Player%20A/advanced?game_type=Season"
        )
        assert advanced.status_code == 200
        stats = advanced.get_json()["season_stats"]
        assert stats["usage_rate"] == pytest.approx(expected, abs=0.05)

    @pytest.mark.integration
    def test_playoff_usage_and_advanced_agree(
        self, auth_client, db_session, default_team
    ):
        season = _make_game(
            db_session, default_team, game_type="Season", date="2026-01-01"
        )
        playoff = _make_game(
            db_session, default_team, game_type="Playoff", date="2026-02-01"
        )
        # Playoff: Player A 4 FGA/0 FTA/0 TOV in 10:00, teammate 16 FGA,
        # team 20 plays, team_minutes 200 -> USG = (4*40)/(10*20)*100 = 80.0.
        _make_stat(
            db_session,
            playoff,
            "Player A",
            points=7,
            minutes="10:00",
            fgm=3,
            fga=4,
            tpm=1,
            tpa=2,
            ftm=0,
            fta=0,
            tov=0,
        )
        _make_stat(
            db_session,
            playoff,
            "Player Q",
            points=20,
            minutes="30:00",
            fgm=8,
            fga=16,
            tpm=0,
            tpa=0,
            ftm=0,
            fta=0,
            tov=0,
        )
        _make_stat(
            db_session,
            season,
            "Player A",
            points=20,
            minutes="30:00",
            fgm=7,
            fga=14,
            tov=2,
        )
        db_session.commit()

        usage = auth_client.get(
            "/api/advanced/player/Player%20A/usage?game_type=Playoff"
        )
        assert usage.status_code == 200
        assert usage.get_json()["usage_rate"] == pytest.approx(80.0, abs=0.05)

        advanced = auth_client.get(
            "/api/advanced/player/Player%20A/advanced?game_type=Playoff"
        )
        assert advanced.status_code == 200
        stats = advanced.get_json()["season_stats"]
        assert stats["usage_rate"] == pytest.approx(80.0, abs=0.05)

    @pytest.mark.integration
    def test_scouting_card_uses_true_usage_rate(
        self, db_session, default_team, mocker
    ):
        from core import advanced_pdf_reports

        game = _make_game(
            db_session, default_team, game_type="Season", date="2026-01-01"
        )
        _make_stat(
            db_session,
            game,
            "Player A",
            points=20,
            minutes="30:00",
            fgm=7,
            fga=14,
            tpm=2,
            tpa=5,
            ftm=4,
            fta=3,
            tov=2,
        )
        _make_stat(
            db_session,
            game,
            "Player B",
            points=10,
            minutes="30:00",
            fgm=8,
            fga=8,
            tpm=0,
            tpa=0,
            ftm=2,
            fta=2,
            tov=1,
        )
        db_session.commit()

        captured = {}
        _mock_pdf_html(mocker, advanced_pdf_reports, captured)
        AdvancedPDFReports.generate_player_scouting_card(
            "Player A", game_type="Season", team_id=default_team.id
        )
        expected = round(17.32 * 40.0 / (30.0 * (22 + 0.44 * 5 + 3)) * 100, 1)
        assert expected == 84.9
        assert captured["context"]["stats"]["usage_rate"] == pytest.approx(
            expected, abs=0.05
        )


# ---------------------------------------------------------------------------
# FB-07: four factors on a no-stat game must not crash
# ---------------------------------------------------------------------------


class TestFourFactorsNoStatGame:
    @pytest.mark.integration
    def test_four_factors_endpoint_handles_game_without_stats(
        self, auth_client, db_session, default_team
    ):
        empty_game = _make_game(db_session, default_team, date="2026-01-01")
        db_session.commit()

        single = auth_client.get(
            f"/api/advanced/four-factors?game_id={empty_game.id}"
        )
        assert single.status_code == 200
        assert single.get_json()["four_factors"] == {}

        team_scope = auth_client.get(
            "/api/advanced/four-factors?game_type=Season"
        )
        assert team_scope.status_code == 200
        assert team_scope.get_json()["four_factors"] == {}

    @pytest.mark.integration
    def test_nl_query_handles_no_stat_game(
        self, auth_client, db_session, default_team
    ):
        from core import aggregate_cache

        _make_game(db_session, default_team, date="2026-01-01")
        db_session.commit()
        aggregate_cache.invalidate()

        for query in (
            "how is our shooting?",
            "do we have a turnover problem?",
            "how is our rebounding?",
        ):
            resp = auth_client.post(
                "/coaching/nl-query",
                json={"query": query, "game_type": "Season"},
            )
            assert resp.status_code == 200, resp.data[:300]
            data = resp.get_json()
            assert data["answer"]


# ---------------------------------------------------------------------------
# FB-08: consistency_leaderboard / role_analysis honor season scope
# ---------------------------------------------------------------------------


class TestSeasonScopeConsistencyAndRoles:
    @pytest.mark.integration
    def test_consistency_and_roles_filter_selected_season(
        self, auth_client, db_session, default_team
    ):
        old_season = Season(
            team_id=default_team.id,
            name="2024/2025",
            start_date="2024-09-01",
            end_date="2025-06-30",
            is_active=False,
        )
        new_season = Season(
            team_id=default_team.id,
            name="2025/2026",
            start_date="2025-09-01",
            end_date="2026-06-30",
            is_active=True,
        )
        db_session.add_all([old_season, new_season])
        db_session.flush()

        for idx in range(3):
            old_game = _make_game(
                db_session,
                default_team,
                game_type="Season",
                opponent=f"Old Opp {idx}",
                date=f"2024-10-0{idx + 1}",
            )
            old_game.season_id = old_season.id
            _make_stat(
                db_session, old_game, "OldGuy", points=10 + idx, fga=8, fta=2, tov=1
            )

            new_game = _make_game(
                db_session,
                default_team,
                game_type="Season",
                opponent=f"New Opp {idx}",
                date=f"2025-10-0{idx + 1}",
            )
            new_game.season_id = new_season.id
            _make_stat(
                db_session, new_game, "NewGuy", points=20 + idx, fga=8, fta=2, tov=1
            )
        db_session.commit()

        roles = auth_client.get(
            f"/api/analytics/role_analysis?season={new_season.id}"
        )
        assert roles.status_code == 200
        assert [r["player"] for r in roles.get_json()["players"]] == ["NewGuy"]

        consistency = auth_client.get(
            f"/api/analytics/consistency_leaderboard?season={new_season.id}"
        )
        assert consistency.status_code == 200
        cdata = consistency.get_json()
        assert {r["player"] for r in cdata["consistent"]} == {"NewGuy"}
        assert {r["player"] for r in cdata["volatile"]} == {"NewGuy"}

        # Session-selected season is honored when no ?season= override is given.
        with auth_client.session_transaction() as sess:
            sess["current_season_id"] = str(new_season.id)
        session_roles = auth_client.get("/api/analytics/role_analysis")
        assert session_roles.status_code == 200
        assert [
            r["player"] for r in session_roles.get_json()["players"]
        ] == ["NewGuy"]

        old_roles = auth_client.get(
            f"/api/analytics/role_analysis?season={old_season.id}"
        )
        assert old_roles.status_code == 200
        assert [r["player"] for r in old_roles.get_json()["players"]] == ["OldGuy"]


# ---------------------------------------------------------------------------
# FB-09: game lineup rankings use the game's overall rating as baseline
# ---------------------------------------------------------------------------


class TestGameLineupRankingsBaseline:
    @pytest.mark.integration
    def test_lineup_rankings_impact_is_relative_to_game_overall(
        self, auth_client, db_session, default_team
    ):
        game = _make_game(
            db_session,
            default_team,
            game_type="Season",
            opponent="Lineup Opp",
            date="2026-01-03",
            team_score=80,
            opponent_score=70,
        )
        # Team totals: FGA 50, FTA 10, OREB 5, TOV 8 -> poss = 57.4.
        _make_stat(
            db_session,
            game,
            "L1",
            points=40,
            fgm=15,
            fga=25,
            tpm=5,
            tpa=10,
            ftm=5,
            fta=5,
            oreb=2,
            dreb=10,
            reb=12,
            ast=5,
            stl=3,
            blk=1,
            tov=4,
        )
        _make_stat(
            db_session,
            game,
            "L2",
            points=40,
            fgm=15,
            fga=25,
            tpm=5,
            tpa=10,
            ftm=5,
            fta=5,
            oreb=3,
            dreb=10,
            reb=13,
            ast=5,
            stl=2,
            blk=1,
            tov=4,
        )
        db_session.add(
            LineupSegment(
                game_id=game.id,
                start_timestamp=0,
                end_timestamp=60000,
                quarter=1,
                players=["A", "B", "C", "D", "E"],
                lineup_hash="hash1",
                points_scored=10,
                points_allowed=6,
                possessions=8,
                duration_seconds=300,
            )
        )
        db_session.commit()

        resp = auth_client.get(
            f"/api/advanced/lineup/game/{game.id}/rankings"
        )
        assert resp.status_code == 200
        rankings = resp.get_json()["rankings"]
        assert len(rankings) == 1
        row = rankings[0]
        assert row["ortg"] == 125.0
        assert row["drtg"] == 75.0
        assert row["net_rating"] == 50.0
        impact = row["impact"]
        assert impact["offense_delta"] == pytest.approx(-14.4, abs=0.05)
        assert impact["defense_delta"] == pytest.approx(47.0, abs=0.05)
        assert impact["net_delta"] == pytest.approx(32.6, abs=0.05)
