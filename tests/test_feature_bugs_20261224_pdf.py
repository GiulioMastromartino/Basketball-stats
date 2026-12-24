"""Regression tests for FB-04, FB-05, FB-06 and FB-14 (PDF reports bug group).

Covers:
- FB-04: Visual Game Report score worm / quarterly flow parse tracked
  OPP_SCORE JSON/dict/numeric details and FT events.
- FB-05: Advanced summary opponent box score accepts numeric OPP_SCORE detail.
- FB-06: Visual Game Report quarterly flow includes overtime columns.
- FB-14: Advanced summary PDF uses the game's actual team name, not "LX".
"""

import json
from types import SimpleNamespace

from core.models import Game, GameEvent, PlayerStat
from core.advanced_pdf_reports import AdvancedPDFReports
from core.services.report_service import _get_opponent_box_score_from_events


def _evt(event_type, *, quarter=1, timestamp=1000, detail=None, shot_attempt=None):
    """Lightweight event stand-in accepted by the report builders."""
    return SimpleNamespace(
        event_type=event_type,
        quarter=quarter,
        timestamp=timestamp,
        game_seconds=timestamp,
        detail=detail,
        shot_attempt=shot_attempt,
    )


# ---------------------------------------------------------------------------
# FB-04: Visual Game Report parses tracked OPP_SCORE / FT details
# ---------------------------------------------------------------------------


def test_fb04_visual_report_parses_opp_score_json_details(sample_game):
    sample_game.team_score = 5
    sample_game.opponent_score = 4
    events = [
        _evt("SHOT_2PT", timestamp=1, shot_attempt="made"),
        _evt(
            "OPP_SCORE",
            timestamp=2,
            detail=json.dumps(
                {"points": 2, "shot_type": "2pt", "result": "made"}
            ),
        ),
        _evt(
            "OPP_SCORE",
            timestamp=3,
            detail=json.dumps(
                {"points": 2, "shot_type": "2pt", "result": "made"}
            ),
        ),
        _evt("SHOT_3PT", timestamp=4, shot_attempt="made"),
        _evt(
            "OPP_SCORE",
            timestamp=5,
            detail=json.dumps(
                {"points": 0, "shot_type": "2pt", "result": "missed"}
            ),
        ),
    ]

    worm = AdvancedPDFReports._build_score_worm(events, sample_game)
    progression = worm["progression"][:-1]  # drop final-score append
    assert [p["team_score"] for p in progression] == [2, 2, 2, 5, 5]
    assert [p["opp_score"] for p in progression] == [0, 2, 4, 4, 4]

    flow = AdvancedPDFReports._build_quarterly_flow(events, [], sample_game)
    assert flow["team_scores"][0] == 5
    assert flow["opp_scores"][0] == 4
    assert flow["quarters"][1]["opp"] == 4


def test_fb04_visual_report_handles_dict_numeric_and_ft_details(sample_game):
    sample_game.team_score = 5
    sample_game.opponent_score = 5
    events = [
        _evt("SHOT_2PT", timestamp=1, shot_attempt="made"),
        _evt("FT_MADE", timestamp=2),  # FT_MADE without shot_attempt still counts
        _evt("FT", timestamp=3, detail=json.dumps({"ftm": 2, "fta": 2})),
        _evt("OPP_SCORE", timestamp=4, detail="2"),
        _evt("OPP_SCORE", timestamp=5, detail={"points": 3, "shot_type": "3pt"}),
    ]

    worm = AdvancedPDFReports._build_score_worm(events, sample_game)
    final = worm["progression"][-2]
    assert final["team_score"] == 5
    assert final["opp_score"] == 5

    flow = AdvancedPDFReports._build_quarterly_flow(events, [], sample_game)
    assert flow["team_scores"][0] == 5
    assert flow["opp_scores"][0] == 5


# ---------------------------------------------------------------------------
# FB-05: Advanced summary opponent box score handles numeric detail
# ---------------------------------------------------------------------------


def test_fb05_opponent_box_score_handles_numeric_opp_score_detail(
    db_session, sample_game
):
    db_session.add(
        GameEvent(
            game_id=sample_game.id,
            event_type="OPP_SCORE",
            detail="2",
            quarter=1,
            timestamp=1000,
            game_seconds=60,
        )
    )
    db_session.commit()

    box = _get_opponent_box_score_from_events(sample_game.id)
    assert box is not None
    assert box.pts == 2
    assert box.fgm == 1
    assert box.fga == 1


def test_fb05_advanced_summary_route_accepts_numeric_opp_score_detail(
    auth_client, db_session, default_team, mocker
):
    game = Game(
        date="02-04-2026",
        opponent="Numeric Opp",
        team_score=70,
        opponent_score=60,
        result="W",
        game_type="Season",
        sort_date="2026-04-02",
        source="MANUAL",
        team_id=default_team.id,
    )
    db_session.add(game)
    db_session.flush()
    db_session.add(
        PlayerStat(
            game_id=game.id,
            player_name="Player One",
            minutes="20:00",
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
            ast=2,
            stl=1,
            blk=0,
            tov=1,
            pf=1,
            plus_minus=5,
        )
    )
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="OPP_SCORE",
            detail="2",
            quarter=1,
            timestamp=1000,
            game_seconds=60,
        )
    )
    db_session.commit()

    captured = {}

    def fake_build_advanced_game_report(**kwargs):
        captured["opp_pts"] = kwargs["opp_box"].pts
        return {"team": {}, "opp": {}, "players": []}

    mocker.patch(
        "web.routes.reports.build_advanced_game_report",
        side_effect=fake_build_advanced_game_report,
    )
    mocker.patch("web.routes.reports.render_template", return_value="<html></html>")
    mocker.patch("web.routes.reports._render_pdf", return_value=("pdf", 200))

    response = auth_client.get(f"/reports/games/{game.id}/advanced_summary.pdf")
    assert response.status_code == 200
    assert captured["opp_pts"] == 2


