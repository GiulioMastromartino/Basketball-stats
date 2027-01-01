"""Regression tests for FB-01, FB-02 and FB-07 (analytics API / live-v2)."""

import json

import pytest

from core.models import (
    Game,
    GameEvent,
    Lineup,
    LineupSegment,
    ShotEvent,
)


def _make_game(db_session, team_id, **kwargs):
    game = Game(
        team_id=team_id,
        opponent=kwargs.get("opponent", "Opp"),
        date=kwargs.get("date", "2026-01-01"),
        sort_date=kwargs.get("sort_date", "2026-01-01"),
        team_score=kwargs.get("team_score", 0),
        opponent_score=kwargs.get("opponent_score", 0),
        result=kwargs.get("result", "W"),
        game_type="Season",
    )
    db_session.add(game)
    db_session.commit()
    return game


def _make_lineup_window(db_session, team_id, start=100, end=900):
    game = _make_game(db_session, team_id)
    players = ["A", "B", "C", "D", "E"]
    lineup = Lineup(
        team_id=team_id,
        lineup_hash=f"hash-{game.id}",
        players=players,
    )
    db_session.add(lineup)
    db_session.flush()
    segment = LineupSegment(
        game_id=game.id,
        start_timestamp=start,
        end_timestamp=end,
        quarter=1,
        players=players,
        lineup_hash=lineup.lineup_hash,
        lineup_id=lineup.id,
        points_scored=2,
        points_allowed=2,
        possessions=1,
        duration_seconds=end - start,
    )
    db_session.add(segment)
    db_session.commit()
    return game, lineup


# ---------------------------------------------------------------------------
# FB-01: lineup card tolerates legacy / numeric / non-dict OPP_SCORE.detail
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "detail,expected_result,expected_points",
    [
        ('"2"', "made", 2),
        ("2", "made", 2),
        ("{'points': 2}", "made", 2),
        ('{"points": 3, "result": "missed", "shot_type": "3pt"}', "missed", 3),
        ("not-json{", "made", None),
        ("[1, 2, 3]", "made", None),
        ('"abc"', "made", None),
        # Unicode digit characters pass str.isdigit() but int() rejects them.
        ("\u0662", "made", None),
        ("'\u0662'", "made", None),
        ("'\u00b2'", "made", None),
        ('{"points": "\u0662"}', "made", None),
    ],
)
def test_lineup_card_legacy_opp_score_detail(
    admin_client,
    db_session,
    default_team,
    detail,
    expected_result,
    expected_points,
):
    game, lineup = _make_lineup_window(db_session, default_team.id)
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="OPP_SCORE",
            timestamp=500,
            quarter=1,
            detail=detail,
            x_loc=250.0,
            y_loc=100.0,
            zone="3PT",
        )
    )
    db_session.commit()

    resp = admin_client.get(f"/api/advanced/lineup/{lineup.id}")

    assert resp.status_code == 200
    data = resp.get_json()
    assert "opponent_shots" in data
    assert "player_shots" in data
    assert len(data["opponent_shots"]) == 1
    shot = data["opponent_shots"][0]
    assert shot["result"] == expected_result
    assert shot["points"] == expected_points
    assert shot["zone"] == "3PT"
    assert shot["quarter"] == 1


def test_lineup_card_opp_score_outside_window_ignored(
    admin_client, db_session, default_team
):
    game, lineup = _make_lineup_window(db_session, default_team.id)
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="OPP_SCORE",
            timestamp=1000,
            quarter=1,
            detail='"2"',
            x_loc=250.0,
            y_loc=100.0,
        )
    )
    db_session.commit()

    resp = admin_client.get(f"/api/advanced/lineup/{lineup.id}")
    assert resp.status_code == 200
    assert resp.get_json()["opponent_shots"] == []


# ---------------------------------------------------------------------------
# FB-02: rotation endpoint emits finite, strict-JSON timestamps
# ---------------------------------------------------------------------------


def _strict_json(payload_bytes):
    def _reject_constant(value):
        raise ValueError(f"invalid JSON constant: {value}")

    return json.loads(payload_bytes, parse_constant=_reject_constant)


def test_rotation_open_stint_closes_at_latest_game_event(
    admin_client, db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="SUB_IN",
            player_name="A",
            quarter=1,
            timestamp=1000,
            time_remaining="10:00",
        )
    )
    # Non-substitution event later than every SUB event proves the close
    # timestamp spans all GameEvent rows for the game.
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="TURNOVER",
            player_name="A",
            quarter=3,
            timestamp=5000,
            time_remaining="05:00",
        )
    )
    db_session.commit()

    resp = admin_client.get(f"/api/advanced/rotation/{game.id}")

    assert resp.status_code == 200
    assert b"Infinity" not in resp.data
    assert b"NaN" not in resp.data
    data = _strict_json(resp.data)
    assert data["game_id"] == game.id

    stint = data["player_stints"]["A"][0]
    assert stint["start_timestamp"] == 1000
    assert stint["start_quarter"] == 1
    assert stint["end_timestamp"] == 5000
    assert stint["end_quarter"] == 3

    assert data["rotation_data"] == [
        {"player": "A", "start": 1000, "end": 5000, "quarter": 1}
    ]


