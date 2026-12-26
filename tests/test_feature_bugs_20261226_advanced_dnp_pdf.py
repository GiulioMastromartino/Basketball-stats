"""Regression tests for the 2026-12-26 advanced DNP / PDF bug group.

Covers:
- FB-13: DNP (``00:00``/0-minute) rows excluded from advanced player stats,
  scouting card and season-trend report.
- FB-14: parent digest top-scorer PPG excludes DNP rows.
- FB-17: visual game report infers team points from OPP_SCORE score_margin
  jumps in both the score worm and the quarterly flow.
"""

import json
from types import SimpleNamespace

import pytest

from core.advanced_pdf_reports import AdvancedPDFReports
from core.comms_templates import parent_digest_context
from core.models import Game, PlayerStat


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_game(
    db_session,
    team,
    *,
    opponent="Test Opp",
    date="2026-01-01",
    game_type="Season",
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
        sort_date=date,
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
    minutes="30:00",
    points=10,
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
        tpm=tpm,
        tpa=tpa,
        ftm=ftm,
        fta=fta,
        oreb=oreb,
        dreb=dreb,
        reb=reb,
        ast=ast,
        stl=stl,
        blk=blk,
        tov=tov,
        pf=pf,
    )
    db_session.add(stat)
    db_session.flush()
    return stat


