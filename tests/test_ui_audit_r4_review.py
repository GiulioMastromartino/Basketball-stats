"""Regression tests for the CodeRabbit review findings on fix/ui-ux-audit-r4."""

import io
import json
from pathlib import Path

import pytest

from core.models import (
    Game,
    GameEvent,
    Player,
    PlayerStat,
    ShotEvent,
    TrainingAttendance,
    TrainingSession,
)

REPO = Path(__file__).resolve().parents[1]


def _event_payload(game_id, **overrides):
    payload = {
        "game_id": game_id,
        "player_name": "John Doe",
        "team": "HOME",
        "number": 7,
        "period": 1,
        "clock": "09:30",
    }
    payload.update(overrides)
    return payload


@pytest.mark.integration
def test_explicit_client_event_undo_targets_named_event(auth_client, sample_game):
    first = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id, event_type="ASSIST", client_event_id="v2-review-a"
        ),
    )
    second = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id, event_type="STEAL", client_event_id="v2-review-b"
        ),
    )
    assert first.status_code == 201
    assert second.status_code == 201
    first_id = first.get_json()["id"]
    second_id = second.get_json()["id"]

    # Explicit identity removes the named older event, not the newest one.
    resp = auth_client.post(
        "/api/live-v2/undo",
        json={"game_id": sample_game.id, "client_event_id": "v2-review-a"},
    )
    assert resp.status_code == 200
    assert resp.get_json()["undone_id"] == first_id
    remaining = [e.id for e in GameEvent.query.filter_by(game_id=sample_game.id).all()]
    assert remaining == [second_id]

    missing = auth_client.post(
        "/api/live-v2/undo",
        json={"game_id": sample_game.id, "client_event_id": "v2-review-missing"},
    )
    assert missing.status_code == 404


@pytest.mark.integration
def test_explicit_client_event_undo_removes_matching_shot(auth_client, sample_game):
    shot_a = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id,
            event_type="2PT MADE",
            client_event_id="v2-review-shot-a",
            x=250,
            y=100,
            zone="PAINT",
            points=2,
        ),
    )
    shot_b = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id,
            event_type="3PT MADE",
            client_event_id="v2-review-shot-b",
            x=100,
            y=300,
            zone="3PT",
            points=3,
        ),
    )
    assert shot_a.status_code == 201
    assert shot_b.status_code == 201
    assert ShotEvent.query.filter_by(game_id=sample_game.id).count() == 2

    resp = auth_client.post(
        "/api/live-v2/undo",
        json={"game_id": sample_game.id, "client_event_id": "v2-review-shot-a"},
    )
    assert resp.status_code == 200
    assert GameEvent.query.filter_by(game_id=sample_game.id).count() == 1
    shots = ShotEvent.query.filter_by(game_id=sample_game.id).all()
    assert len(shots) == 1
    assert shots[0].shot_type == "3pt"
    assert shots[0].result == "made"


@pytest.mark.integration
def test_explicit_undo_removes_linked_shot_among_identical_shots(
    auth_client, sample_game
):
    older = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id,
            event_type="2PT MADE",
            client_event_id="v2-review-identical-old",
            x=250,
            y=100,
            zone="PAINT",
            points=2,
        ),
    )
    newer = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id,
            event_type="2PT MADE",
            client_event_id="v2-review-identical-new",
            x=120,
            y=180,
            zone="MIDRANGE",
            points=2,
        ),
    )
    assert older.status_code == 201
    assert newer.status_code == 201
    older_event = GameEvent.query.get(older.get_json()["id"])
    newer_event = GameEvent.query.get(newer.get_json()["id"])
    assert older_event.detail != newer_event.detail
    assert '"shot_event_id"' in older_event.detail
    assert '"shot_event_id"' in newer_event.detail
    assert len(older_event.detail) <= 255

    resp = auth_client.post(
        "/api/live-v2/undo",
        json={
            "game_id": sample_game.id,
            "client_event_id": "v2-review-identical-old",
        },
    )
    assert resp.status_code == 200
    assert [e.id for e in GameEvent.query.filter_by(game_id=sample_game.id).all()] == [
        newer_event.id
    ]
    shots = ShotEvent.query.filter_by(game_id=sample_game.id).all()
    assert len(shots) == 1
    assert shots[0].x_loc == 120
    assert shots[0].y_loc == 180


