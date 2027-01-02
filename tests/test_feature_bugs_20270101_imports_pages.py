"""Regression tests for feature bug batch 20270101 (imports/pages).

FB-01: parse_game_pdf must preserve blank table cells so canonical 20-col
       rows and optional 21-col (+/-) rows stay aligned.
FB-02: every direct import path must auto-assign a season_id using
       resolve_season_id(team_id, None, sort_date).
FB-03: legacy CSV upload must parse the filename from the original basename
       (spaces/accents preserved) and only sanitize the on-disk temp path.
FB-04: /team-detail with a valid filter that matches no games must not 500.
"""
import base64
import io
import json

from core.models import Game, PlayerStat, Season
from core.services.season_service import create_season
import cli_import

HEADER = ("Name,MIN,PTS,FGM,FGA,FG%,3PM,3PA,3P%,FTM,FTA,FT%,"
          "OREB,DREB,REB,AST,TOV,STL,BLK,PF")
ROW1 = ("John Doe,24:30,18,7,14,50.0,2,5,40.0,2,3,66.7,"
        "1,4,5,3,2,1,2,3")
ROW2 = ("Jane Smith,28:15,22,9,16,56.2,3,7,42.9,1,2,50.0,"
        "2,5,7,4,3,1,0,2")
TOTAL = ("Total,52:45,40,16,30,53.3,5,12,41.7,3,5,60.0,"
         "3,9,12,7,5,2,2,5")
VALID_CSV = "\n".join([HEADER, ROW1, ROW2, TOTAL]) + "\n"
CSV_FILENAME = "Lakers_95-88_15-03-2025_S.csv"

PDF_HEADER = ["Name", "MIN", "PTS", "FGM", "FGA", "FG%", "3PM", "3PA",
              "3P%", "FTM", "FTA", "FT%", "OREB", "DREB", "REB", "AST",
              "TOV", "STL", "BLK", "PF"]
PDF_ROW1 = ["John Doe", "24:30", "18", "7", "14", "50.0", "2", "5",
            "40.0", "2", "3", "66.7", "1", "4", "5", "3", "2", "1",
            "2", "3"]
PDF_ROW2 = ["Jane Smith", "28:15", "22", "9", "16", "56.2", "3", "7",
            "42.9", "1", "2", "50.0", "2", "5", "7", "4", "3", "1",
            "0", "2"]


def _make_box_pdf(path, header=PDF_HEADER, rows=(PDF_ROW1, PDF_ROW2),
                  opponent="Lakers", date="15/03", year="2025",
                  score="win [95 - 88]"):
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import letter
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.platypus import (Paragraph, SimpleDocTemplate, Spacer,
                                    Table, TableStyle)

    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(str(path), pagesize=letter)
    table = Table([header] + [list(r) for r in rows], repeatRows=1)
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


def _pdf_bytes(tmp_path, **kwargs):
    path = tmp_path / "game.pdf"
    _make_box_pdf(path, **kwargs)
    return path.read_bytes()


def _b64_payload(raw, filename="game.pdf", **extra):
    payload = {
        "filename": filename,
        "pdf_base64": base64.b64encode(raw).decode("ascii"),
        "column_mapping": {},
        "date_override": "",
    }
    payload.update(extra)
    return payload


