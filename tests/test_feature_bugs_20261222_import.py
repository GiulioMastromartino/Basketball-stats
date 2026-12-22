"""Regression tests for feature bug batch 20261222 (import/persistence).

FB-14: API v1 PDF import must reject duplicates and invalid/blank dates.
FB-15: CLI CSV import must persist optional REB_CONCEDED.
FB-16: Live/JSON saves must preserve minutes from minutes_seconds and numeric
       minutes instead of erasing them to "00:00".
FB-17: CSV frame_to_players must skip whitespace-padded Total rows and
       normalize blank/NaN minutes to numeric zero.
FB-18: save_canvas updates must preserve omitted metadata and replace
       sequences when ``frames`` is present (including an empty list).
"""
import base64
import io
import json
from unittest.mock import patch

import pytest

import cli_import
from core.models import Game, PlayerStat, Play, PlaySequence


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_box_pdf(path, opponent="Lakers", date="15/03", year="2025",
                  score="win [95 - 88]"):
    """Generate a minimal real box-score PDF (reportlab table + header)."""
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    header = ["Name", "MIN", "PTS", "FGM", "FGA", "FG%", "3PM", "3PA", "3P%",
              "FTM", "FTA", "FT%", "OREB", "DREB", "REB", "AST", "TOV",
              "STL", "BLK", "PF"]
    row = ["John Doe", "24:30", "18", "7", "14", "50.0", "2", "5", "40.0",
           "2", "3", "66.7", "1", "4", "5", "3", "2", "1", "2", "3"]

    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=letter)
    table = Table([header, row], repeatRows=1)
    table.setStyle(TableStyle([
        ("GRID", (0, 0), (-1, -1), 0.5, colors.black),
        ("FONTSIZE", (0, 0), (-1, -1), 7),
    ]))
    doc.build([
        Paragraph(f"{date} - {opponent}", styles["Normal"]),
        Paragraph(score, styles["Normal"]),
        Paragraph(year, styles["Normal"]),
        Spacer(1, 12),
        table,
    ])


def _post_pdf_import(client, raw, filename="game.pdf", **form):
    data = {"import_type": "pdf", "file": (io.BytesIO(raw), filename)}
    data.update(form)
    return client.post(
        "/api/v1/import", data=data, content_type="multipart/form-data"
    )


CSV_HEADER = ("Name,MIN,PTS,FGM,FGA,FG%,3PM,3PA,3P%,FTM,FTA,FT%,"
              "OREB,DREB,REB,AST,TOV,STL,BLK,PF")
CSV_ROW1 = ("John Doe,24:30,18,7,14,50.0,2,5,40.0,2,3,66.7,"
            "1,4,5,3,2,1,2,3")
CSV_ROW2 = ("Jane Smith,28:15,22,9,16,56.2,3,7,42.9,1,2,50.0,"
            "2,5,7,4,3,1,0,2")
CSV_TOTAL = ("Total,52:45,40,16,30,53.3,5,12,41.7,3,5,60.0,"
             "3,9,12,7,5,2,2,5")
CSV_FILENAME = "Lakers_95-88_15-03-2025_S.csv"


# ---------------------------------------------------------------------------
# FB-14 — API v1 PDF import duplicates and invalid dates
# ---------------------------------------------------------------------------

def test_api_pdf_import_rejects_duplicate(auth_client, db_session, tmp_path):
    pdf_path = tmp_path / "game.pdf"
    _make_box_pdf(pdf_path)
    raw = pdf_path.read_bytes()

    first = _post_pdf_import(auth_client, raw, filename="game.pdf")
    assert first.status_code == 200, first.data[:500]
    first_data = json.loads(first.data)
    assert first_data["success_count"] == 1, first_data
    assert first_data["errors"] == []
    assert Game.query.count() == 1

    second = _post_pdf_import(auth_client, raw, filename="game.pdf")
    assert second.status_code == 200, second.data[:500]
    second_data = json.loads(second.data)
    assert second_data["success_count"] == 0, second_data
    assert any("already exists" in e.lower()
               for e in second_data["errors"]), second_data
    assert Game.query.count() == 1


@pytest.mark.parametrize("explicit_date", [None, "not-a-date", "31/02/2025"])
def test_api_pdf_import_rejects_missing_or_invalid_date(
    auth_client, db_session, explicit_date
):
    parsed = {
        "players": [
            {"name": "John Doe", "minutes": "24:30", "points": 18,
             "fgm": 7, "fga": 14, "reb": 5}
        ],
        "opponent": "Blank Date Opp",
        "date": "" if explicit_date is None else "15/03/2025",
        "team_score": 95,
        "opponent_score": 88,
        "result": "W",
        "game_type": "Season",
    }
    form = {}
    if explicit_date is not None:
        form["date"] = explicit_date

    with patch("web.routes.api_v1.parse_game_pdf", return_value=parsed):
        resp = _post_pdf_import(
            auth_client, b"%PDF-1.4 fake", filename="blank.pdf", **form
        )

    assert resp.status_code == 200, resp.data[:500]
    data = json.loads(resp.data)
    assert data["success_count"] == 0, data
    assert data["errors"], data
    assert any("date" in e.lower() for e in data["errors"]), data
    assert Game.query.count() == 0


