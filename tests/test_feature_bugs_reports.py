"""Regression tests for cross-team leaks in PDF report routes (FB-01..FB-05).

Each test seeds two teams (the default team as Team A and a freshly created
Team B), then drives the public PDF routes (or the builders directly) and
asserts that Team B's games, players, shots and events never leak into Team
A's session-scoped report.
"""

from io import BytesIO

from werkzeug.exceptions import NotFound

from core.models import (
    Game,
    GameEvent,
    Play,
    PlayerStat,
    ShotEvent,
    Team,
)
from core.pdf_exports import PlaysBasedPDFGenerator
from core.services import report_service as report_service_module
from web.routes import reports as reports_module


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_team_b(db_session, default_org):
    team_b = Team(
        name="Team Bravo",
        organization_id=default_org.id,
        slug="team-bravo",
    )
    db_session.add(team_b)
    db_session.flush()
    return team_b


def _make_game(
    db_session,
    team_id,
    opponent,
    *,
    date,
    sort_date,
    team_score=80,
    opponent_score=70,
    game_type="Season",
):
    game = Game(
        team_id=team_id,
        date=date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result="W" if team_score > opponent_score else "L",
        game_type=game_type,
        sort_date=sort_date,
        source="IMPORT_JSON",
    )
    db_session.add(game)
    db_session.flush()
    return game


def _make_stat(db_session, game_id, player_name, points=10, minutes="20:00"):
    stat = PlayerStat(
        game_id=game_id,
        player_name=player_name,
        minutes=minutes,
        points=points,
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
    )
    db_session.add(stat)
    db_session.flush()
    return stat


def _seed_two_teams(db_session, default_org, default_team):
    """Seed one Season game for Team A and one for Team B with distinct data."""
    team_b = _make_team_b(db_session, default_org)

    game_a = _make_game(
        db_session,
        default_team.id,
        "Alpha Opponent",
        date="01-03-2026",
        sort_date="2026-03-01",
        team_score=80,
        opponent_score=70,
    )
    game_b = _make_game(
        db_session,
        team_b.id,
        "Bravo Secret Opponent",
        date="02-03-2026",
        sort_date="2026-03-02",
        team_score=95,
        opponent_score=60,
    )

    _make_stat(db_session, game_a.id, "Alice Alpha", points=10)
    _make_stat(db_session, game_b.id, "Alice Alpha", points=30)
    _make_stat(db_session, game_b.id, "Bravo Player", points=25)

    # Shots: one Team A shot and two Team B shots.
    db_session.add_all(
        [
            ShotEvent(
                game_id=game_a.id,
                player_name="Alice Alpha",
                shot_type="2pt",
                result="made",
                points=2,
                x_loc=250,
                y_loc=120,
                quarter=1,
            ),
            ShotEvent(
                game_id=game_b.id,
                player_name="Alice Alpha",
                shot_type="3pt",
                result="made",
                points=3,
                x_loc=430,
                y_loc=280,
                quarter=1,
            ),
            ShotEvent(
                game_id=game_b.id,
                player_name="Bravo Player",
                shot_type="2pt",
                result="made",
                points=2,
                x_loc=200,
                y_loc=150,
                quarter=1,
            ),
        ]
    )

    # Clutch events for both teams.
    db_session.add_all(
        [
            GameEvent(
                game_id=game_a.id,
                event_type="SHOT_2PT",
                player_name="Alice Alpha",
                shot_attempt="made",
                quarter=4,
                time_remaining="1:00",
                score_margin=2,
                timestamp=4000,
            ),
            GameEvent(
                game_id=game_b.id,
                event_type="SHOT_2PT",
                player_name="Bravo Player",
                shot_attempt="made",
                quarter=4,
                time_remaining="1:00",
                score_margin=2,
                timestamp=4100,
            ),
        ]
    )
    db_session.commit()

    return {
        "team_b": team_b,
        "game_a": game_a,
        "game_b": game_b,
    }


