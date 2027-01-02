"""Post-game opponent shot profile: helpers, game page and PDF reports."""

import json

import pytest
from flask import render_template

from core import advanced_pdf_reports
from core import shot_stats
from core.models import Game, GameEvent, PlayerStat, ShotEvent
from core.pdf_exports import PlaysBasedPDFGenerator
from core.services import report_service as report_service_module
from core.services.analytics_service import AnalyticsService
from web.routes import reports as reports_module


def _seed_game_with_shots(db_session, team_id, *, located_extra=True):
    game = Game(
        date="01-04-2026",
        opponent="Shot Opponent",
        team_score=70,
        opponent_score=62,
        result="W",
        game_type="Season",
        sort_date="2026-04-01",
        source="LIVE",
        team_id=team_id,
    )
    db_session.add(game)
    db_session.flush()

    db_session.add(PlayerStat(
        game_id=game.id,
        player_name="Alice",
        minutes="30:00",
        points=10,
        fgm=4,
        fga=9,
        tpm=2,
        tpa=4,
        ftm=0,
        fta=1,
        oreb=1,
        dreb=4,
        reb=5,
        ast=2,
        stl=1,
        blk=0,
        tov=1,
        pf=2,
        plus_minus=8,
        fg_percent=44.4,
        tp_percent=50.0,
        ft_percent=0.0,
    ))
    db_session.add_all([
        ShotEvent(
            game_id=game.id, player_name="Alice", shot_type="2pt",
            result="made", points=2, x_loc=250, y_loc=50, quarter=1,
        ),
        ShotEvent(
            game_id=game.id, player_name="Alice", shot_type="3pt",
            result="missed", points=0, x_loc=20, y_loc=40, quarter=2,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 2, "shot_type": "2pt", "result": "made",
                "x_loc": 250, "y_loc": 50,
            }),
            quarter=1, timestamp=1000,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 0, "shot_type": "3pt", "result": "missed",
                "x_loc": 250, "y_loc": 430,
            }),
            quarter=2, timestamp=1100,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 2, "shot_type": "2pt", "result": "made",
                "x_loc": 100, "y_loc": 210,
            }),
            quarter=3, timestamp=1200,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 1, "shot_type": "ft", "result": "made",
            }),
            quarter=4, timestamp=1300,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_3PT", player_name="Opp 1",
            detail=json.dumps({"team": "AWAY", "shot_type": "3pt"}),
            shot_attempt="made", quarter=4, timestamp=1400,
            x_loc=20, y_loc=40,
        ),
        # v2 live API also wrote a ShotEvent for the AWAY attempt; the team
        # profile must exclude it via the AWAY player name.
        ShotEvent(
            game_id=game.id, player_name="Opp 1", shot_type="3pt",
            result="made", points=3, x_loc=20, y_loc=40, quarter=4,
        ),
        # Home event must never leak into the opponent profile.
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Alice",
            detail=json.dumps({"team": "HOME"}),
            shot_attempt="made", quarter=1, timestamp=1500,
            x_loc=250, y_loc=50,
        ),
    ])
    if located_extra:
        db_session.add_all([
            GameEvent(
                game_id=game.id, event_type="OPP_SCORE",
                detail=json.dumps({
                    "points": 0, "shot_type": "2pt", "result": "missed",
                }),
                quarter=4, timestamp=1600,
            ),
        ])
    db_session.commit()
    return game