# ---------------------------------------------------------------------------
# FB-15 — CLI CSV import persists REB_CONCEDED
# ---------------------------------------------------------------------------

def test_cli_import_persists_reb_conceded(app, db_session, default_team,
                                          tmp_path):
    header = CSV_HEADER + ",REB_CONCEDED"
    row1 = CSV_ROW1 + ",7"
    row2 = CSV_ROW2 + ",3"
    total = CSV_TOTAL + ",10"
    content = "\n".join([header, row1, row2, total]) + "\n"
    (tmp_path / CSV_FILENAME).write_text(content, encoding="utf-8")

    result = cli_import.import_all_csvs(
        app=app, games_dir=str(tmp_path), team_id=default_team.id
    )

    assert result["imported"] == 1, result
    assert result["errors"] == 0, result
    john = PlayerStat.query.filter_by(player_name="John Doe").one()
    jane = PlayerStat.query.filter_by(player_name="Jane Smith").one()
    assert john.reb_conceded == 7
    assert jane.reb_conceded == 3


# ---------------------------------------------------------------------------
# FB-16 — Live/JSON save preserves minutes
# ---------------------------------------------------------------------------

def test_live_save_preserves_minutes_seconds_and_numeric_minutes(
    auth_client, db_session
):
    payload = {
        "date": "2024-02-17",
        "opponent": "Minutes Opp",
        "team_score": 10,
        "opponent_score": 8,
        "player_stats": {
            "Min Guy": {
                "points": 10, "fgm": 4, "fga": 8,
                "minutes_seconds": 1500,
            },
            "Num Guy": {
                "points": 4, "fgm": 2, "fga": 4,
                "minutes": 25,
            },
        },
    }

    resp = auth_client.post(
        "/live-game/save", json=payload, content_type="application/json"
    )
    assert resp.status_code in (200, 201), resp.data[:500]

    game = Game.query.filter_by(opponent="Minutes Opp").one()
    minutes = {
        s.player_name: s.minutes
        for s in PlayerStat.query.filter_by(game_id=game.id).all()
    }
    assert minutes == {"Min Guy": "25:00", "Num Guy": "25:00"}


def test_live_save_minutes_variants_and_list_path(auth_client, db_session):
    payload = {
        "date": "2024-02-18",
        "opponent": "Minutes Variants Opp",
        "team_score": 12,
        "opponent_score": 10,
        "player_stats": {
            "Total Seconds": {"points": 2, "total_seconds": 900},
            "Seconds Guy": {"points": 2, "seconds": 3661},
            "Quarter Guy": {"points": 2, "quarter_minutes": 12},
            "Decimal Str": {"points": 2, "minutes": "25.5"},
            "Minutes Clock": {"points": 2, "minutes": "24:30"},
            "Garbage Guy": {"points": 2, "minutes": "notatime"},
            "Missing Guy": {"points": 2},
        },
    }

    resp = auth_client.post(
        "/live-game/save", json=payload, content_type="application/json"
    )
    assert resp.status_code in (200, 201), resp.data[:500]

    game = Game.query.filter_by(opponent="Minutes Variants Opp").one()
    minutes = {
        s.player_name: s.minutes
        for s in PlayerStat.query.filter_by(game_id=game.id).all()
    }
    assert minutes == {
        "Total Seconds": "15:00",
        "Seconds Guy": "61:01",
        "Quarter Guy": "12:00",
        "Decimal Str": "25:30",
        "Minutes Clock": "24:30",
        "Garbage Guy": "00:00",
        "Missing Guy": "00:00",
    }

    # List-based (nested/import) path must accept the same legacy seconds keys.
    nested = {
        "game": {
            "date": "2024-02-19",
            "opponent": "Minutes List Opp",
            "team_score": 12,
            "opponent_score": 10,
        },
        "player_stats": [
            {"player_name": "List Seconds", "points": 2,
             "minutes_seconds": 1500},
            {"player_name": "List Numeric", "points": 2, "minutes": 25},
            {"player_name": "List Clock", "points": 2, "minutes": "24:30"},
        ],
    }
    resp2 = auth_client.post(
        "/live-game/save", json=nested, content_type="application/json"
    )
    assert resp2.status_code in (200, 201), resp2.data[:500]
    game2 = Game.query.filter_by(opponent="Minutes List Opp").one()
    minutes2 = {
        s.player_name: s.minutes
        for s in PlayerStat.query.filter_by(game_id=game2.id).all()
    }
    assert minutes2 == {
        "List Seconds": "25:00",
        "List Numeric": "25:00",
        "List Clock": "24:30",
    }


# ---------------------------------------------------------------------------
# FB-17 — CSV Total whitespace and blank MIN normalization
# ---------------------------------------------------------------------------