def _mock_pdf_html(mocker, module, captured=None):
    """Patch a module's HTML so write_pdf returns fake PDF bytes."""
    html_instance = mocker.MagicMock()
    html_instance.write_pdf.return_value = b"%PDF-1.4\nmock"
    mocker.patch.object(module, "HTML", return_value=html_instance)
    if captured is not None:
        def fake_render(template_name, **context):
            captured["template_name"] = template_name
            captured["context"] = context
            return "<html></html>"

        mocker.patch.object(module, "render_template", side_effect=fake_render)
    return html_instance


def _story_table_text(story):
    """Flatten the text of every reportlab Table in a story."""
    chunks = []
    for item in story:
        cells = getattr(item, "_cellvalues", None)
        if not cells:
            continue
        for row in cells:
            for cell in row:
                chunks.append(getattr(cell, "text", str(cell)))
    return "\n".join(chunks)


# ---------------------------------------------------------------------------
# FB-01: /reports/games/<id>/summary.pdf
# ---------------------------------------------------------------------------


def test_fb01_summary_pdf_rejects_foreign_game(
    auth_client, db_session, default_org, default_team, mocker
):
    seeded = _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, report_service_module, captured)

    foreign = auth_client.get(
        f"/reports/games/{seeded['game_b'].id}/summary.pdf"
    )
    assert foreign.status_code == 404
    assert not foreign.data.startswith(b"%PDF")

    unknown = auth_client.get("/reports/games/999999/summary.pdf")
    assert unknown.status_code == 404

    own = auth_client.get(f"/reports/games/{seeded['game_a'].id}/summary.pdf")
    assert own.status_code == 200, own.data[:300]
    assert own.content_type == "application/pdf"
    assert own.data.startswith(b"%PDF-1.4")
    assert captured["context"]["game"].opponent == "Alpha Opponent"
    assert "Bravo" not in captured["context"]["game"].opponent


def test_fb01_generate_game_pdf_bytes_keeps_optional_team_scope(
    db_session, default_org, default_team, mocker
):
    seeded = _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, report_service_module, captured)

    filename, pdf_bytes = reports_module.generate_game_pdf_bytes(
        seeded["game_b"].id, team_id=default_team.id
    )
    assert filename is None
    assert pdf_bytes is None

    # Backward compatibility: direct callers without team_id still work.
    filename, pdf_bytes = reports_module.generate_game_pdf_bytes(
        seeded["game_b"].id
    )
    assert filename is not None
    assert pdf_bytes == b"%PDF-1.4\nmock"
    assert captured["context"]["game"].opponent == "Bravo Secret Opponent"


# ---------------------------------------------------------------------------
# FB-02: /reports/games/<id>/visual.pdf
# ---------------------------------------------------------------------------


def test_fb02_visual_pdf_rejects_foreign_game(
    auth_client, db_session, default_org, default_team, mocker
):
    from core import advanced_pdf_reports

    seeded = _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, advanced_pdf_reports, captured)

    foreign = auth_client.get(
        f"/reports/games/{seeded['game_b'].id}/visual.pdf"
    )
    assert foreign.status_code == 404

    own = auth_client.get(f"/reports/games/{seeded['game_a'].id}/visual.pdf")
    assert own.status_code == 200, own.data[:300]
    assert own.content_type == "application/pdf"
    assert own.data.startswith(b"%PDF-1.4")
    assert captured["context"]["game"].opponent == "Alpha Opponent"

    # Builder scoped to a foreign team must return no PDF.
    assert advanced_pdf_reports.AdvancedPDFReports.generate_visual_game_report(
        seeded["game_b"].id, team_id=default_team.id
    ) == (None, None)


# ---------------------------------------------------------------------------
# FB-03: scouting card, season trends, clutch report builders/routes
# ---------------------------------------------------------------------------