def test_opponent_profile_legacy_and_v2_events():
    events = [
        {"event_type": "OPP_SCORE", "quarter": 1, "detail": {
            "points": 2, "shot_type": "2pt", "result": "made",
            "x_loc": 250, "y_loc": 50,
        }},
        {"event_type": "OPP_SCORE", "quarter": 1, "detail": {
            "points": 0, "shot_type": "3pt", "result": "missed",
            "x_loc": 250, "y_loc": 430,
        }},
        {"event_type": "OPP_SCORE", "quarter": 2, "detail": {
            "points": 0, "shot_type": "2pt", "result": "missed",
        }},
        {"event_type": "OPP_SCORE", "quarter": 2, "detail": {
            "points": 1, "shot_type": "ft", "result": "made",
        }},
        {"event_type": "OPP_SCORE", "quarter": 2, "detail": {
            "points": 0, "shot_type": "ft", "result": "missed",
        }},
        {"event_type": "SHOT_3PT", "quarter": 3, "shot_attempt": "made",
         "x_loc": 20, "y_loc": 40, "detail": {"team": "AWAY"}},
        {"event_type": "SHOT_2PT", "quarter": 3, "shot_attempt": "made",
         "x_loc": 250, "y_loc": 50, "detail": {"team": "HOME"}},
        {"event_type": "FT_MADE", "quarter": 4, "detail": {"team": "AWAY"}},
    ]
    profile = shot_stats.build_opponent_shot_profile(events)

    assert profile["has_data"] is True
    assert profile["points"] == 7
    assert profile["fgm"] == 2
    assert profile["fga"] == 4
    assert profile["tpm"] == 1
    assert profile["tpa"] == 2
    assert profile["two_made"] == 1
    assert profile["two_att"] == 2
    assert profile["ftm"] == 2
    assert profile["fta"] == 3
    assert profile["fg_pct"] == 50.0
    assert profile["two_pct"] == 50.0
    assert profile["tp_pct"] == 50.0
    assert profile["ft_pct"] == pytest.approx(66.7, abs=0.05)
    assert profile["efg_pct"] == 62.5
    assert profile["ts_pct"] == pytest.approx(65.8, abs=0.05)
    assert profile["pps"] == 1.75
    assert profile["three_pt_rate_pct"] == 50.0
    assert profile["ft_rate_pct"] == 75.0
    assert profile["located"] == 3
    assert len(profile["located_shots"]) == 3
    assert profile["located_shots"][0]["zone"] == "paint"
    zones = {row["zone"]: row for row in profile["zone_rows"]}
    assert zones["paint"]["made"] == 1
    assert zones["paint"]["att"] == 1
    assert zones["3pt"]["made"] == 1
    assert zones["3pt"]["att"] == 2
    assert zones["paint"]["share"] == 25.0
    quarters = {row["quarter"]: row for row in profile["quarter_rows"]}
    assert quarters[1]["points"] == 2
    assert quarters[2]["points"] == 1
    assert quarters[3]["points"] == 3
    assert quarters[4]["points"] == 1
    assert quarters[2]["ftm"] == 1 and quarters[2]["fta"] == 2


def test_non_finite_details_do_not_raise():
    events = [
        {"event_type": "OPP_SCORE", "quarter": 1,
         "detail": '{"points": Infinity, "shot_type": "2pt"}',
         "x_loc": 250, "y_loc": 50},
        {"event_type": "OPP_SCORE", "quarter": 1,
         "detail": '{"points": NaN, "shot_type": "3pt"}',
         "x_loc": 20, "y_loc": 40},
        {"event_type": "OPP_SCORE", "quarter": 2,
         "detail": "Infinity"},
    ]
    profile = shot_stats.build_opponent_shot_profile(events)
    assert profile["has_data"] is True
    assert profile["points"] == 0
    assert profile["fga"] == 3
    assert profile["located"] == 2


def test_batch_free_throw_details_are_counted():
    events = [
        {"event_type": "FT", "quarter": 1,
         "detail": {"team": "AWAY", "ftm": 2, "fta": 2}},
        {"event_type": "FT", "quarter": 2,
         "detail": {"team": "AWAY", "ftm": 1, "fta": 3}},
    ]
    profile = shot_stats.build_opponent_shot_profile(events)
    assert profile["points"] == 3
    assert profile["ftm"] == 3
    assert profile["fta"] == 5
    assert profile["ft_pct"] == 60.0
    assert profile["ts_pct"] == round(
        3 / (2 * (0 + 0.44 * 5)) * 100, 1
    )


def test_numeric_team_side_token_is_recognized():
    events = [
        {"event_type": "SHOT_2PT", "quarter": 1, "team": 2,
         "shot_attempt": "made", "x_loc": 250, "y_loc": 50,
         "detail": {"shot_type": "2pt"}},
    ]
    profile = shot_stats.build_opponent_shot_profile(events)
    assert profile["has_data"] is True
    assert profile["fgm"] == 1
    assert profile["points"] == 2


def test_filter_team_shot_events_excludes_named_away_players():
    shots = [
        {"player_name": "Alice", "shot_type": "2pt"},
        {"player_name": "Opp 1", "shot_type": "3pt"},
    ]
    events = [
        {"event_type": "SHOT_3PT", "player_name": "Opp 1",
         "detail": {"team": "AWAY"}},
    ]
    kept = shot_stats.filter_team_shot_events(shots, events)
    assert [s["player_name"] for s in kept] == ["Alice"]