def test_csv_import_skips_padded_total_and_defaults_blank_minutes(
    auth_client, db_session
):
    total_padded = "Total ," + CSV_TOTAL.split(",", 1)[1]
    blank_min = ("Blank Min,,2,1,2,50.0,0,0,0.0,0,0,0.0,"
                 "0,0,0,0,0,0,0,0")
    content = "\n".join(
        [CSV_HEADER, CSV_ROW1, total_padded, blank_min]
    ) + "\n"

    preview_resp = auth_client.post("/upload-game/preview", json={
        "content": content,
        "filename": CSV_FILENAME,
        "column_mapping": {},
        "date_override": "",
    })
    assert preview_resp.status_code == 200, preview_resp.data[:500]
    preview = json.loads(preview_resp.data)
    assert preview["valid"] is True, preview
    assert preview["player_rows"] == 2, preview

    commit_resp = auth_client.post("/upload-game/commit", json={
        "content": content,
        "filename": CSV_FILENAME,
        "column_mapping": {},
        "date_override": "",
    })
    assert commit_resp.status_code == 201, commit_resp.data[:500]
    game_id = json.loads(commit_resp.data)["game_id"]
    stats = PlayerStat.query.filter_by(game_id=game_id).all()
    assert len(stats) == 2, [(s.player_name, s.minutes) for s in stats]
    by_name = {s.player_name: s for s in stats}
    assert set(by_name) == {"John Doe", "Blank Min"}
    assert by_name["John Doe"].minutes == "24:30"
    assert by_name["Blank Min"].minutes == "0"


# ---------------------------------------------------------------------------
# FB-18 — Play builder save_canvas updates preserve metadata / replace frames
# ---------------------------------------------------------------------------

def _create_play_with_frame(client):
    payload = {
        "play_id": None,
        "metadata": {
            "name": "Canvas Preserve Play",
            "play_type": "Defense",
            "description": "Keep this description",
            "difficulty": "Hard",
            "personnel": "Guards",
            "tags": "motion,press",
            "court_type": "full",
        },
        "canvas_json": {"objects": [{"type": "arrow"}]},
        "diagram_svg": "<svg></svg>",
        "frames": [
            {"data": {"objects": [{"type": "arrow"}]}, "caption": "Phase 1"}
        ],
    }
    resp = client.post("/api/v1/plays/api/save-canvas", json=payload)
    assert resp.status_code == 200, resp.data[:500]
    return json.loads(resp.data)["play_id"]


def test_save_canvas_empty_frames_deletes_sequences_and_preserves_metadata(
    auth_client, db_session
):
    play_id = _create_play_with_frame(auth_client)
    assert PlaySequence.query.filter_by(play_id=play_id).count() == 1

    # Same subset the play builder sends; difficulty/personnel/tags omitted.
    resp = auth_client.post("/api/v1/plays/api/save-canvas", json={
        "play_id": play_id,
        "metadata": {
            "name": "Canvas Preserve Play",
            "play_type": "Defense",
            "description": "Updated description",
            "court_type": "full",
        },
        "canvas_json": {"objects": []},
        "frames": [],
    })
    assert resp.status_code == 200, resp.data[:500]

    db_session.expire_all()
    play = Play.query.get(play_id)
    assert play.description == "Updated description"
    assert play.difficulty == "Hard"
    assert play.personnel_required == "Guards"
    assert play.tags == "motion,press"
    assert play.court_type == "full"
    assert PlaySequence.query.filter_by(play_id=play_id).count() == 0


def test_save_canvas_without_frames_key_keeps_sequences(
    auth_client, db_session
):
    play_id = _create_play_with_frame(auth_client)

    resp = auth_client.post("/api/v1/plays/api/save-canvas", json={
        "play_id": play_id,
        "metadata": {"name": "Canvas Preserve Play", "difficulty": "Easy"},
        "canvas_json": {"objects": []},
    })
    assert resp.status_code == 200, resp.data[:500]

    db_session.expire_all()
    play = Play.query.get(play_id)
    assert play.difficulty == "Easy"
    assert play.personnel_required == "Guards"
    assert play.description == "Keep this description"
    assert play.play_type == "Defense"
    assert play.court_type == "full"
    assert PlaySequence.query.filter_by(play_id=play_id).count() == 1


def test_save_canvas_new_play_defaults(auth_client, db_session):
    resp = auth_client.post("/api/v1/plays/api/save-canvas", json={
        "metadata": {"name": "Minimal New Play"},
        "canvas_json": {"objects": []},
    })
    assert resp.status_code == 200, resp.data[:500]
    play_id = json.loads(resp.data)["play_id"]
    db_session.expire_all()
    play = Play.query.get(play_id)
    assert play.play_type == "Offense"
    assert play.court_type == "half"
    assert play.difficulty == "Medium"
    assert play.description is None
    assert play.personnel_required is None
    assert play.tags is None
