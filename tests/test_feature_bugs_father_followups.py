"""Father-gate follow-up guards and Playoff filter consistency."""

import pytest
from flask import g

from core import external_store as store
from core.models import (
    Game,
    GameEvent,
    Lineup,
    OrganizationMembership,
    PlayerStat,
    ShotEvent,
    TeamAssignment,
    TrackedChampionship,
    User,
)

CHAMP_KEYS = {
    "provider": "playbasket_html",
    "comitato": "RLO",
    "campionato": "DR4",
    "fase": "1",
    "girone": "M",
    "season": "2025/2026",
}

TRACKED_KEYS = {
    "provider": "playbasket_html",
    "comitato_codice": "RLO",
    "province_codice": "MI",
    "codice_campionato": "DR4",
    "codice_fase": "1",
    "codice_girone": "M",
    "season_label": "2025/2026",
}


def _user(db_session, org, team, username, *, gm=False, coach=False,
          team_gm=False, auditor=False):
    user = User(
        username=username,
        email=f"{username}@test.com",
        organization_id=org.id,
        is_auditor=auditor,
    )
    user.set_password("password123")
    db_session.add(user)
    db_session.flush()
    db_session.add(OrganizationMembership(
        user_id=user.id, organization_id=org.id, is_gm=gm))
    db_session.add(TeamAssignment(
        user_id=user.id, team_id=team.id, is_coach=coach,
        is_team_gm=team_gm))
    db_session.commit()
    return user


def _login(client, user, team):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True
        sess["current_team_id"] = team.id
        sess["current_team_name"] = team.name
    g.pop("_login_user", None)


def _game(db_session, team, opponent, game_type="Season"):
    game = Game(
        team_id=team.id,
        date="17-02-2024",
        opponent=opponent,
        team_score=80,
        opponent_score=70,
        result="W",
        game_type=game_type,
        sort_date="2024-02-17",
        source="MANUAL",
    )
    db_session.add(game)
    db_session.commit()
    return game


def test_live_v2_auditor_cannot_post_or_undo(
        client, db_session, default_org, default_team):
    game = _game(db_session, default_team, "Live Opp")
    auditor = _user(db_session, default_org, default_team, "live_auditor",
                    auditor=True)
    _login(client, auditor, default_team)

    payload = {
        "game_id": game.id,
        "event_type": "2PT MADE",
        "player_name": "John Doe",
        "team": "HOME",
        "period": 1,
        "clock": "09:30",
        "points": 2,
        "client_event_id": "aud-1",
    }
    resp = client.post("/api/live-v2/events", json=payload)
    assert resp.status_code == 403
    assert GameEvent.query.filter_by(game_id=game.id).count() == 0
    assert ShotEvent.query.filter_by(game_id=game.id).count() == 0

    event = GameEvent(
        game_id=game.id, event_type="SHOT_2PT", player_name="John Doe",
        shot_attempt="made", quarter=1, time_remaining="9:30", timestamp=123,
    )
    db_session.add(event)
    db_session.commit()
    resp = client.post("/api/live-v2/undo", json={"game_id": game.id})
    assert resp.status_code == 403
    assert GameEvent.query.get(event.id) is not None


def test_lineup_rename_auditor_denied(
        client, db_session, default_org, default_team):
    lineup = Lineup(
        team_id=default_team.id,
        lineup_hash="a" * 64,
        players=["A", "B", "C", "D", "E"],
        display_name="Before",
    )
    db_session.add(lineup)
    db_session.commit()
    auditor = _user(db_session, default_org, default_team, "lineup_auditor",
                    auditor=True)
    _login(client, auditor, default_team)

    resp = client.put(
        f"/api/advanced/lineup/{lineup.id}",
        json={"display_name": "After"},
    )
    assert resp.status_code == 403
    db_session.expire_all()
    assert Lineup.query.get(lineup.id).display_name == "Before"


@pytest.fixture
def ext_game_id(tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "ext_cache.db"))
    conn = store.connect(tmp_path / "ext_cache.db")
    try:
        champ_id = store.upsert_championship(
            conn, display_name="DR4 Girone M",
            source_url="https://example.test/champ", **CHAMP_KEYS)
        store.upsert_game(
            conn, champ_id,
            {"round": "Andata 1", "date": "16/10", "home": "Team A",
             "away": "Team B", "home_score": 68, "away_score": 60,
             "status": "played"})
        return store.list_games(conn, champ_id)[0]["id"]
    finally:
        conn.close()