def test_fb03_scouting_card_route_scopes_to_session_team(
    auth_client, db_session, default_org, default_team, mocker
):
    from core import advanced_pdf_reports

    _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, advanced_pdf_reports, captured)

    response = auth_client.get(
        "/reports/player/Alice%20Alpha/scouting.pdf?game_type=Season"
    )
    assert response.status_code == 200, response.data[:300]
    assert response.content_type == "application/pdf"

    context = captured["context"]
    # Only Team A's game/stat/shot counts.
    assert context["stats"]["games"] == 1
    assert context["stats"]["points"] == 10
    assert context["games_played"] == 1
    assert context["shot_quality"]["total_shots"] == 1

    # A Team B-only player must not be visible to Team A.
    foreign_player = auth_client.get(
        "/reports/player/Bravo%20Player/scouting.pdf?game_type=Season"
    )
    assert foreign_player.status_code == 404


def test_fb03_season_trend_route_scopes_to_session_team(
    auth_client, db_session, default_org, default_team, mocker
):
    from core import advanced_pdf_reports

    _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, advanced_pdf_reports, captured)

    response = auth_client.get(
        "/reports/season/trends.pdf?game_type=Season"
    )
    assert response.status_code == 200, response.data[:300]
    assert response.content_type == "application/pdf"

    context = captured["context"]
    assert context["total_games"] == 1
    assert set(context["player_trends"].keys()) == {"Alice Alpha"}
    assert "Bravo Player" not in context["player_trends"]
    assert context["player_trends"]["Alice Alpha"]["games"] == 1
    assert context["player_trends"]["Alice Alpha"]["points"] == [10]


def test_fb03_clutch_report_route_scopes_to_session_team(
    auth_client, db_session, default_org, default_team, mocker
):
    from core import advanced_pdf_reports

    _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, advanced_pdf_reports, captured)

    response = auth_client.get(
        "/reports/clutch/report.pdf?game_type=Season"
    )
    assert response.status_code == 200, response.data[:300]
    assert response.content_type == "application/pdf"

    context = captured["context"]
    players = [row["player"] for row in context["clutch_stats"]]
    assert players == ["Alice Alpha"]
    assert "Bravo Player" not in players


def test_fb03_season_trend_builder_keeps_optional_team_scope(
    db_session, default_org, default_team, mocker
):
    from core import advanced_pdf_reports

    _seed_two_teams(db_session, default_org, default_team)
    captured = {}
    _mock_pdf_html(mocker, advanced_pdf_reports, captured)

    # Without team_id, the legacy global behavior is preserved.
    advanced_pdf_reports.AdvancedPDFReports.generate_season_trend_report(
        game_type="Season"
    )
    assert captured["context"]["total_games"] == 2
    assert "Bravo Player" in captured["context"]["player_trends"]


# ---------------------------------------------------------------------------
# FB-04: /api/pdf/team
# ---------------------------------------------------------------------------


def _seed_team_report_data(db_session, default_org, default_team):
    team_b = _make_team_b(db_session, default_org)
    game_a = _make_game(
        db_session,
        default_team.id,
        "Alpha Opponent",
        date="01-03-2026",
        sort_date="2026-03-01",
        team_score=80,
        opponent_score=70,
    )
    game_b = _make_game(
        db_session,
        team_b.id,
        "Bravo Secret Opponent",
        date="02-03-2026",
        sort_date="2026-03-02",
        team_score=100,
        opponent_score=50,
    )

    play_a = Play(team_id=default_team.id, name="Alpha Play", play_type="Offense")
    play_b = Play(team_id=team_b.id, name="Bravo Play", play_type="Offense")
    db_session.add_all([play_a, play_b])
    db_session.flush()

    for _ in range(5):
        db_session.add(
            ShotEvent(
                game_id=game_a.id,
                player_name="Alice Alpha",
                shot_type="2pt",
                result="made",
                points=2,
                x_loc=250,
                y_loc=120,
                quarter=1,
                play_id=play_a.id,
            )
        )
        db_session.add(
            ShotEvent(
                game_id=game_b.id,
                player_name="Bravo Player",
                shot_type="3pt",
                result="made",
                points=3,
                x_loc=430,
                y_loc=280,
                quarter=1,
                play_id=play_b.id,
            )
        )
    db_session.commit()
    return {"team_b": team_b, "game_a": game_a, "game_b": game_b}


