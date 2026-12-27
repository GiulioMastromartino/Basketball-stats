"""Regression tests for FB-05: POST /plays/clear-all must null out every
``play_id`` reference before bulk-deleting the team's plays.

Bulk SQLAlchemy deletes bypass ORM relationship nullification, leaving
ShotEvent / GameEvent / Possession / TrainingSegment /
TrainingSegmentTemplate rows pointing at deleted plays. On PostgreSQL the
FK constraint rejects the delete; on SQLite the dangling ids survive.
"""
from sqlalchemy import text

from core.models import (
    Game,
    GameEvent,
    Play,
    PlaySequence,
    Possession,
    ShotEvent,
    Team,
    TrainingSegment,
    TrainingSegmentTemplate,
    TrainingSession,
    db,
)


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


def _make_referencing_rows(db_session, team_id, play_id, suffix=""):
    """Create one row in each table that references plays(id)."""
    game = Game(
        date="17-02-2024", opponent=f"Opponent{suffix}",
        team_score=75, opponent_score=68, result="W",
        game_type="Season", sort_date="2024-02-17",
        source="MANUAL", team_id=team_id,
    )
    db_session.add(game)
    db_session.flush()

    event = GameEvent(
        game_id=game.id, event_type="shot", timestamp=1000,
        play_id=play_id,
    )
    db_session.add(event)
    db_session.flush()

    shot = ShotEvent(
        game_id=game.id, player_name="John Doe", shot_type="2PT",
        result="made", points=2, quarter=1, play_id=play_id,
    )
    db_session.add(shot)

    possession = Possession(
        game_id=game.id, start_event_id=event.id,
        team_possession=True, quarter=1, points=2, play_id=play_id,
    )
    db_session.add(possession)

    session = TrainingSession(
        team_id=team_id, title=f"Practice{suffix}",
        session_date="2024-02-16",
    )
    db_session.add(session)
    db_session.flush()
    segment = TrainingSegment(
        session_id=session.id, position=0, title="Drill", play_id=play_id,
    )
    db_session.add(segment)

    template = TrainingSegmentTemplate(
        team_id=team_id, title=f"Template{suffix}", play_id=play_id,
    )
    db_session.add(template)

    db_session.commit()
    return {
        "game": game, "event": event, "shot": shot,
        "possession": possession, "segment": segment, "template": template,
    }


def _ids(rows):
    return {key: row.id for key, row in rows.items()}


def test_clear_all_nullifies_play_references(admin_client, db_session, default_team):
    play, seq = _make_play(db_session, default_team.id, "Play A")
    play_id, seq_id = play.id, seq.id
    rows = _make_referencing_rows(db_session, default_team.id, play_id)
    row_ids = _ids(rows)
    db_session.expire_all()

    resp = admin_client.post("/plays/clear-all", follow_redirects=False)
    assert resp.status_code == 302
    db_session.expire_all()

    assert Play.query.get(play_id) is None
    assert PlaySequence.query.get(seq_id) is None

    assert ShotEvent.query.get(row_ids["shot"]).play_id is None
    assert GameEvent.query.get(row_ids["event"]).play_id is None
    assert Possession.query.get(row_ids["possession"]).play_id is None
    assert TrainingSegment.query.get(row_ids["segment"]).play_id is None
    assert TrainingSegmentTemplate.query.get(row_ids["template"]).play_id is None


def test_clear_all_succeeds_with_sqlite_fk_enforcement(
    admin_client, db_session, default_team
):
    """With PRAGMA foreign_keys=ON (matching PostgreSQL FK checks), clear-all
    must not hit a FK violation and roll back; rows survive with NULL refs."""
    play, seq = _make_play(db_session, default_team.id, "FK Play")
    play_id, seq_id = play.id, seq.id
    rows = _make_referencing_rows(db_session, default_team.id, play_id)
    row_ids = _ids(rows)
    db_session.execute(text("PRAGMA foreign_keys=ON"))
    db_session.expire_all()

    resp = admin_client.post("/plays/clear-all", follow_redirects=True)
    assert resp.status_code == 200
    body = resp.data.decode("utf-8")
    assert "Error clearing plays" not in body
    assert "Deleted 1 plays." in body
    db_session.expire_all()

    assert Play.query.get(play_id) is None
    assert PlaySequence.query.get(seq_id) is None
    assert ShotEvent.query.get(row_ids["shot"]).play_id is None
    assert GameEvent.query.get(row_ids["event"]).play_id is None
    assert Possession.query.get(row_ids["possession"]).play_id is None
    assert TrainingSegment.query.get(row_ids["segment"]).play_id is None
    assert TrainingSegmentTemplate.query.get(row_ids["template"]).play_id is None


def test_clear_all_does_not_touch_other_team_plays_or_references(
    admin_client, db_session, default_org, default_team
):
    team_b = Team(name="Team B", organization_id=default_org.id, slug="team-b")
    db_session.add(team_b)
    db_session.commit()

    play_a, seq_a = _make_play(db_session, default_team.id, "Team A Play")
    rows_a = _make_referencing_rows(db_session, default_team.id, play_a.id, "A")
    ids_a = _ids(rows_a)
    play_a_id, seq_a_id = play_a.id, seq_a.id

    play_b, seq_b = _make_play(db_session, team_b.id, "Team B Play")
    rows_b = _make_referencing_rows(db_session, team_b.id, play_b.id, "B")
    ids_b = _ids(rows_b)
    play_b_id, seq_b_id = play_b.id, seq_b.id
    db_session.expire_all()

    resp = admin_client.post("/plays/clear-all", follow_redirects=False)
    assert resp.status_code == 302
    db_session.expire_all()

    # Team A: play removed, references nulled.
    assert Play.query.get(play_a_id) is None
    assert PlaySequence.query.get(seq_a_id) is None
    assert ShotEvent.query.get(ids_a["shot"]).play_id is None
    assert GameEvent.query.get(ids_a["event"]).play_id is None
    assert Possession.query.get(ids_a["possession"]).play_id is None
    assert TrainingSegment.query.get(ids_a["segment"]).play_id is None
    assert TrainingSegmentTemplate.query.get(ids_a["template"]).play_id is None

    # Team B: play and every reference untouched.
    assert Play.query.get(play_b_id) is not None
    assert PlaySequence.query.get(seq_b_id) is not None
    assert ShotEvent.query.get(ids_b["shot"]).play_id == play_b_id
    assert GameEvent.query.get(ids_b["event"]).play_id == play_b_id
    assert Possession.query.get(ids_b["possession"]).play_id == play_b_id
    assert TrainingSegment.query.get(ids_b["segment"]).play_id == play_b_id
    assert TrainingSegmentTemplate.query.get(ids_b["template"]).play_id == play_b_id


def test_delete_single_play_works_with_references(admin_client, db_session, default_team):
    """The single-play delete route uses the ORM and must keep nulling refs."""
    play, seq = _make_play(db_session, default_team.id, "Single Play")
    play_id, seq_id = play.id, seq.id
    rows = _make_referencing_rows(db_session, default_team.id, play_id)
    row_ids = _ids(rows)
    db_session.expire_all()

    resp = admin_client.post(f"/plays/{play_id}/delete", follow_redirects=False)
    assert resp.status_code == 302
    db_session.expire_all()

    assert Play.query.get(play_id) is None
    assert PlaySequence.query.get(seq_id) is None
    assert ShotEvent.query.get(row_ids["shot"]).play_id is None
    assert GameEvent.query.get(row_ids["event"]).play_id is None
    assert Possession.query.get(row_ids["possession"]).play_id is None