@pytest.fixture
def tracked(db_session, default_team):
    row = TrackedChampionship(
        team_id=default_team.id, display_name="DR4", active=True,
        **TRACKED_KEYS)
    db_session.add(row)
    db_session.commit()
    return row


def test_promote_blocks_editor_and_auditor(
        client, db_session, default_org, default_team, ext_game_id, tracked):
    editor = _user(db_session, default_org, default_team, "promo_editor")
    auditor = _user(db_session, default_org, default_team, "promo_auditor",
                    auditor=True)
    for user in (editor, auditor):
        _login(client, user, default_team)
        resp = client.post(
            f"/api/advanced/external/games/{ext_game_id}/promote")
        assert resp.status_code == 403, (user.username, resp.data)
    assert Game.query.filter_by(source="EXTERNAL").count() == 0


def test_promote_allows_coach(
        client, db_session, default_org, default_team, ext_game_id, tracked):
    coach = _user(db_session, default_org, default_team, "promo_coach",
                  coach=True)
    _login(client, coach, default_team)
    resp = client.post(
        f"/api/advanced/external/games/{ext_game_id}/promote")
    assert resp.status_code == 201, resp.data
    game = Game.query.filter_by(id=resp.get_json()["game_id"]).first()
    assert game is not None
    assert game.team_id == default_team.id
    assert game.source == "EXTERNAL"


def _add_stat(db_session, game, name, *, minutes, points, fgm, fga, fta,
              tov, fg_percent):
    stat = PlayerStat(
        game_id=game.id,
        player_name=name,
        minutes=minutes,
        points=points,
        fgm=fgm,
        fga=fga,
        fg_percent=fg_percent,
        tpm=0,
        tpa=0,
        tp_percent=0.0,
        ftm=0,
        fta=fta,
        ft_percent=0.0,
        oreb=0,
        dreb=0,
        reb=0,
        ast=0,
        stl=0,
        blk=0,
        tov=tov,
        pf=0,
    )
    db_session.add(stat)
    return stat


def test_playoff_game_type_filters_usage_pps_and_player_stats(
        auth_client, db_session, default_team):
    season = _game(db_session, default_team, "Season Opp", "Season")
    playoff = _game(db_session, default_team, "Playoff Opp", "Playoff")
    _add_stat(db_session, season, "P", minutes="20:00", points=12,
              fgm=5, fga=10, fta=2, tov=2, fg_percent=50.0)
    _add_stat(db_session, season, "Q", minutes="20:00", points=11,
              fgm=5, fga=10, fta=2, tov=2, fg_percent=50.0)
    _add_stat(db_session, playoff, "P", minutes="10:30", points=7,
              fgm=3, fga=4, fta=0, tov=0, fg_percent=75.0)
    _add_stat(db_session, playoff, "Q", minutes="29:30", points=20,
              fgm=8, fga=16, fta=0, tov=0, fg_percent=50.0)
    db_session.commit()

    # Playoff: P plays = 4, team plays = 20, P minutes = 10.5, team_min=200
    # USG = (4 * 40) / (10.5 * 20) * 100 = 76.19 -> 76.2.
    resp = auth_client.get(
        "/api/advanced/player/P/usage?game_type=Playoff")
    assert resp.status_code == 200
    assert resp.get_json()["usage_rate"] == pytest.approx(76.2, abs=0.1)

    # Season: P plays = 12.88, team plays = 25.76, minutes 20 -> 100.0.
    resp = auth_client.get(
        "/api/advanced/player/P/usage?game_type=Season")
    assert resp.status_code == 200
    assert resp.get_json()["usage_rate"] == pytest.approx(100.0, abs=0.1)

    resp = auth_client.get("/api/advanced/player/P/pps?game_type=Playoff")
    assert resp.status_code == 200
    assert resp.get_json()["points_per_shot"] == 1.75

    resp = auth_client.get(
        "/api/advanced/player/P/advanced?game_type=Playoff")
    assert resp.status_code == 200
    stats = resp.get_json()["season_stats"]
    assert stats["points"] == 7
    assert stats["games"] == 1