def test_team_profile_uses_authoritative_totals():
    shots = [
        {"shot_type": "2pt", "result": "made", "points": 2,
         "x_loc": 250, "y_loc": 50, "quarter": 1},
        {"shot_type": "3pt", "result": "missed", "points": 0,
         "x_loc": 20, "y_loc": 40, "quarter": 2},
    ]
    profile = shot_stats.build_team_shot_profile(shots, totals={
        "points": 10, "fgm": 4, "fga": 10, "tpm": 2, "tpa": 5,
        "ftm": 0, "fta": 0,
    })
    assert profile["points"] == 10
    assert profile["fga"] == 10
    assert profile["efg_pct"] == 50.0
    assert profile["ts_pct"] == 50.0
    assert profile["pps"] == 1.0
    assert profile["located"] == 2
    zones = {row["zone"]: row for row in profile["zone_rows"]}
    assert zones["paint"]["att"] == 1
    assert zones["3pt"]["att"] == 1
    assert zones["paint"]["share"] == 10.0


def test_game_detail_exposes_opponent_efficiency_and_zones(
        db_session, default_team):
    game = _seed_game_with_shots(db_session, default_team.id)

    detail = AnalyticsService.build_game_detail(game.id)

    opp = detail["opponent_shooting"]
    assert opp["has_data"] is True
    assert opp["points"] == 8
    assert opp["fgm"] == 3
    assert opp["fga"] == 5  # 4 located FGs + 1 unlocated miss
    assert opp["tpm"] == 1
    assert opp["tpa"] == 2
    assert opp["ftm"] == 1
    assert opp["fta"] == 1
    assert opp["efg_pct"] == 70.0
    assert opp["ts_pct"] == pytest.approx(73.5, abs=0.1)
    assert opp["pps"] == 1.6
    assert opp["located"] == 4
    assert len(detail["opponent_shots"]) == 4
    assert {shot["result"] for shot in detail["opponent_shots"]} == {
        "made", "missed",
    }
    zones = {row["zone"]: row for row in opp["zone_rows"]}
    assert zones["paint"]["made"] == 1
    assert zones["mid"]["made"] == 1
    assert zones["3pt"]["att"] == 2
    team = detail["team_shooting"]
    assert team["fgm"] == 4
    assert team["fga"] == 9
    assert team["efg_pct"] == pytest.approx(55.6, abs=0.05)
    assert team["located"] == 2
    # AWAY ShotEvent for "Opp 1" must not leak into team zone rows.
    team_zones = {row["zone"]: row for row in team["zone_rows"]}
    assert team_zones["paint"]["att"] == 1
    assert team_zones["3pt"]["att"] == 1
    assert len(team["located_shots"]) == 2
    assert {s["player_name"] for s in team["located_shots"]} == {"Alice"}


def test_game_detail_renders_expanded_opponent_shot_tab(
        auth_client, db_session, default_team):
    game = _seed_game_with_shots(db_session, default_team.id)

    response = auth_client.get(f"/game/{game.id}")

    assert response.status_code == 200
    html = response.data.decode("utf-8")
    assert "Opponent Shooting Efficiency" in html
    assert "eFG%" in html
    assert "TS%" in html
    assert "PPS" in html
    assert "Shot Zones" in html
    assert "Opponent Shot Diet" in html
    assert "Opponent Quarter Breakdown" in html
    assert "70.0%" in html  # opponent eFG%
    assert "Opponent Shots" in html  # tab label stays "Opponent Shots"


def test_game_detail_shows_metrics_even_when_only_unlocated_opponent_events(
        auth_client, db_session, default_team):
    game = _seed_game_with_shots(db_session, default_team.id)
    GameEvent.query.filter_by(game_id=game.id).delete()
    db_session.add(GameEvent(
        game_id=game.id, event_type="OPP_SCORE",
        detail=json.dumps({"points": 2, "shot_type": "2pt",
                           "result": "made"}),
        quarter=1, timestamp=1000,
    ))
    db_session.commit()

    detail = AnalyticsService.build_game_detail(game.id)
    assert detail["opponent_shooting"]["has_data"] is True
    assert detail["opponent_shots"] == []

    response = auth_client.get(f"/game/{game.id}")
    assert response.status_code == 200
    html = response.data.decode("utf-8")
    assert "No located opponent shots tracked for this game" in html
    assert "Opponent Shooting Efficiency" in html
    assert "TS%" in html