@pytest.mark.integration
def test_detail_payload_stays_within_255_while_preserving_identity_and_link(
    auth_client, sample_game
):
    tricky_id = ('q"\\x' * 16)[:64]
    resp = auth_client.post(
        "/api/live-v2/events",
        json=_event_payload(
            sample_game.id,
            event_type="2PT MADE",
            client_event_id=tricky_id,
            team='t"\\' * 8,
            number='n"\\' * 8,
            x=250,
            y=100,
            zone="PAINT",
            points=2,
        ),
    )
    assert resp.status_code == 201
    event = GameEvent.query.get(resp.get_json()["id"])
    shot = ShotEvent.query.filter_by(game_id=sample_game.id).one()
    assert len(event.detail) <= 255
    detail = json.loads(event.detail)
    assert detail["client_event_id"] == tricky_id
    assert detail["shot_event_id"] == shot.id


@pytest.mark.integration
def test_explicit_legacy_undo_refuses_ambiguous_shot_match(auth_client, sample_game, db_session):
    # Two legacy shots with identical attributes; legacy event has no coords
    # and no stable shot_event_id link -> ambiguous.
    for x in (250, 120):
        db_session.add(
            ShotEvent(
                game_id=sample_game.id,
                player_name="John Doe",
                shot_type="2pt",
                result="made",
                points=2,
                x_loc=x,
                y_loc=100,
                zone="PAINT",
                quarter=1,
            )
        )
    legacy_event = GameEvent(
        game_id=sample_game.id,
        event_type="SHOT_2PT",
        player_name="John Doe",
        detail=json.dumps({"client_event_id": "legacy-ambiguous"}),
        shot_attempt="made",
        quarter=1,
        timestamp=1,
    )
    db_session.add(legacy_event)
    db_session.commit()

    resp = auth_client.post(
        "/api/live-v2/undo",
        json={"game_id": sample_game.id, "client_event_id": "legacy-ambiguous"},
    )
    assert resp.status_code == 409
    assert GameEvent.query.get(legacy_event.id) is not None
    assert ShotEvent.query.filter_by(game_id=sample_game.id).count() == 2


@pytest.mark.integration
def test_explicit_legacy_undo_deletes_unique_matching_shot(
    auth_client, sample_game, db_session
):
    older = ShotEvent(
        game_id=sample_game.id,
        player_name="John Doe",
        shot_type="2pt",
        result="made",
        points=2,
        x_loc=250,
        y_loc=100,
        zone="PAINT",
        quarter=1,
    )
    newer = ShotEvent(
        game_id=sample_game.id,
        player_name="John Doe",
        shot_type="2pt",
        result="made",
        points=2,
        x_loc=120,
        y_loc=180,
        zone="MIDRANGE",
        quarter=1,
    )
    legacy_event = GameEvent(
        game_id=sample_game.id,
        event_type="SHOT_2PT",
        player_name="John Doe",
        detail=json.dumps({"client_event_id": "legacy-unique"}),
        shot_attempt="made",
        quarter=1,
        x_loc=250,
        y_loc=100,
        zone="PAINT",
        timestamp=1,
    )
    db_session.add_all([older, newer, legacy_event])
    db_session.commit()

    resp = auth_client.post(
        "/api/live-v2/undo",
        json={"game_id": sample_game.id, "client_event_id": "legacy-unique"},
    )
    assert resp.status_code == 200
    assert GameEvent.query.get(legacy_event.id) is None
    remaining = ShotEvent.query.filter_by(game_id=sample_game.id).all()
    assert len(remaining) == 1
    assert remaining[0].x_loc == 120
    assert remaining[0].y_loc == 180


def test_live_v2_js_uses_explicit_event_identity_and_reconciles_inflight_undo():
    js = (REPO / "web/static/js/live_game_v2.js").read_text(encoding="utf-8")
    assert "function requestUndo(entry)" in js
    assert "payload.client_event_id = entry.clientEventId" in js

    post_body = js[
        js.index("function postEntry(entry)") : js.index("function flushPending()")
    ]
    assert "if (entry.undone)" in post_body
    assert "requestUndo(entry)" in post_body

    undo_body = js[
        js.index("function undoLast()") : js.index("function findPlayerByNameNum(entry)")
    ]
    assert "requestUndo(entry)" in undo_body
    assert "JSON.stringify({ game_id: gameId })" not in undo_body