def test_rotation_sub_in_only_closes_at_start_timestamp(
    admin_client, db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    db_session.add(
        GameEvent(
            game_id=game.id,
            event_type="SUB_IN",
            player_name="A",
            quarter=1,
            timestamp=1000,
            time_remaining="10:00",
        )
    )
    db_session.commit()

    resp = admin_client.get(f"/api/advanced/rotation/{game.id}")

    assert resp.status_code == 200
    data = _strict_json(resp.data)
    stint = data["player_stints"]["A"][0]
    assert stint["start_timestamp"] == 1000
    assert stint["end_timestamp"] == 1000
    assert stint["end_timestamp"] >= stint["start_timestamp"]
    assert stint["end_quarter"] == 1
    assert data["rotation_data"] == [
        {"player": "A", "start": 1000, "end": 1000, "quarter": 1}
    ]


def test_rotation_preserves_closed_stints_and_shape(
    admin_client, db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    db_session.add_all(
        [
            GameEvent(
                game_id=game.id,
                event_type="SUB_IN",
                player_name="A",
                quarter=1,
                timestamp=1000,
            ),
            GameEvent(
                game_id=game.id,
                event_type="SUB_OUT",
                player_name="A",
                quarter=2,
                timestamp=2000,
            ),
            GameEvent(
                game_id=game.id,
                event_type="SUB_IN",
                player_name="A",
                quarter=2,
                timestamp=3000,
            ),
            GameEvent(
                game_id=game.id,
                event_type="SUB_IN",
                player_name="B",
                quarter=2,
                timestamp=3500,
            ),
        ]
    )
    db_session.commit()

    resp = admin_client.get(f"/api/advanced/rotation/{game.id}")

    assert resp.status_code == 200
    data = _strict_json(resp.data)
    assert set(data.keys()) == {"game_id", "player_stints", "rotation_data"}
    a_stints = data["player_stints"]["A"]
    assert len(a_stints) == 2
    assert a_stints[0]["end_timestamp"] == 2000
    assert a_stints[0]["end_quarter"] == 2
    assert a_stints[1]["end_timestamp"] == 3500
    assert a_stints[1]["end_quarter"] == 2
    for row in data["rotation_data"]:
        assert set(row.keys()) == {"player", "start", "end", "quarter"}


# ---------------------------------------------------------------------------
# FB-07: live-v2 per-event idempotency across >50 newer events
# ---------------------------------------------------------------------------


def test_live_v2_duplicate_detected_after_51_newer_events(
    admin_client, db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    payload = {
        "game_id": game.id,
        "event_type": "TIMEOUT",
        "client_event_id": "dup-old",
    }
    first = admin_client.post("/api/live-v2/events", json=payload)
    assert first.status_code == 201
    first_data = first.get_json()
    original_id = first_data["id"]
    original_ts = first_data["server_timestamp"]

    for i in range(51):
        filler = admin_client.post(
            "/api/live-v2/events",
            json={
                "game_id": game.id,
                "event_type": "TIMEOUT",
                "client_event_id": f"filler-{i}",
            },
        )
        assert filler.status_code == 201

    count_before = GameEvent.query.filter_by(game_id=game.id).count()
    retry = admin_client.post("/api/live-v2/events", json=payload)

    assert retry.status_code == 200
    retry_data = retry.get_json()
    assert retry_data == {
        "id": original_id,
        "server_timestamp": original_ts,
        "duplicate": True,
    }
    assert GameEvent.query.filter_by(game_id=game.id).count() == count_before


def test_live_v2_shot_duplicate_does_not_duplicate_shot_event(
    admin_client, db_session, default_team
):
    game = _make_game(db_session, default_team.id)
    payload = {
        "game_id": game.id,
        "event_type": "SHOT_2PT",
        "player_name": "John Doe",
        "team": "HOME",
        "period": 1,
        "clock": "09:30",
        "points": 2,
        "shot_attempt": "made",
        "client_event_id": "shot-dup-old",
    }
    first = admin_client.post("/api/live-v2/events", json=payload)
    assert first.status_code == 201
    original_id = first.get_json()["id"]

    for i in range(51):
        filler = admin_client.post(
            "/api/live-v2/events",
            json={
                "game_id": game.id,
                "event_type": "TIMEOUT",
                "client_event_id": f"shot-filler-{i}",
            },
        )
        assert filler.status_code == 201

    event_count = GameEvent.query.filter_by(game_id=game.id).count()
    shot_count = ShotEvent.query.filter_by(game_id=game.id).count()
    retry = admin_client.post("/api/live-v2/events", json=payload)

    assert retry.status_code == 200
    assert retry.get_json()["duplicate"] is True
    assert retry.get_json()["id"] == original_id
    assert GameEvent.query.filter_by(game_id=game.id).count() == event_count
    assert ShotEvent.query.filter_by(game_id=game.id).count() == shot_count == 1


def test_live_v2_recent_retry_still_duplicate(admin_client, db_session, default_team):
    game = _make_game(db_session, default_team.id)
    payload = {
        "game_id": game.id,
        "event_type": "TIMEOUT",
        "client_event_id": "dup-recent",
    }
    first = admin_client.post("/api/live-v2/events", json=payload)
    assert first.status_code == 201
    retry = admin_client.post("/api/live-v2/events", json=payload)
    assert retry.status_code == 200
    assert retry.get_json() == {
        "id": first.get_json()["id"],
        "server_timestamp": first.get_json()["server_timestamp"],
        "duplicate": True,
    }
    assert GameEvent.query.filter_by(game_id=game.id).count() == 1