def test_game_summary_pdf_includes_opponent_shot_profile(
        app, db_session, default_team, mocker):
    game = _seed_game_with_shots(db_session, default_team.id)
    captured = {}

    def fake_render(template_name, **context):
        captured["template_name"] = template_name
        captured["context"] = context
        return "<html>fake</html>"

    mocker.patch.object(report_service_module, "render_template",
                        side_effect=fake_render)
    mocker.patch.object(report_service_module, "render_pdf",
                        return_value=b"%PDF-1.4")

    filename, pdf_bytes = reports_module.generate_game_pdf_bytes(game.id)

    assert filename is not None
    assert pdf_bytes.startswith(b"%PDF")
    assert captured["template_name"] == "game_summary_pdf.html"
    ctx = captured["context"]
    assert ctx["opponent_shooting"]["has_data"] is True
    assert ctx["opponent_shooting"]["efg_pct"] == 70.0
    assert ctx["team_shooting"]["has_data"] is True
    assert ctx["opponent_shot_chart"]

    with app.test_request_context():
        html = render_template("game_summary_pdf.html", **ctx)
    assert "Shot Charts" in html
    assert "Opponent Shot Profile" in html
    assert "TS%" in html
    assert "Shot diet" in html


def test_visual_game_report_includes_opponent_map_and_profile(
        app, db_session, default_team, mocker):
    game = _seed_game_with_shots(db_session, default_team.id)
    captured = {}
    real_render = advanced_pdf_reports.render_template

    def fake_render(template_name, **context):
        html = real_render(template_name, **context)
        captured["template_name"] = template_name
        captured["context"] = context
        captured["html"] = html
        return html

    mocker.patch.object(advanced_pdf_reports, "render_template",
                        side_effect=fake_render)
    mocker.patch.object(advanced_pdf_reports, "render_pdf",
                        return_value=b"%PDF-1.4")

    with app.test_request_context():
        filename, pdf_bytes = advanced_pdf_reports.AdvancedPDFReports \
            .generate_visual_game_report(game.id)

    assert filename.startswith("visual_game_report_")
    assert pdf_bytes == b"%PDF-1.4"
    assert captured["template_name"] == "reports/visual_game_report.html"
    assert captured["context"]["opponent_shooting"]["has_data"] is True
    assert captured["context"]["opponent_shot_chart"]
    html = captured["html"]
    assert "Opponent Shot Profile" in html
    assert "Shot Charts" in html
    assert "eFG%" in html
    assert "TS%" in html


def test_advanced_game_summary_passes_opponent_shots_and_profile(
        auth_client, db_session, default_team, mocker):
    game = _seed_game_with_shots(db_session, default_team.id)
    captured = {}
    from core.advanced_game_report import TeamBox

    base_box = TeamBox(
        pts=0, fgm=0, fga=1, tpm=0, tpa=0, ftm=0, fta=0,
        orb=6, drb=7, trb=13, ast=2, stl=3, blk=4, tov=5,
    )

    def fake_build(**kwargs):
        captured["opp_shots"] = kwargs["opp_shots"]
        captured["opp_box"] = kwargs["opp_box"]
        return {"team": {}, "opp": {}, "players": []}

    def fake_render(template_name, **context):
        captured["template_name"] = template_name
        captured["context"] = context
        return "<html>fake</html>"

    mocker.patch.object(reports_module, "build_advanced_game_report",
                        side_effect=fake_build)
    mocker.patch.object(reports_module, "_get_opponent_box_score_from_events",
                        return_value=base_box)
    mocker.patch.object(reports_module, "render_template",
                        side_effect=fake_render)
    mocker.patch.object(reports_module, "_render_pdf",
                        return_value=("pdf", 200))

    response = auth_client.get(
        f"/reports/games/{game.id}/advanced_summary.pdf")

    assert response.status_code == 200
    assert len(captured["opp_shots"]) == 4
    assert captured["context"]["opponent_shooting"]["has_data"] is True
    # Shooting fields come from tracked opponent shots; non-shot box fields
    # are preserved instead of being zeroed.
    box = captured["opp_box"]
    assert box.fgm == 3 and box.fga == 5 and box.tpm == 1
    assert box.orb == 6 and box.drb == 7 and box.trb == 13
    assert box.ast == 2 and box.stl == 3 and box.blk == 4 and box.tov == 5


def test_professional_report_includes_opponent_shot_section(
        db_session, default_team):
    game = _seed_game_with_shots(db_session, default_team.id)
    generator = PlaysBasedPDFGenerator()
    story = generator._generate_opponent_shot_analysis(game)
    paragraphs = [
        getattr(item, "text", "") for item in story
    ]
    assert "Opponent Shot Profile" in " ".join(paragraphs)
    assert len(story) >= 3