def _dnp_row(db_session, game, player_name, minutes="00:00"):
    return _make_stat(
        db_session,
        game,
        player_name,
        minutes=minutes,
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


def _capture_render(mocker):
    captured = {}

    def fake_render(template_name, **context):
        captured["template_name"] = template_name
        captured["context"] = context
        return "<html></html>"

    html_instance = mocker.MagicMock()
    html_instance.write_pdf.return_value = b"pdf"
    mocker.patch("core.advanced_pdf_reports.render_template", side_effect=fake_render)
    mocker.patch("core.advanced_pdf_reports.HTML", return_value=html_instance)
    return captured


def _seed_dnp_fixture(db_session, team):
    g1 = _make_game(db_session, team, opponent="Played", date="2026-01-01")
    g2 = _make_game(db_session, team, opponent="DNPgame", date="2026-01-02")

    _make_stat(
        db_session,
        g1,
        "DnpGuy",
        minutes="30:00",
        points=12,
        fgm=5,
        fga=10,
        tpm=1,
        tpa=3,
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
    )
    _make_stat(
        db_session,
        g1,
        "Teammate",
        minutes="30:00",
        points=8,
        fgm=3,
        fga=8,
        tpm=0,
        tpa=2,
        ftm=2,
        fta=2,
        oreb=1,
        dreb=3,
        reb=4,
        ast=1,
        stl=0,
        blk=0,
        tov=1,
        pf=1,
    )
    _dnp_row(db_session, g2, "DnpGuy")
    _make_stat(
        db_session,
        g2,
        "Teammate",
        minutes="30:00",
        points=10,
        fgm=4,
        fga=8,
        tpm=1,
        tpa=2,
        ftm=1,
        fta=2,
        oreb=1,
        dreb=3,
        reb=4,
        ast=1,
        stl=0,
        blk=0,
        tov=1,
        pf=1,
    )
    db_session.commit()
    return g1, g2


# ---------------------------------------------------------------------------
# FB-13: DNP rows are missed games
# ---------------------------------------------------------------------------


class TestAdvancedPlayerStatsExcludesDnp:
    @pytest.mark.integration
    def test_advanced_endpoint_excludes_dnp_rows(
        self, auth_client, db_session, default_team
    ):
        _seed_dnp_fixture(db_session, default_team)

        resp = auth_client.get("/api/advanced/player/DnpGuy/advanced?game_type=ALL")
        assert resp.status_code == 200
        stats = resp.get_json()["season_stats"]
        assert stats["games"] == 1
        assert stats["points"] == 12
        assert stats["ppg"] == 12.0
        assert stats["rpg"] == 5.0
        assert stats["apg"] == 2.0
        assert stats["fg_pct"] == 50.0
        assert stats["tp_pct"] == 33.3

    @pytest.mark.integration
    def test_advanced_endpoint_all_dnp_player_returns_404(
        self, auth_client, db_session, default_team
    ):
        g = _make_game(db_session, default_team)
        _dnp_row(db_session, g, "DnpOnly")
        _make_stat(db_session, g, "Teammate")
        db_session.commit()

        resp = auth_client.get("/api/advanced/player/DnpOnly/advanced?game_type=ALL")
        assert resp.status_code == 404

    @pytest.mark.integration
    def test_advanced_endpoint_excludes_dnp_with_other_dnp_spellings(
        self, auth_client, db_session, default_team
    ):
        g1 = _make_game(db_session, default_team, date="2026-01-01")
        g2 = _make_game(db_session, default_team, date="2026-01-02")
        g3 = _make_game(db_session, default_team, date="2026-01-03")
        g4 = _make_game(db_session, default_team, date="2026-01-04")
        _make_stat(db_session, g1, "SpellGuy", minutes="20:00", points=10)
        _dnp_row(db_session, g2, "SpellGuy", minutes="0:00")
        _dnp_row(db_session, g3, "SpellGuy", minutes="")
        _dnp_row(db_session, g4, "SpellGuy", minutes=None)
        db_session.commit()

        resp = auth_client.get("/api/advanced/player/SpellGuy/advanced?game_type=ALL")
        assert resp.status_code == 200
        stats = resp.get_json()["season_stats"]
        assert stats["games"] == 1
        assert stats["ppg"] == 10.0


class TestScoutingCardExcludesDnp:
    def test_scouting_card_games_and_consistency_ignore_dnp(
        self, db_session, default_team, mocker
    ):
        _seed_dnp_fixture(db_session, default_team)
        captured = _capture_render(mocker)

        filename, pdf_bytes = AdvancedPDFReports.generate_player_scouting_card(
            "DnpGuy", "ALL", team_id=default_team.id
        )

        assert filename is not None
        assert pdf_bytes == b"pdf"
        ctx = captured["context"]
        assert ctx["games_played"] == 1
        assert ctx["consistency"]["mean"] == 12.0
        assert ctx["stats"]["games"] == 1
        assert ctx["stats"]["ppg"] == 12.0

    def test_scouting_card_all_dnp_returns_none(
        self, db_session, default_team, mocker
    ):
        g = _make_game(db_session, default_team)
        _dnp_row(db_session, g, "DnpOnly")
        _make_stat(db_session, g, "Teammate")
        db_session.commit()
        _capture_render(mocker)

        assert AdvancedPDFReports.generate_player_scouting_card(
            "DnpOnly", "ALL", team_id=default_team.id
        ) == (None, None)


class TestSeasonTrendExcludesDnp:
    def test_season_trend_ignores_dnp_rows(self, db_session, default_team, mocker):
        _seed_dnp_fixture(db_session, default_team)
        captured = _capture_render(mocker)

        filename, pdf_bytes = AdvancedPDFReports.generate_season_trend_report(
            game_type="ALL", team_id=default_team.id
        )

        assert filename is not None
        assert pdf_bytes == b"pdf"
        trends = captured["context"]["player_trends"]
        assert "DnpGuy" in trends
        trend = trends["DnpGuy"]
        assert trend["games"] == 1
        assert trend["points"] == [12]
        assert trend["mean"] == 12.0
        assert trend["rolling_5"] == [None]

    def test_season_trend_all_dnp_player_is_skipped(
        self, db_session, default_team, mocker
    ):
        g = _make_game(db_session, default_team)
        _dnp_row(db_session, g, "DnpOnly")
        db_session.commit()
        captured = _capture_render(mocker)

        filename, pdf_bytes = AdvancedPDFReports.generate_season_trend_report(
            game_type="ALL", team_id=default_team.id
        )

        assert filename is not None
        assert "DnpOnly" not in captured["context"]["player_trends"]


# ---------------------------------------------------------------------------
# FB-14: parent digest top-scorer PPG excludes DNP rows
# ---------------------------------------------------------------------------


def _row(player_name, points, minutes):
    return SimpleNamespace(player_name=player_name, points=points, minutes=minutes)


class TestParentDigestExcludesDnp:
    def test_dnp_zero_minutes_does_not_dilute_top_scorer(self):
        games = [SimpleNamespace(result="W"), SimpleNamespace(result="W")]
        rows = [
            _row("Star", 20, "30:00"),
            _row("Star", 0, "00:00"),
            _row("Bench", 12, "25:00"),
            _row("Bench", 12, "25:00"),
        ]

        ctx = parent_digest_context("Team", games, rows)

        assert ctx["top_scorer"] == "Star"
        assert ctx["top_points"] == 20.0

    @pytest.mark.parametrize("dnp_minutes", ["00:00", "0:00", "0", "", None])
    def test_all_dnp_spellings_are_excluded(self, dnp_minutes):
        rows = [
            _row("Star", 20, "30:00"),
            _row("Star", 0, dnp_minutes),
            _row("Bench", 12, "25:00"),
            _row("Bench", 12, "25:00"),
        ]

        ctx = parent_digest_context("Team", [], rows)

        assert ctx["top_scorer"] == "Star"
        assert ctx["top_points"] == 20.0

    def test_all_dnp_rows_keep_empty_sentinel(self):
        rows = [_row("Star", 0, "00:00"), _row("Bench", 0, "0:00")]

        ctx = parent_digest_context("Team", [], rows)

        assert ctx["top_scorer"] == "—"
        assert ctx["top_points"] == 0.0

    def test_played_rows_unchanged(self):
        rows = [
            _row("Player A", 20, "30:00"),
            _row("Player A", 10, "30:00"),
            _row("Player B", 12, "30:00"),
            _row("Player B", 14, "30:00"),
        ]

        ctx = parent_digest_context("Team", [], rows)

        assert ctx["top_scorer"] == "Player A"
        assert ctx["top_points"] == 15.0


# ---------------------------------------------------------------------------
# FB-17: visual report infers team points from OPP_SCORE margin jumps
# ---------------------------------------------------------------------------


def _opp_event(ts, *, margin, detail, quarter=1):
    return SimpleNamespace(
        event_type="OPP_SCORE",
        quarter=quarter,
        timestamp=ts,
        game_seconds=ts * 10,
        detail=json.dumps(detail),
        score_margin=margin,
        shot_attempt=None,
    )


class TestVisualReportMarginInference:
    def _events(self):
        return [
            _opp_event(
                1,
                margin=-2,
                detail={"points": 2, "shot_type": "2pt", "result": "made"},
            ),
            _opp_event(
                2,
                margin=0,
                detail={"points": 0, "shot_type": "2pt", "result": "miss"},
            ),
            _opp_event(
                3,
                margin=3,
                detail={"points": 0, "shot_type": "3pt", "result": "miss"},
            ),
        ]

    def test_score_worm_infers_team_points_from_margin_jumps(self):
        game = SimpleNamespace(team_score=5, opponent_score=2, id=1)
        worm = AdvancedPDFReports._build_score_worm(self._events(), game)

        team_scores = [p["team_score"] for p in worm["progression"]]
        opp_scores = [p["opp_score"] for p in worm["progression"]]
        assert team_scores == [0, 2, 5, 5]
        assert opp_scores == [2, 2, 2, 2]
        assert worm["final_margin"] == 3

    def test_quarterly_flow_infers_team_points_from_margin_jumps(self):
        game = SimpleNamespace(team_score=5, opponent_score=2, id=1)
        flow = AdvancedPDFReports._build_quarterly_flow(self._events(), [], game)

        assert flow["team_scores"] == [5, 0, 0, 0]
        assert flow["opp_scores"] == [2, 0, 0, 0]
        assert flow["quarters"][1] == {"team": 5, "opp": 2}

    def test_numeric_detail_without_margin_still_works(self):
        events = [
            SimpleNamespace(
                event_type="OPP_SCORE",
                quarter=1,
                timestamp=1,
                detail=json.dumps(2),
                score_margin=None,
                shot_attempt=None,
            )
        ]
        game = SimpleNamespace(team_score=0, opponent_score=2, id=1)
        worm = AdvancedPDFReports._build_score_worm(events, game)
        flow = AdvancedPDFReports._build_quarterly_flow(events, [], game)

        assert worm["progression"][0]["team_score"] == 0
        assert worm["progression"][0]["opp_score"] == 2
        assert flow["team_scores"] == [0, 0, 0, 0]
        assert flow["opp_scores"] == [2, 0, 0, 0]

    def test_negative_margin_correction_clamped_at_zero(self):
        events = [
            _opp_event(
                1,
                margin=-5,
                detail={"points": 0, "shot_type": "2pt", "result": "miss"},
            )
        ]
        game = SimpleNamespace(team_score=0, opponent_score=0, id=1)
        worm = AdvancedPDFReports._build_score_worm(events, game)
        flow = AdvancedPDFReports._build_quarterly_flow(events, [], game)

        worm_team_scores = [p["team_score"] for p in worm["progression"]]
        assert all(score >= 0 for score in worm_team_scores)
        assert worm_team_scores == [0, 0]
        assert flow["team_scores"] == [0, 0, 0, 0]
        assert flow["quarters"][1]["team"] == 0