def test_play_builder_example_guards_loading_and_whole_timeline():
    html = (REPO / "web/templates/plays/create.html").read_text(encoding="utf-8")
    assert "function frameHasContent(frame)" in html
    assert "function timelineHasContent()" in html
    example_body = html[html.index("function loadBuilderExample()") :]
    assert "app.isPlayLoaded === false" in example_body
    assert "Loading play" in example_body
    assert "existing.length || timelineHasContent()" in example_body
    assert "resets the timeline to a single frame" in example_body


def test_play_builder_tutorial_blocks_canvas_shortcuts_while_open():
    app_js = (REPO / "web/static/js/playbuilder/app.js").read_text(encoding="utf-8")
    assert "isTutorialOpen()" in app_js
    assert "builderTutorialModal" in app_js
    assert app_js.count("if (this.isTutorialOpen()) return;") >= 2


@pytest.mark.integration
def test_training_import_does_not_select_inactive_roster_players(
    auth_client, db_session, default_team
):
    inactive = Player(
        name="Inactive Player", team_id=default_team.id, active=False
    )
    db_session.add(inactive)
    db_session.commit()
    payload = {
        "kind": "training_session",
        "session": {
            "title": "Inactive Import",
            "session_date": "2026-10-02",
            "start_time": None,
            "location": None,
            "focus": None,
            "notes": None,
            "post_notes": None,
            "attendance": [{"player": "Inactive Player", "status": "present"}],
            "segments": [],
        },
    }
    resp = auth_client.post(
        "/trainings/import",
        data={
            "session_file": (
                io.BytesIO(json.dumps(payload).encode("utf-8")),
                "training.json",
            )
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert resp.status_code == 200
    assert b"imported (0 segments, 0 attendance)" in resp.data
    assert b"Players not found: Inactive Player" in resp.data
    imported = TrainingSession.query.filter_by(title="Inactive Import").one()
    assert TrainingAttendance.query.filter_by(session_id=imported.id).count() == 0


@pytest.mark.integration
def test_training_seed_ignores_opponent_shot_event_names(
    auth_client, db_session, default_team
):
    game = Game(
        team_id=default_team.id,
        date="2026-09-20",
        opponent="Rivals",
        team_score=80,
        opponent_score=70,
        result="W",
        game_type="Season",
        sort_date="2026-09-20",
    )
    db_session.add(game)
    db_session.flush()
    db_session.add(
        PlayerStat(game_id=game.id, player_name="Home Player", points=10)
    )
    db_session.add(
        ShotEvent(
            game_id=game.id,
            player_name="Opponent",
            shot_type="2pt",
            result="made",
            points=2,
            quarter=1,
        )
    )
    ts = TrainingSession(
        team_id=default_team.id, title="Opponent Check", session_date="2026-10-01"
    )
    db_session.add(ts)
    db_session.commit()

    resp = auth_client.post(
        f"/trainings/{ts.id}/attendance/seed", follow_redirects=True
    )
    assert resp.status_code == 200
    roster_names = sorted(
        p.name for p in Player.query.filter_by(team_id=default_team.id).all()
    )
    assert roster_names == ["Home Player"]
    atts = TrainingAttendance.query.filter_by(session_id=ts.id).all()
    assert len(atts) == 1
    assert atts[0].player.name == "Home Player"


@pytest.mark.integration
def test_training_empty_roster_shows_admin_link_for_gm(
    admin_client, db_session, default_team
):
    ts = TrainingSession(
        team_id=default_team.id, title="GM Perm", session_date="2026-10-01"
    )
    db_session.add(ts)
    db_session.commit()
    resp = admin_client.get(f"/trainings/{ts.id}")
    assert resp.status_code == 200
    assert b"/admin/players" in resp.data


@pytest.mark.integration
def test_training_empty_roster_asks_gm_but_hides_link_for_non_gm(
    auth_client, db_session, default_team
):
    ts = TrainingSession(
        team_id=default_team.id, title="Coach Perm", session_date="2026-10-01"
    )
    db_session.add(ts)
    db_session.commit()
    resp = auth_client.get(f"/trainings/{ts.id}")
    assert resp.status_code == 200
    assert b"/admin/players" not in resp.data
    assert b"Ask a GM" in resp.data