def _legacy_csv_upload(client, filename=CSV_FILENAME, csv_text=VALID_CSV):
    return client.post(
        "/upload-game",
        data={
            "import_type": "csv",
            "csv_file": (io.BytesIO(csv_text.encode("utf-8")), filename),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )


def _flashes(client):
    with client.session_transaction() as sess:
        return [(c, m) for c, m in sess.get("_flashes", [])]


# ---------------------------------------------------------------------------
# FB-01 — PDF table parsing preserves blank cells / column alignment
# ---------------------------------------------------------------------------

def test_fb01_blank_fg_percent_row_is_kept(tmp_path):
    from core.parser import parse_game_pdf

    row1 = ["" if c == "50.0" else c for c in PDF_ROW1]
    pdf_path = tmp_path / "blank_fg.pdf"
    _make_box_pdf(pdf_path, rows=(row1, PDF_ROW2))

    parsed = parse_game_pdf(str(pdf_path))
    names = [p["name"] for p in parsed["players"]]
    assert names == ["John Doe", "Jane Smith"], names

    john = parsed["players"][0]
    assert john["points"] == 18
    assert john["fg_percent"] == 0.0
    # Later columns must remain aligned after the blank cell.
    assert john["tpm"] == 2
    assert john["tpa"] == 5
    assert john["tp_percent"] == 40.0
    assert john["ft_percent"] == 66.7
    assert john["reb"] == 5
    assert john["ast"] == 3
    assert john["pf"] == 3


def test_fb01_21_col_row_with_blank_cell_stays_aligned(tmp_path):
    from core.parser import parse_game_pdf

    header = PDF_HEADER + ["+/-"]
    row1 = ["" if c == "50.0" else c for c in PDF_ROW1] + ["+7"]
    row2 = list(PDF_ROW2) + ["-3"]
    pdf_path = tmp_path / "blank_plusminus.pdf"
    _make_box_pdf(pdf_path, header=header, rows=(row1, row2))

    parsed = parse_game_pdf(str(pdf_path))
    assert [p["name"] for p in parsed["players"]] == ["John Doe",
                                                      "Jane Smith"]
    john = parsed["players"][0]
    assert john["fg_percent"] == 0.0
    # Stats after the blank cell must stay in their own columns.
    assert john["tpm"] == 2
    assert john["tpa"] == 5
    assert john["tp_percent"] == 40.0
    assert john["ftm"] == 2
    assert john["ft_percent"] == 66.7
    assert john["oreb"] == 1
    assert john["pf"] == 3
    assert john["plus_minus"] == 7

    jane = parsed["players"][1]
    assert jane["fg_percent"] == 56.2
    assert jane["pf"] == 2
    assert jane["plus_minus"] == -3


def test_fb01_numeric_pdf_table_cells_are_preserved(monkeypatch):
    """Numeric extractor cells (e.g. float 18.0) must not be stringified and
    parsed as 0."""
    from core import parser as parser_module

    class FakePage:
        def extract_text(self):
            return "15/03 - Lakers\nwin [95 - 88]\n2025"

        def extract_table(self):
            return [
                PDF_HEADER,
                [
                    "John Doe", "24:30", 18.0, 7, 14, 50.0, 2, 5, 40.0,
                    2, 3, 66.7, 1, 4, 5.0, 3.0, 2.0, 1.0, 2.0, 3.0,
                ],
            ]

    class FakePdf:
        pages = [FakePage()]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

    monkeypatch.setattr(parser_module.pdfplumber, "open", lambda path: FakePdf())

    parsed = parser_module.parse_game_pdf("ignored.pdf")
    player = parsed["players"][0]
    assert player["name"] == "John Doe"
    assert player["points"] == 18
    assert player["fga"] == 14
    assert player["fg_percent"] == 50.0
    assert player["reb"] == 5
    assert player["ast"] == 3
    assert player["pf"] == 3


# ---------------------------------------------------------------------------
# FB-02 — direct import paths assign season_id
# ---------------------------------------------------------------------------

def _active_covering_season(team_id):
    return create_season(team_id, "2024/25", "2024-08-01", "2025-07-31",
                         set_active=True)


def test_fb02_wizard_csv_commit_sets_season(auth_client, db_session,
                                            default_team):
    season = _active_covering_season(default_team.id)
    resp = auth_client.post("/upload-game/commit", json={
        "content": VALID_CSV,
        "filename": CSV_FILENAME,
        "column_mapping": {},
        "date_override": "",
    })
    assert resp.status_code == 201, resp.data
    game = Game.query.get(json.loads(resp.data)["game_id"])
    assert game.season_id == season.id


def test_fb02_api_csv_import_sets_season(auth_client, db_session,
                                         default_team):
    season = _active_covering_season(default_team.id)
    resp = auth_client.post(
        "/api/v1/import",
        data={"import_type": "csv",
              "file": (io.BytesIO(VALID_CSV.encode("utf-8")), CSV_FILENAME)},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.data
    assert json.loads(resp.data)["success_count"] == 1
    game = Game.query.filter_by(opponent="Lakers").one()
    assert game.season_id == season.id


def test_fb02_legacy_csv_upload_sets_season(auth_client, db_session,
                                            default_team):
    season = _active_covering_season(default_team.id)
    resp = _legacy_csv_upload(auth_client)
    assert resp.status_code == 200
    game = Game.query.filter_by(opponent="Lakers").one()
    assert game.season_id == season.id


def test_fb02_wizard_pdf_commit_sets_season(auth_client, db_session,
                                            default_team, tmp_path):
    season = _active_covering_season(default_team.id)
    raw = _pdf_bytes(tmp_path)
    resp = auth_client.post("/upload-game/commit-pdf",
                            json=_b64_payload(raw))
    assert resp.status_code == 201, resp.data
    game = Game.query.get(json.loads(resp.data)["game_id"])
    assert game.season_id == season.id


def test_fb02_legacy_pdf_upload_sets_season(auth_client, db_session,
                                            default_team, tmp_path):
    season = _active_covering_season(default_team.id)
    raw = _pdf_bytes(tmp_path)
    resp = auth_client.post(
        "/upload-game",
        data={"import_type": "pdf",
              "pdf_file": (io.BytesIO(raw), "game.pdf")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    game = Game.query.filter_by(opponent="Lakers").one()
    assert game.season_id == season.id


def test_fb02_api_pdf_import_sets_season(auth_client, db_session,
                                         default_team, tmp_path):
    season = _active_covering_season(default_team.id)
    raw = _pdf_bytes(tmp_path)
    resp = auth_client.post(
        "/api/v1/import",
        data={"import_type": "pdf",
              "file": (io.BytesIO(raw), "game.pdf")},
        content_type="multipart/form-data",
    )
    assert resp.status_code == 200, resp.data
    assert json.loads(resp.data)["success_count"] == 1, resp.data
    game = Game.query.filter_by(opponent="Lakers").one()
    assert game.season_id == season.id


def test_fb02_cli_import_sets_season(app, db_session, default_team,
                                     tmp_path):
    season = _active_covering_season(default_team.id)
    (tmp_path / CSV_FILENAME).write_text(VALID_CSV, encoding="utf-8")
    result = cli_import.import_all_csvs(
        app=app, games_dir=str(tmp_path), team_id=default_team.id
    )
    assert result["imported"] == 1, result
    game = Game.query.filter_by(opponent="Lakers").one()
    assert game.season_id == season.id


# ---------------------------------------------------------------------------
# FB-03 — legacy CSV filename parsed from original basename
# ---------------------------------------------------------------------------

def test_fb03_opponent_with_spaces_imported(auth_client, db_session):
    resp = _legacy_csv_upload(
        auth_client, filename="Basket Town_75-60_15-03-2025_S.csv"
    )
    assert resp.status_code == 200
    game = Game.query.filter_by(opponent="Basket Town").first()
    assert game is not None, (
        [m for _, m in _flashes(auth_client)]
    )
    assert game.sort_date == "2025-03-15"
    assert game.team_score == 75
    assert game.opponent_score == 60
    assert PlayerStat.query.filter_by(game_id=game.id).count() == 2


def test_fb03_accented_opponent_preserved(auth_client, db_session):
    resp = _legacy_csv_upload(
        auth_client, filename="Città_75-60_15-03-2025_S.csv"
    )
    assert resp.status_code == 200
    game = Game.query.filter_by(sort_date="2025-03-15").first()
    assert game is not None
    assert game.opponent == "Città"


def test_fb03_path_traversal_filename_still_safe(auth_client, app,
                                                 db_session, tmp_path):
    resp = _legacy_csv_upload(
        auth_client, filename="../../Basket Town_75-60_15-03-2025_S.csv"
    )
    assert resp.status_code == 200
    # Stored filename is basename and never escapes the temp upload folder.
    assert Game.query.filter_by(opponent="Basket Town").count() == 1
    upload_dir = app.config["UPLOAD_FOLDER"]
    assert not (tmp_path / "Basket Town_75-60_15-03-2025_S.csv").exists()
    leftovers = [f for f in __import__("os").listdir(upload_dir)
                 if "Basket" in f]
    assert leftovers == []


# ---------------------------------------------------------------------------
# FB-04 — team-detail empty filter must not 500
# ---------------------------------------------------------------------------

def test_fb04_team_detail_no_matching_games_redirects(auth_client,
                                                      db_session,
                                                      default_team):
    db_session.add(Game(
        team_id=default_team.id,
        date="15/03/2025",
        opponent="Season Opp",
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date="2025-03-15",
        source="MANUAL",
    ))
    db_session.commit()

    resp = auth_client.get("/team-detail?game_type=Friendly")
    assert resp.status_code in (200, 302)
    if resp.status_code == 302:
        location = resp.headers.get("Location", "")
        assert "/players" in location
        assert "game_type=Friendly" in location
        flashes = " ".join(m for _, m in _flashes(auth_client))
        assert flashes, "expected a friendly warning flash"

    followed = auth_client.get("/team-detail?game_type=Friendly",
                               follow_redirects=True)
    assert followed.status_code == 200


def test_fb04_team_detail_no_games_redirect_preserves_filters(
    auth_client, db_session, default_team
):
    db_session.add(Game(
        team_id=default_team.id,
        date="15/03/2025",
        opponent="Season Opp",
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date="2025-03-15",
        source="MANUAL",
    ))
    db_session.commit()

    resp = auth_client.get(
        "/team-detail?game_type=Friendly&season=ALL&exclude_player=John%20Doe"
    )
    assert resp.status_code == 302
    location = resp.headers.get("Location", "")
    assert "game_type=Friendly" in location
    assert "season=ALL" in location
    assert "exclude_player=John" in location


def test_fb04_team_detail_matching_games_still_renders(auth_client,
                                                       db_session,
                                                       default_team):
    game = Game(
        team_id=default_team.id,
        date="15/03/2025",
        opponent="Season Opp",
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date="2025-03-15",
        source="MANUAL",
    )
    db_session.add(game)
    db_session.flush()
    db_session.add(PlayerStat(
        game_id=game.id, player_name="John Doe", minutes="24:30",
        points=18, fgm=7, fga=14, reb=5, ast=3,
    ))
    db_session.commit()
    resp = auth_client.get("/team-detail?game_type=Season")
    assert resp.status_code == 200
    assert b"Team Total" in resp.data