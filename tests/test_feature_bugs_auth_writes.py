"""Regression tests for FB-06..FB-09: team-scoped play clearing and
read-only auditor enforcement on mutation endpoints.
"""
import io
import json

import pytest

from core.models import (
    Game,
    OrganizationMembership,
    Play,
    PlaySequence,
    PlayType,
    Player,
    Team,
    TeamAssignment,
    TrainingAttendance,
    TrainingSegment,
    TrainingSegmentTemplate,
    TrainingSession,
    User,
)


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


@pytest.fixture
def auditor_user(db_session, default_org, default_team):
    user = User(
        username="auditor_user", email="auditor@test.com",
        organization_id=default_org.id,
    )
    user.set_password("password")
    user.is_auditor = True
    db_session.add(user)
    db_session.flush()
    db_session.add(OrganizationMembership(
        user_id=user.id, organization_id=default_org.id, is_gm=False))
    db_session.add(TeamAssignment(
        user_id=user.id, team_id=default_team.id, is_coach=False))
    db_session.commit()
    return user


@pytest.fixture
def auditor_client(client, auditor_user, default_team):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(auditor_user.id)
        sess["_fresh"] = True
        sess["current_team_id"] = default_team.id
        sess["current_team_name"] = default_team.name
    return client


# ---------------------------------------------------------------------------
# FB-06 — POST /plays/clear-all must only clear the current team
# ---------------------------------------------------------------------------


def _make_play(db_session, team_id, name):
    play = Play(name=name, play_type="Offense", team_id=team_id)
    db_session.add(play)
    db_session.flush()
    seq = PlaySequence(
        play_id=play.id, sequence_number=1,
        element_data={"objects": []}, caption="Frame 1",
    )
    db_session.add(seq)
    db_session.commit()
    return play, seq


def test_clear_all_plays_only_deletes_current_team(admin_client, db_session, default_org, default_team):
    team_b = Team(name="Team B", organization_id=default_org.id, slug="team-b")
    db_session.add(team_b)
    db_session.commit()

    play_a, seq_a = _make_play(db_session, default_team.id, "Team A Play")
    play_b, seq_b = _make_play(db_session, team_b.id, "Team B Play")
    play_a_id, seq_a_id = play_a.id, seq_a.id
    play_b_id, seq_b_id = play_b.id, seq_b.id
    db_session.expire_all()

    resp = admin_client.post("/plays/clear-all", follow_redirects=False)
    assert resp.status_code == 302
    db_session.expire_all()

    assert Play.query.get(play_a_id) is None
    assert PlaySequence.query.get(seq_a_id) is None
    assert Play.query.get(play_b_id) is not None
    assert PlaySequence.query.get(seq_b_id) is not None
    assert PlaySequence.query.filter_by(play_id=play_b_id).count() == 1


# ---------------------------------------------------------------------------
# FB-07 — Auditor cannot mutate plays (form routes + save-canvas JSON API)
# ---------------------------------------------------------------------------