def test_fb04_team_report_helpers_scope_to_team(
    db_session, default_org, default_team
):
    _seed_team_report_data(db_session, default_org, default_team)
    generator = PlaysBasedPDFGenerator()

    stats = generator._calculate_team_stats(team_id=default_team.id)
    assert stats["total_games"] == 1
    assert stats["wins"] == 1
    assert stats["losses"] == 0
    assert stats["total_points"] == 80
    assert stats["ppg"] == 80.0
    assert stats["ppg_allowed"] == 70.0

    plays_text = _story_table_text(
        generator._generate_team_plays_analysis(team_id=default_team.id)
    )
    assert "Alpha Play" in plays_text
    assert "Bravo Play" not in plays_text

    players_text = _story_table_text(
        generator._generate_team_player_summary(team_id=default_team.id)
    )
    assert "Alice Alpha" in players_text
    assert "Bravo Player" not in players_text

    effectiveness_text = _story_table_text(
        generator._generate_plays_effectiveness(team_id=default_team.id)
    )
    assert "Alpha Play" in effectiveness_text
    assert "Bravo Play" not in effectiveness_text

    # Backward compatibility: no team_id keeps the legacy global aggregation.
    assert generator._calculate_team_stats()["total_games"] == 2


def test_fb04_team_pdf_route_passes_session_team_id(
    auth_client, db_session, default_org, default_team, mocker
):
    _seed_team_report_data(db_session, default_org, default_team)

    instance = mocker.MagicMock()
    instance.generate_team_report_pdf.return_value = BytesIO(b"%PDF-1.4\nmock")
    generator_cls = mocker.patch(
        "web.routes.pdf_export.PlaysBasedPDFGenerator", return_value=instance
    )

    response = auth_client.get("/api/pdf/team")
    assert response.status_code == 200, response.data[:300]
    assert response.content_type == "application/pdf"
    generator_cls.assert_called_once_with()
    instance.generate_team_report_pdf.assert_called_once_with(
        team_id=default_team.id
    )


# ---------------------------------------------------------------------------
# FB-05: /api/pdf/game/<id>
# ---------------------------------------------------------------------------


def test_fb05_game_pdf_route_returns_404_for_foreign_or_unknown_game(
    auth_client, db_session, default_org, default_team, mocker
):
    seeded = _seed_two_teams(db_session, default_org, default_team)

    foreign = auth_client.get(f"/api/pdf/game/{seeded['game_b'].id}")
    assert foreign.status_code == 404
    assert not foreign.data.startswith(b"%PDF")

    unknown = auth_client.get("/api/pdf/game/999999")
    assert unknown.status_code == 404

    own = auth_client.get(f"/api/pdf/game/{seeded['game_a'].id}")
    assert own.status_code == 200, own.data[:300]
    assert own.content_type == "application/pdf"
    assert own.data.startswith(b"%PDF")


def test_fb05_game_pdf_route_does_not_swallow_http_exceptions(
    auth_client, db_session, default_org, default_team, mocker
):
    seeded = _seed_two_teams(db_session, default_org, default_team)

    instance = mocker.MagicMock()
    instance.generate_game_report_pdf.side_effect = NotFound()
    mocker.patch(
        "web.routes.pdf_export.PlaysBasedPDFGenerator", return_value=instance
    )

    response = auth_client.get(f"/api/pdf/game/{seeded['game_a'].id}")
    assert response.status_code == 404