# ---------------------------------------------------------------------------
# FB-06: Visual Game Report quarterly flow includes overtime
# ---------------------------------------------------------------------------


def test_fb06_quarterly_flow_regulation_output_unchanged(sample_game):
    events = [
        _evt("SHOT_2PT", quarter=1, timestamp=1, shot_attempt="made"),
        _evt("SHOT_3PT", quarter=4, timestamp=2, shot_attempt="made"),
        _evt(
            "OPP_SCORE",
            quarter=2,
            timestamp=3,
            detail=json.dumps({"points": 2, "shot_type": "2pt", "result": "made"}),
        ),
    ]

    flow = AdvancedPDFReports._build_quarterly_flow(events, [], sample_game)
    assert flow["labels"] == ["Q1", "Q2", "Q3", "Q4"]
    assert flow["team_scores"] == [2, 0, 0, 3]
    assert flow["opp_scores"] == [0, 2, 0, 0]


def test_fb06_quarterly_flow_includes_single_and_multiple_overtime(sample_game):
    events = [
        _evt("SHOT_2PT", quarter=1, timestamp=1, shot_attempt="made"),
        _evt("SHOT_3PT", quarter=4, timestamp=2, shot_attempt="made"),
        _evt("SHOT_2PT", quarter=5, timestamp=3, shot_attempt="made"),
        _evt(
            "OPP_SCORE",
            quarter=5,
            timestamp=4,
            detail=json.dumps({"points": 3, "shot_type": "3pt", "result": "made"}),
        ),
    ]

    flow = AdvancedPDFReports._build_quarterly_flow(events, [], sample_game)
    assert flow["labels"] == ["Q1", "Q2", "Q3", "Q4", "OT"]
    assert flow["team_scores"] == [2, 0, 0, 3, 2]
    assert flow["opp_scores"] == [0, 0, 0, 0, 3]
    assert flow["quarters"][5] == {"team": 2, "opp": 3}

    events.append(
        _evt(
            "OPP_SCORE",
            quarter=6,
            timestamp=5,
            detail=json.dumps({"points": 2, "shot_type": "2pt", "result": "made"}),
        )
    )
    flow2 = AdvancedPDFReports._build_quarterly_flow(events, [], sample_game)
    assert flow2["labels"] == ["Q1", "Q2", "Q3", "Q4", "OT1", "OT2"]
    assert flow2["team_scores"] == [2, 0, 0, 3, 2, 0]
    assert flow2["opp_scores"] == [0, 0, 0, 0, 3, 2]


def test_fb06_visual_report_template_renders_overtime_label(app, db_session):
    from flask import render_template

    game = SimpleNamespace(
        opponent="OT Opponent",
        date="01-01-2026",
        game_type="Season",
        team_score=80,
        opponent_score=79,
        result="W",
    )
    flow = {
        "quarters": {
            1: {"team": 20, "opp": 20},
            2: {"team": 20, "opp": 20},
            3: {"team": 20, "opp": 20},
            4: {"team": 18, "opp": 18},
            5: {"team": 2, "opp": 1},
        },
        "labels": ["Q1", "Q2", "Q3", "Q4", "OT"],
        "team_scores": [20, 20, 20, 18, 2],
        "opp_scores": [20, 20, 20, 18, 1],
    }
    with app.test_request_context():
        html = render_template(
            "reports/visual_game_report.html",
            game=game,
            stats=[],
            team_totals={
                "points": 80,
                "fgm": 30,
                "fga": 60,
                "tpm": 5,
                "tpa": 15,
                "ftm": 15,
                "fta": 20,
                "reb": 30,
                "ast": 10,
                "stl": 5,
                "blk": 2,
                "tov": 8,
            },
            score_worm={"progression": [], "final_margin": 1},
            quarterly_flow=flow,
            four_factors={},
            top_performers=[],
            shot_chart=None,
            generated_date="January 01, 2026",
        )
    assert '<div class="label">OT</div>' in html
    assert '<div class="label">Q4</div>' in html
    assert ">2</div>" in html
    assert ">1</div>" in html


# ---------------------------------------------------------------------------
# FB-14: Advanced summary PDF uses the actual team name
# ---------------------------------------------------------------------------


def test_fb14_advanced_summary_uses_team_name_not_lx(
    auth_client, db_session, default_team, mocker
):
    default_team.name = "T"
    db_session.commit()

    game = Game(
        date="01-04-2026",
        opponent="Opponent",
        team_score=70,
        opponent_score=60,
        result="W",
        game_type="Season",
        sort_date="2026-04-01",
        source="MANUAL",
        team_id=default_team.id,
    )
    db_session.add(game)
    db_session.flush()
    db_session.add(
        PlayerStat(
            game_id=game.id,
            player_name="Player One",
            minutes="20:00",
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
            ast=2,
            stl=1,
            blk=0,
            tov=1,
            pf=1,
            plus_minus=5,
        )
    )
    db_session.commit()

    captured = {}

    def fake_render_template(template_name, **context):
        captured["template_name"] = template_name
        captured["context"] = context
        return "<html></html>"

    mocker.patch(
        "web.routes.reports.render_template", side_effect=fake_render_template
    )
    mocker.patch("web.routes.reports._render_pdf", return_value=("pdf", 200))

    response = auth_client.get(f"/reports/games/{game.id}/advanced_summary.pdf")
    assert response.status_code == 200
    assert captured["context"]["game"]["team_name"] == "T"
    assert captured["context"]["game"]["team_name"] != "LX"