def test_auditor_cannot_add_edit_play_or_type(auditor_client, db_session, auditor_user, default_team):
    play_type = PlayType(name="Offense", team_id=default_team.id)
    db_session.add(play_type)
    play, _ = _make_play(db_session, default_team.id, "Existing Play")
    db_session.commit()
    initial_play_count = Play.query.count()
    initial_type_count = PlayType.query.count()

    resp = auditor_client.post("/plays/add", data={
        "name": "Auditor Play", "play_type": "Offense", "description": "nope",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    assert Play.query.count() == initial_play_count
    assert Play.query.filter_by(name="Auditor Play").first() is None

    resp = auditor_client.post(f"/plays/edit/{play.id}", data={
        "name": "Renamed By Auditor", "play_type": "Defense", "description": "nope",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    db_session.refresh(play)
    assert play.name == "Existing Play"
    assert play.play_type == "Offense"

    resp = auditor_client.post("/plays/types/add", data={
        "name": "Auditor Type",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    assert PlayType.query.count() == initial_type_count
    assert PlayType.query.filter_by(name="Auditor Type").first() is None


def test_auditor_cannot_save_canvas(auditor_client, db_session, default_team):
    play, seq = _make_play(db_session, default_team.id, "Canvas Play")
    existing_metadata = play.name

    # Attempt to create a brand-new play through the canvas API.
    create_payload = {
        "play_id": None,
        "metadata": {"name": "Auditor Canvas Play", "play_type": "Offense", "court_type": "half"},
        "canvas_json": {"objects": []},
        "diagram_svg": "<svg></svg>",
        "frames": [{"data": {"objects": []}, "caption": "Frame 1", "svg": "<svg>f</svg>"}],
    }
    resp = auditor_client.post(
        "/api/v1/plays/api/save-canvas", json=create_payload)
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "Auditors have read-only access"
    assert Play.query.filter_by(name="Auditor Canvas Play").first() is None

    # Attempt to overwrite an existing play and its frames.
    update_payload = {
        "play_id": play.id,
        "metadata": {"name": "Hijacked Play", "play_type": "Defense", "court_type": "full"},
        "canvas_json": {"objects": [{"x": 1}]},
        "diagram_svg": "<svg>hijack</svg>",
        "frames": [
            {"data": {"objects": []}, "caption": "A", "svg": "<svg>a</svg>"},
            {"data": {"objects": []}, "caption": "B"},
        ],
    }
    resp = auditor_client.post(
        "/api/v1/plays/api/save-canvas", json=update_payload)
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "Auditors have read-only access"
    db_session.refresh(play)
    assert play.name == existing_metadata
    assert play.play_type == "Offense"
    assert PlaySequence.query.filter_by(play_id=play.id).count() == 1
    db_session.refresh(seq)
    assert seq.caption == "Frame 1"


# ---------------------------------------------------------------------------
# FB-08 — Auditor cannot mutate training sessions/segments/templates/attendance
# ---------------------------------------------------------------------------


@pytest.fixture
def training_graph(db_session, default_team):
    ts = TrainingSession(
        team_id=default_team.id, title="Original Session",
        session_date="2026-09-22", location="Main gym",
    )
    db_session.add(ts)
    db_session.flush()
    seg1 = TrainingSegment(
        session_id=ts.id, position=1, title="Warmup", duration_min=10)
    seg2 = TrainingSegment(
        session_id=ts.id, position=2, title="Shooting", duration_min=20)
    player = Player(team_id=default_team.id, name="Auditor Test Player", active=True)
    db_session.add_all([seg1, seg2, player])
    db_session.flush()
    att = TrainingAttendance(
        session_id=ts.id, player_id=player.id, status="present")
    tpl = TrainingSegmentTemplate(
        team_id=default_team.id, title="Template Drill",
        duration_min=15, usage_count=2,
    )
    db_session.add_all([att, tpl])
    db_session.commit()
    return {
        "session": ts, "seg1": seg1, "seg2": seg2,
        "player": player, "attendance": att, "template": tpl,
    }


def test_auditor_cannot_read_training_but_cannot_mutate(
        auditor_client, db_session, training_graph, default_team):
    ts = training_graph["session"]
    seg1 = training_graph["seg1"]
    seg2 = training_graph["seg2"]
    player = training_graph["player"]
    att = training_graph["attendance"]
    tpl = training_graph["template"]

    # Read-only access still works.
    assert auditor_client.get("/trainings/").status_code == 200
    assert auditor_client.get(f"/trainings/{ts.id}").status_code == 200

    # create session
    resp = auditor_client.post("/trainings/new", data={
        "title": "Auditor Session", "session_date": "2026-10-01",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    assert TrainingSession.query.count() == 1
    assert TrainingSession.query.filter_by(title="Auditor Session").first() is None

    # edit session
    resp = auditor_client.post(f"/trainings/{ts.id}/edit", data={
        "title": "Hijacked", "session_date": "2026-12-31",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    db_session.refresh(ts)
    assert ts.title == "Original Session"
    assert ts.session_date == "2026-09-22"

    # add segment
    resp = auditor_client.post(f"/trainings/{ts.id}/segments/add", data={
        "title": "Auditor Segment", "duration_min": "5",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    assert TrainingSegment.query.filter_by(session_id=ts.id).count() == 2
    assert TrainingSegment.query.filter_by(title="Auditor Segment").first() is None

    # move segment (direction up on seg2 swaps positions; must not happen)
    resp = auditor_client.post(f"/trainings/segments/{seg2.id}/move", data={
        "direction": "up",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    db_session.refresh(seg1)
    db_session.refresh(seg2)
    assert (seg1.position, seg2.position) == (1, 2)

    # edit segment
    resp = auditor_client.post(f"/trainings/segments/{seg1.id}/edit", data={
        "title": "Hijacked Segment", "duration_min": "99",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    db_session.refresh(seg1)
    assert seg1.title == "Warmup"
    assert seg1.duration_min == 10

    # delete segment
    resp = auditor_client.post(f"/trainings/segments/{seg1.id}/delete",
                               follow_redirects=True)
    assert b"read-only" in resp.data
    assert TrainingSegment.query.get(seg1.id) is not None

    # create template
    resp = auditor_client.post(f"/trainings/{ts.id}/templates/create", data={
        "title": "Auditor Template", "duration_min": "12",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    assert TrainingSegmentTemplate.query.filter_by(title="Auditor Template").first() is None

    # delete template
    resp = auditor_client.post(f"/trainings/templates/{tpl.id}/delete",
                               follow_redirects=True)
    assert b"read-only" in resp.data
    assert TrainingSegmentTemplate.query.get(tpl.id) is not None

    # apply template
    resp = auditor_client.post(
        f"/trainings/{ts.id}/templates/{tpl.id}/apply", follow_redirects=True)
    assert b"read-only" in resp.data
    db_session.refresh(tpl)
    assert tpl.usage_count == 2
    assert TrainingSegment.query.filter_by(session_id=ts.id).count() == 2

    # seed attendance (player has no row yet)
    assert TrainingAttendance.query.filter_by(session_id=ts.id).count() == 1
    resp = auditor_client.post(f"/trainings/{ts.id}/attendance/seed",
                               follow_redirects=True)
    assert b"read-only" in resp.data
    assert TrainingAttendance.query.filter_by(session_id=ts.id).count() == 1

    # set attendance status
    resp = auditor_client.post(f"/trainings/attendance/{att.id}/status", data={
        "status": "absent",
    }, follow_redirects=True)
    assert b"read-only" in resp.data
    db_session.refresh(att)
    assert att.status == "present"

    # explicit Drive export POST is blocked before touching Drive.
    resp = auditor_client.post(f"/trainings/{ts.id}/pdf/drive",
                               follow_redirects=True)
    assert b"read-only" in resp.data
    assert player is not None


# ---------------------------------------------------------------------------
# FB-09 — Auditor cannot import games (legacy upload, wizard commits, API)
# ---------------------------------------------------------------------------


def test_auditor_cannot_import_via_legacy_upload(auditor_client, db_session, tmp_path):
    auditor_client.application.config["UPLOAD_FOLDER"] = str(tmp_path)
    resp = auditor_client.post(
        "/upload-game",
        data={
            "import_type": "csv",
            "csv_file": (io.BytesIO(VALID_CSV.encode("utf-8")), CSV_FILENAME),
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"read-only" in resp.data
    assert Game.query.count() == 0
    assert list(tmp_path.iterdir()) == []


def test_auditor_cannot_commit_wizard_imports(auditor_client, db_session):
    payload = {
        "content": VALID_CSV,
        "filename": CSV_FILENAME,
        "column_mapping": {},
        "date_override": "",
    }
    resp = auditor_client.post("/upload-game/commit", json=payload)
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "Auditors have read-only access"

    pdf_payload = {
        "content": "not a real pdf",
        "filename": "Lakers_95-88_15-03-2025_S.pdf",
        "column_mapping": {},
        "date_override": "",
    }
    resp = auditor_client.post("/upload-game/commit-pdf", json=pdf_payload)
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "Auditors have read-only access"
    assert Game.query.count() == 0


def test_auditor_cannot_import_via_api_v1(auditor_client, db_session):
    resp = auditor_client.post(
        "/api/v1/import",
        data={
            "import_type": "csv",
            "file": (io.BytesIO(VALID_CSV.encode("utf-8")), CSV_FILENAME),
        },
        content_type="multipart/form-data",
    )
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "Auditors have read-only access"
    assert Game.query.count() == 0
