"""Game preparation PDF: multi-source builder + route tests."""

import json
from urllib.parse import quote

import pytest
from flask import render_template

from core import external_store
from core.game_prep import build_game_prep, classify_player_profile
from core.models import (
    Game,
    GameEvent,
    PlayerStat,
    ShotEvent,
    Team,
)


def _make_game(db_session, team_id, opponent="Prep Opp", sort_date="2026-03-01",
               team_score=80, opponent_score=70, result="W"):
    game = Game(
        date=sort_date,
        opponent=opponent,
        team_score=team_score,
        opponent_score=opponent_score,
        result=result,
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
        team_id=team_id,
    )
    db_session.add(game)
    db_session.flush()
    return game


def _make_stat(db_session, game_id, name, **overrides):
    values = {
        "points": 10,
        "minutes": "24:00",
        "fgm": 4,
        "fga": 9,
        "tpm": 1,
        "tpa": 3,
        "ftm": 1,
        "fta": 2,
        "oreb": 1,
        "dreb": 3,
        "reb": 4,
        "ast": 2,
        "stl": 1,
        "blk": 0,
        "tov": 1,
        "pf": 1,
        "plus_minus": 0,
    }
    values.update(overrides)
    if "reb" not in overrides and ("oreb" in overrides or "dreb" in overrides):
        values["reb"] = values["oreb"] + values["dreb"]
    stat = PlayerStat(game_id=game_id, player_name=name, **values)
    db_session.add(stat)
    return stat


def _seed_our_roster(db_session, team_id):
    games = [
        _make_game(db_session, team_id, sort_date="2026-03-01"),
        _make_game(db_session, team_id, sort_date="2026-03-08"),
    ]
    for game in games:
        # Complete + shooter: hits scoring, rebounding, playmaking, steals,
        # blocks and 3PM thresholds.
        _make_stat(
            db_session, game.id, "Complete Guard",
            points=15, fgm=5, fga=10, tpm=2, tpa=5, ftm=3, fta=3,
            reb=5, ast=3, stl=1, blk=1,
        )
        # Volume shooter only: 2.5 3PM and 6 3PA per game, low other dims.
        _make_stat(
            db_session, game.id, "Pure Shooter",
            points=10, fgm=3, fga=10, tpm=2, tpa=6, ftm=2, fta=2,
            oreb=0, dreb=2, reb=2, ast=1, stl=0, blk=0,
        )
        # Big man: rebounds/blocks but not four dimensions.
        _make_stat(
            db_session, game.id, "Big Man",
            points=9, fgm=4, fga=8, tpm=0, tpa=0, ftm=1, fta=2,
            oreb=3, dreb=5, reb=8, ast=1, stl=0, blk=2,
        )
        # DNP rows must be ignored (legacy zeros + legacy DNP spellings).
        _make_stat(
            db_session, game.id, "Bench DNP",
            minutes="00:00", points=0, fgm=0, fga=0, tpm=0, tpa=0,
            ftm=0, fta=0, reb=0, ast=0, stl=0, blk=0,
        )
        _make_stat(
            db_session, game.id, "Bench Garbage",
            minutes="DNP", points=0, fgm=0, fga=0, tpm=0, tpa=0,
            ftm=0, fta=0, reb=0, ast=0, stl=0, blk=0,
        )

    # Located shots for Complete Guard: hot above-break 3, cold midrange,
    # neutral rim (only 2 attempts -> below min sample).
    shots = [
        # above-break 3: 4/5 -> 2.4 PPS vs 1.05 expected = hot
        *[(game.id, 250.0, 430.0, "3pt", "made") for game in games[:2]],
        *[(game.id, 250.0, 420.0, "3pt", "made") for game in games[:2]],
        (games[0].id, 245.0, 410.0, "3pt", "missed"),
        # midrange: 0/5 -> cold
        *[(games[0].id, 100.0, 210.0, "2pt", "missed") for _ in range(3)],
        *[(games[1].id, 110.0, 210.0, "2pt", "missed") for _ in range(2)],
        # rim: 2/2 -> neutral (below min attempts)
        (games[0].id, 250.0, 50.0, "2pt", "made"),
        (games[1].id, 250.0, 50.0, "2pt", "made"),
    ]
    for game_id, x_loc, y_loc, shot_type, result in shots:
        db_session.add(
            ShotEvent(
                game_id=game_id,
                player_name="Complete Guard",
                shot_type=shot_type,
                result=result,
                points=3 if (shot_type == "3pt" and result == "made") else (
                    2 if result == "made" else 0
                ),
                x_loc=x_loc,
                y_loc=y_loc,
                quarter=1,
            )
        )
    # An opponent shot stored in ShotEvent (live v2 tracks both sides) must
    # never leak into our roster's zone profile.
    db_session.add(
        ShotEvent(
            game_id=games[0].id,
            player_name="Opponent Player",
            shot_type="3pt",
            result="made",
            points=3,
            x_loc=250.0,
            y_loc=430.0,
            quarter=1,
        )
    )
    # Same-name opponent shot must be excluded by side, not just player name.
    db_session.add(
        ShotEvent(
            game_id=games[0].id,
            player_name="Complete Guard",
            shot_type="3pt",
            result="made",
            points=3,
            x_loc=100.0,
            y_loc=210.0,
            zone="Corner_3",
            quarter=1,
            team="AWAY",
        )
    )
    # Free throws never belong in field-goal attempts/zone maps even if a
    # legacy row carries coordinates.
    db_session.add(
        ShotEvent(
            game_id=games[0].id,
            player_name="Complete Guard",
            shot_type="ft",
            result="made",
            points=1,
            x_loc=250.0,
            y_loc=50.0,
            quarter=2,
        )
    )
    db_session.commit()
    return games


def _seed_opponent_events(db_session, team_id, opponent="Prep Opp"):
    game = _make_game(db_session, team_id, opponent=opponent,
                      sort_date="2026-03-01")
    events = [
        # Legacy team-level opponent shots: hot rim (4/4) + cold midrange (0/4)
        *[
            GameEvent(
                game_id=game.id,
                event_type="OPP_SCORE",
                detail=json.dumps({
                    "points": 2, "shot_type": "2pt", "result": "made",
                    "x_loc": 250, "y_loc": 50,
                }),
                quarter=1,
                x_loc=250, y_loc=50,
            )
            for _ in range(4)
        ],
        *[
            GameEvent(
                game_id=game.id,
                event_type="OPP_SCORE",
                detail=json.dumps({
                    "points": 0, "shot_type": "2pt", "result": "missed",
                    "x_loc": 100, "y_loc": 210,
                }),
                quarter=1,
                x_loc=100, y_loc=210,
            )
            for _ in range(4)
        ],
        # v2 AWAY events with player names: shooter + complete wing.
        *[
            GameEvent(
                game_id=game.id,
                event_type="SHOT_3PT",
                player_name="Opp Shooter",
                detail=json.dumps({"team": "AWAY", "shot_type": "3pt"}),
                shot_attempt="made" if i % 2 == 0 else "missed",
                quarter=2,
                x_loc=250, y_loc=430,
            )
            for i in range(4)
        ],
        GameEvent(
            game_id=game.id,
            event_type="SHOT_2PT",
            player_name="Opp Complete",
            detail=json.dumps({"team": "AWAY", "shot_type": "2pt"}),
            shot_attempt="made",
            quarter=2,
            x_loc=250, y_loc=50,
        ),
        *[
            GameEvent(
                game_id=game.id,
                event_type="SHOT_3PT",
                player_name="Opp Complete",
                detail=json.dumps({"team": "AWAY", "shot_type": "3pt"}),
                shot_attempt="made",
                quarter=2,
                x_loc=250, y_loc=430,
            )
            for _ in range(2)
        ],
        *[
            GameEvent(
                game_id=game.id,
                event_type=etype,
                player_name="Opp Complete",
                detail=json.dumps({"team": "AWAY"}),
                quarter=2,
            )
            for etype in ("REBOUND", "REBOUND", "REBOUND", "REBOUND",
                          "ASSIST", "ASSIST", "ASSIST", "STEAL",
                          "BLOCK", "BLOCK")
        ],
        # HOME events in the same game must be ignored.
        GameEvent(
            game_id=game.id,
            event_type="SHOT_3PT",
            player_name="Our Player Not Opponent",
            detail=json.dumps({"team": "HOME"}),
            shot_attempt="made",
            quarter=2,
            x_loc=250, y_loc=430,
        ),
    ]
    db_session.add_all(events)
    db_session.commit()
    return game


def _seed_sidecar(tmp_path, monkeypatch):
    cache = tmp_path / "ext.db"
    monkeypatch.setenv("EXT_CACHE_PATH", str(cache))
    conn = external_store.connect(str(cache))
    try:
        fip_id = external_store.upsert_championship(
            conn, provider="fip_api", comitato="RLO",
            campionato="1DM", fase="1", girone="85405",
            season="2026/2027", display_name="FIP DR3 Girone H",
        )
        pb_id = external_store.upsert_championship(
            conn, provider="playbasket_html", comitato="RLO",
            campionato="DR3", fase="1", girone="H",
            season="2025/2026", display_name="Playbasket DR3 Girone H",
        )
        fip_games = [
            {"game_number": "1", "date": "2026-10-01", "home": "Prep Opp",
             "away": "Team A", "home_score": 80, "away_score": 70},
            {"game_number": "2", "date": "2026-10-08", "home": "Team B",
             "away": "Prep Opp", "home_score": 60, "away_score": 65},
            {"game_number": "3", "date": "2026-10-15", "home": "Prep Opp",
             "away": "Team C", "home_score": 73, "away_score": 75},
            {"game_number": "4", "date": "2026-10-22", "home": "Team D",
             "away": "Prep Opp", "home_score": 82, "away_score": 71},
            {"game_number": "5", "date": "2026-10-29", "home": "Prep Opp",
             "away": "Team E", "home_score": None, "away_score": None},
            {"game_number": "6", "date": "2026-10-01", "home": "Team A",
             "away": "Team B", "home_score": 90, "away_score": 80},
        ]
        for game in fip_games:
            external_store.upsert_game(conn, fip_id, game)
        external_store.upsert_game(
            conn, pb_id,
            {"round": "Andata 1", "date": "01/10/2025",
             "home": "Prep Opp", "away": "Old Team",
             "home_score": 70, "away_score": 68},
        )
    finally:
        conn.close()


def test_classify_player_profile_thresholds():
    complete = classify_player_profile({
        "pts_pg": 12, "reb_pg": 5, "ast_pg": 3, "stl_pg": 1,
        "blk_pg": 1, "tpm_pg": 1.5, "tpa_pg": 4, "three_pt_rate": 0.4,
    })
    assert complete["is_complete"] is True
    assert complete["is_shooter"] is True
    assert complete["completeness"] == 6

    specialist = classify_player_profile({
        "pts_pg": 4, "reb_pg": 1, "ast_pg": 1, "stl_pg": 0,
        "blk_pg": 0, "tpm_pg": 0, "tpa_pg": 0, "three_pt_rate": 0,
    })
    assert specialist["is_complete"] is False
    assert specialist["is_shooter"] is False


def test_our_roster_profiles_and_zone_reads(db_session, default_team, tmp_path,
                                            monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    _seed_our_roster(db_session, default_team.id)

    ctx = build_game_prep("Nobody", default_team.id, limit=10)

    our = ctx["our"]
    assert our["games_count"] == 2
    names = {p["player_name"] for p in our["players"]}
    assert names == {"Complete Guard", "Pure Shooter", "Big Man"}
    assert "Bench DNP" not in names
    assert "Bench Garbage" not in names

    by_name = {p["player_name"]: p for p in our["players"]}
    guard = by_name["Complete Guard"]
    assert guard["is_complete"] is True
    assert guard["is_shooter"] is True
    assert guard["pts_pg"] == 15.0
    assert guard["gmsc_pg"] > 0
    assert "Above-break 3" in guard["hot_line"]
    assert "Midrange" in guard["cold_line"]
    matrix = {cell["zone"]: cell["row"] for cell in guard["zone_matrix"]}
    assert matrix["Above_Break_3"]["status"] == "hot"
    assert matrix["Midrange"]["status"] == "cold"
    assert matrix["Rim"]["status"] == "neutral"
    # Opponent ShotEvent row must not leak into our zone profile.
    assert ctx["our"]["team_zones"]["attempts"] == 12

    shooter = by_name["Pure Shooter"]
    assert shooter["is_shooter"] is True
    assert shooter["is_complete"] is False
    assert by_name["Big Man"]["is_complete"] is False
    assert "Big Man" not in our["complete_players"]
    assert "Complete Guard" in our["complete_players"]
    assert set(our["shooters"]) == {"Complete Guard", "Pure Shooter"}

    shot_maps = ctx["shot_maps"]
    assert shot_maps["has_data"] is True
    assert shot_maps["our_team"]["image"]
    assert shot_maps["our_team"]["totals"]["attempts"] == 12
    map_names = {card["player_name"] for card in shot_maps["our_players"]}
    assert map_names == {"Complete Guard"}
    guard_map = shot_maps["our_players"][0]
    assert guard_map["totals"]["makes"] == 6
    assert guard_map["totals"]["three_makes"] == 4
    assert "Above-break 3" in guard_map["hot_line"]


def test_opponent_tracked_events_and_zone_profile(db_session, default_team,
                                                  tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    _seed_opponent_events(db_session, default_team.id)

    ctx = build_game_prep("Prep Opp", default_team.id, limit=10)
    tracked = ctx["opponent_tracked"]

    assert tracked["has_data"] is True
    assert tracked["tracked_games"] == 1
    assert tracked["zone_profile"]["has_data"] is True
    zone_status = {row["zone"]: row["status"]
                   for row in tracked["zone_profile"]["rows"]}
    assert zone_status["Rim"] == "hot"
    assert zone_status["Midrange"] == "cold"
    assert tracked["has_player_data"] is True
    players = {p["player_name"]: p for p in tracked["players"]}
    assert "Our Player Not Opponent" not in players
    assert players["Opp Shooter"]["is_shooter"] is True
    assert players["Opp Shooter"]["pts_pg"] == 6.0
    assert players["Opp Complete"]["is_complete"] is True
    assert any("Tracked opponent shot profile" in note for note in ctx["notes"])

    shot_maps = ctx["shot_maps"]
    assert shot_maps["opponent_team"]["image"]
    assert shot_maps["opponent_team"]["totals"]["attempts"] == tracked["shots_located"]
    opp_map_names = {card["player_name"] for card in shot_maps["opponent_players"]}
    assert opp_map_names == {"Opp Shooter", "Opp Complete"}
    assert "Our Player Not Opponent" not in opp_map_names


def test_shot_maps_opponent_only_layout(app, db_session, default_team,
                                        tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    game = _make_game(db_session, default_team.id, opponent="Opp Only")
    # Opponent team-level shots + one named opponent player; no local team
    # box scores or ShotEvent rows at all.
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 2, "shot_type": "2pt", "result": "made",
                "x_loc": 250, "y_loc": 50,
            }),
            quarter=1, x_loc=250, y_loc=50,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_3PT",
            player_name="Opp Only Shooter",
            detail=json.dumps({"team": "AWAY", "shot_type": "3pt"}),
            shot_attempt="made", quarter=2, x_loc=250, y_loc=430,
        ),
    ])
    db_session.commit()

    ctx = build_game_prep("Opp Only", default_team.id, limit=10)
    assert ctx["our"]["has_profiles"] is False
    maps = ctx["shot_maps"]
    assert maps["has_data"] is True
    assert maps["our_team"] is None
    assert maps["our_players"] == []
    assert maps["opponent_team"]["image"]
    assert maps["opponent_team"]["zone_rows"]
    assert [c["player_name"] for c in maps["opponent_players"]] == [
        "Opp Only Shooter"
    ]

    with app.test_request_context():
        html = render_template("game_prep_pdf.html", **ctx)
    assert "Team Shot Maps" in html
    assert "Zone breakdown" in html
    assert "Opponent Player Shot Maps" in html
    assert "Our Player Shot Maps" not in html
    assert 'class="shot-maps-page"' in html
    assert "our: last 10 team games" in html
    assert "opponent: last 10 games vs Opp Only" in html


def test_shot_maps_opponent_team_level_only_layout(app, db_session,
                                                    default_team, tmp_path,
                                                    monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    game = _make_game(db_session, default_team.id, opponent="Team Only Opp")
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 2, "shot_type": "2pt", "result": "made",
                "x_loc": 250, "y_loc": 50,
            }),
            quarter=1, x_loc=250, y_loc=50,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 0, "shot_type": "2pt", "result": "missed",
                "x_loc": 100, "y_loc": 210,
            }),
            quarter=1, x_loc=100, y_loc=210,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 0, "shot_type": "2pt", "result": "missed",
                "x_loc": 110, "y_loc": 210,
            }),
            quarter=1, x_loc=110, y_loc=210,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({
                "points": 0, "shot_type": "2pt", "result": "missed",
                "x_loc": 100, "y_loc": 205,
            }),
            quarter=1, x_loc=100, y_loc=205,
        ),
    ])
    db_session.commit()

    ctx = build_game_prep("Team Only Opp", default_team.id, limit=10)
    tracked = ctx["opponent_tracked"]
    assert tracked["has_data"] is True
    assert tracked["has_player_data"] is False
    assert tracked["players"] == []

    maps = ctx["shot_maps"]
    assert maps["has_data"] is True
    assert maps["our_team"] is None
    assert maps["our_players"] == []
    assert maps["opponent_team"]["image"]
    assert len(maps["opponent_team"]["zone_rows"]) == 2
    assert maps["opponent_players"] == []

    with app.test_request_context():
        html = render_template("game_prep_pdf.html", **ctx)
    assert "Team-level tracking only" in html
    assert "Team Shot Maps" in html
    assert "Zone breakdown" in html
    assert "Opponent shot data is team-level only" in html
    assert "Opponent Player Shot Maps" not in html
    assert "Our Player Shot Maps" not in html


def test_legacy_numeric_detail_counts_as_made_attempt(db_session, default_team,
                                                       tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    game = _make_game(db_session, default_team.id, opponent="Legacy Numeric")
    db_session.add(GameEvent(
        game_id=game.id, event_type="OPP_SCORE", detail="2",
        quarter=1, x_loc=250, y_loc=50,
    ))
    db_session.commit()

    ctx = build_game_prep("Legacy Numeric", default_team.id, limit=10)
    zone = ctx["opponent_tracked"]["zone_profile"]
    assert zone["attempts"] == 1
    assert zone["makes"] == 1
    assert zone["rows"][0]["zone"] == "Rim"


def test_legacy_python_repr_detail_counts_as_made_attempt(
        db_session, default_team, tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    game = _make_game(db_session, default_team.id, opponent="Legacy Repr")
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=(
                "{'points': 2, 'shot_type': '2pt', 'result': 'made', "
                "'x_loc': 250, 'y_loc': 50}"
            ),
            quarter=1, x_loc=250, y_loc=50,
        ),
        # Malformed/non-JSON legacy detail must be ignored, not crash.
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail="{not valid python or json",
            quarter=1, x_loc=None, y_loc=None,
        ),
    ])
    db_session.commit()

    ctx = build_game_prep("Legacy Repr", default_team.id, limit=10)
    zone = ctx["opponent_tracked"]["zone_profile"]
    assert zone["attempts"] == 1
    assert zone["makes"] == 1
    assert zone["rows"][0]["zone"] == "Rim"


def test_zero_attempt_players_render_na_not_zero_pct(
        app, db_session, default_team, tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    game = _make_game(db_session, default_team.id, opponent="Zero Opp")
    _make_stat(
        db_session, game.id, "Zero Shooter",
        points=0, fgm=0, fga=0, tpm=0, tpa=0, ftm=0, fta=0,
    )
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="REBOUND",
            player_name="Opp Glass",
            detail=json.dumps({"team": "AWAY"}),
            quarter=1,
        ),
        ShotEvent(
            game_id=game.id, player_name="Zero Shooter",
            shot_type="2pt", result="made", points=2,
            x_loc=250.0, y_loc=50.0, zone="Rim", quarter=1,
        ),
    ])
    db_session.commit()

    ctx = build_game_prep("Zero Opp", default_team.id, limit=10)
    our_zero = {p["player_name"]: p for p in ctx["our"]["players"]}[
        "Zero Shooter"
    ]
    assert our_zero["fg_pct"] is None
    assert our_zero["tp_pct"] is None
    assert our_zero["ft_pct"] is None
    assert our_zero["ts_pct"] is None

    opp_zero = {p["player_name"]: p for p in ctx["opponent_tracked"]["players"]}[
        "Opp Glass"
    ]
    assert opp_zero["fg_pct"] is None
    assert opp_zero["tp_pct"] is None
    assert opp_zero["ft_pct"] is None

    with app.test_request_context():
        html = render_template("game_prep_pdf.html", **ctx)
    assert "Last 1 team game" in html
    assert ">0.0%<" not in html
    assert "low-sample" in html
    assert "&lt;3 att" in html


def test_team_level_note_gated_on_located_shots(
        app, db_session, default_team, tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    game = _make_game(db_session, default_team.id, opponent="No Coords")
    db_session.add(GameEvent(
        game_id=game.id, event_type="OPP_SCORE",
        detail=json.dumps({"points": 2, "shot_type": "2pt", "result": "made"}),
        quarter=1, x_loc=None, y_loc=None,
    ))
    db_session.commit()

    ctx = build_game_prep("No Coords", default_team.id, limit=10)
    tracked = ctx["opponent_tracked"]
    assert tracked["has_data"] is True
    assert tracked["has_player_data"] is False
    assert tracked["zone_profile"]["has_data"] is False

    with app.test_request_context():
        html = render_template("game_prep_pdf.html", **ctx)
    assert "insufficient data" in html
    assert "team zone profile and shot map are available" not in html
    assert "no team zone profile or shot map is available" in html


def test_shot_map_skips_free_throws():
    from core.charts import generate_shot_map

    assert generate_shot_map([{
        "x": 250, "y": 50, "shot_type": "ft", "made": True,
    }]) == ""
    mixed = generate_shot_map([
        {"x": 250, "y": 50, "shot_type": "ft", "made": True},
        {"x": 250, "y": 50, "shot_type": "2pt", "made": True},
    ])
    assert mixed


def test_external_fip_and_playbasket_context(db_session, default_team, tmp_path,
                                              monkeypatch):
    _seed_sidecar(tmp_path, monkeypatch)

    ctx = build_game_prep("prep opp", default_team.id, limit=10)
    external = ctx["external"]
    assert external["available"] is True
    primary = external["primary"]

    # Current FIP season wins primary; both sources are listed.
    assert primary["provider"] == "fip_api"
    assert primary["wins"] == 2
    assert primary["losses"] == 2
    assert primary["played"] == 4
    assert primary["points_for"] == 289
    assert primary["points_against"] == 287
    assert primary["ppg"] == 72.2
    assert primary["oppg"] == 71.8
    # Computed over the full championship: Team D and Team C are 1-0,
    # Prep Opp is 2-2 -> third.
    assert primary["position"] == 3
    assert primary["position_estimated"] is True
    assert [g["result"] for g in primary["form"]] == ["L", "L", "W", "W"]
    assert primary["next_game"]["opponent"] == "Team E"
    assert primary["next_game"]["side"] == "H"
    assert {m["provider"] for m in external["matches"]} == {
        "fip_api", "playbasket_html"
    }

    assert ctx["sources"]["fip"]["available"] is True
    assert ctx["sources"]["playbasket"]["available"] is True
    assert ctx["sources"]["local"]["available"] is False
    assert any("FIP" in note for note in ctx["notes"])


def test_external_prefers_standings_row_when_present(db_session, default_team,
                                                    tmp_path, monkeypatch):
    cache = tmp_path / "ext.db"
    monkeypatch.setenv("EXT_CACHE_PATH", str(cache))
    conn = external_store.connect(str(cache))
    try:
        champ_id = external_store.upsert_championship(
            conn, provider="fip_api", campionato="1DM", girone="85405",
            season="2026/2027", display_name="FIP DR3 H",
        )
        external_store.upsert_game(
            conn, champ_id,
            {"game_number": "1", "date": "2026-10-01", "home": "Standings Opp",
             "away": "Other", "home_score": 70, "away_score": 60},
        )
        external_store.replace_standings(conn, champ_id, [
            {"pos": 1, "team": "Standings Opp", "pts": 2, "g": 1, "w": 1,
             "l": 0, "pf": 70, "ps": 60},
        ])
    finally:
        conn.close()

    ctx = build_game_prep("Standings Opp", default_team.id)
    primary = ctx["external"]["primary"]
    assert primary["position"] == 1
    assert primary["position_estimated"] is False
    assert primary["points"] == 2


def test_external_lookup_requires_exact_team_name(
        db_session, default_team, tmp_path, monkeypatch):
    cache = tmp_path / "ext.db"
    monkeypatch.setenv("EXT_CACHE_PATH", str(cache))
    conn = external_store.connect(str(cache))
    try:
        champ_id = external_store.upsert_championship(
            conn, provider="fip_api", campionato="1DM", girone="1",
            season="2026/2027",
        )
        external_store.upsert_game(
            conn, champ_id,
            {"game_number": "1", "date": "2026-10-01", "home": "New York",
             "away": "Boston", "home_score": 78, "away_score": 70},
        )
    finally:
        conn.close()
    assert build_game_prep("York", default_team.id)["external"]["available"] is False
    assert build_game_prep("New York", default_team.id)["external"]["available"] is True


def test_game_prep_missing_data_template_renders(app, db_session, default_team,
                                                 tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    ctx = build_game_prep("Nobody Team", default_team.id, 5)
    assert ctx["shot_maps"]["has_data"] is False
    with app.test_request_context():
        html = render_template("game_prep_pdf.html", **ctx)
    assert html.count("insufficient data") >= 5
    assert "Game Preparation" in html
    assert '<div class="shot-maps-page">' not in html
    assert "Shot Maps</h1>" not in html


def test_game_prep_route_returns_pdf(auth_client, db_session, default_team,
                                     tmp_path, monkeypatch):
    _seed_our_roster(db_session, default_team.id)
    _seed_opponent_events(db_session, default_team.id)
    _seed_sidecar(tmp_path, monkeypatch)

    response = auth_client.get("/reports/game-prep/Prep%20Opp?limit=5")
    assert response.status_code == 200
    assert response.content_type == "application/pdf"
    assert response.data[:4] == b"%PDF"


def test_game_prep_route_unknown_opponent_still_returns_pdf(
        auth_client, db_session, default_team, tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    response = auth_client.get("/reports/game-prep/Nobody%20Team")
    assert response.status_code == 200
    assert response.content_type == "application/pdf"
    assert response.data[:4] == b"%PDF"


def test_game_prep_project_profiles_are_team_scoped(
        app, auth_client, db_session, default_team, default_org,
        tmp_path, monkeypatch):
    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "missing.db"))
    other_team = Team(name="Other Team", organization_id=default_org.id,
                      slug="other-prep-team")
    db_session.add(other_team)
    db_session.flush()
    game = _make_game(db_session, other_team.id, opponent="Scoped Opp")
    _make_stat(db_session, game.id, "Other Team Star",
               points=22, reb=7, ast=4, stl=2, blk=1, tpm=2, tpa=5)
    db_session.commit()

    assert build_game_prep("Scoped Opp", default_team.id)["our"]["players"] == []
    assert build_game_prep("Scoped Opp", other_team.id)["our"]["players"]
    response = auth_client.get(
        f"/reports/game-prep/{quote('Scoped Opp')}?limit=3")
    assert response.status_code == 200
    assert response.data[:4] == b"%PDF"


def test_fip_fetch_standings_maps_official_rows(monkeypatch):
    from jobs.adapters import fip_api

    seen = {}

    def fake_get_url(url, timeout=25):
        seen["url"] = url
        return [
            {"posizione": 1, "nome_squadra": "Team A",
             "punti_classifica": 18, "disputate": 12, "vinte": 9,
             "perse": 3, "punti_segnati": 845, "punti_subiti": 789},
            {"posizione": 2, "nome_squadra": "Team B",
             "punti_classifica": "16", "disputate": "11", "vinte": "8",
             "perse": "3", "punti_segnati": 830, "punti_subiti": 758},
        ]

    monkeypatch.setattr(fip_api, "_get_url", fake_get_url)
    rows = fip_api.fetch_standings("RLO", "1DM", "1", "85405", sesso="M")
    assert "classifica" in seen["url"]
    assert "codice_girone=85405" in seen["url"]
    assert rows == [
        {"pos": 1, "team": "Team A", "pts": 18, "g": 12, "w": 9,
         "l": 3, "pf": 845, "ps": 789},
        {"pos": 2, "team": "Team B", "pts": 16, "g": 11, "w": 8,
         "l": 3, "pf": 830, "ps": 758},
    ]


def test_fip_fetch_standings_rejects_non_list_payload(monkeypatch):
    from jobs.adapters import fip_api

    monkeypatch.setattr(
        fip_api, "_get_url",
        lambda url, timeout=25: {"errore": "payload changed"},
    )
    with pytest.raises(RuntimeError, match="not a list"):
        fip_api.fetch_standings("RLO", "1DM", "1", "85405", sesso="M")


def test_fip_fetch_standings_allows_explicit_empty_list(monkeypatch):
    from jobs.adapters import fip_api

    monkeypatch.setattr(fip_api, "_get_url", lambda url, timeout=25: [])
    assert fip_api.fetch_standings("RLO", "1DM", "1", "85405", sesso="M") == []


def test_fip_sync_keeps_standings_on_malformed_payload(
        app, db_session, default_team, tmp_path, monkeypatch):
    from core.models import TrackedChampionship
    from jobs import championship_sync
    from jobs.adapters import fip_api
    import web

    cache = tmp_path / "ext.db"
    monkeypatch.setenv("EXT_CACHE_PATH", str(cache))
    monkeypatch.setattr(web, "create_app", lambda *a, **k: app)
    conn = external_store.connect(str(cache))
    try:
        champ_id = external_store.upsert_championship(
            conn, provider="fip_api", comitato="RLO",
            campionato="1DM", fase="1", girone="85405",
            season="2026/2027", display_name="FIP DR3 H",
        )
        external_store.replace_standings(conn, champ_id, [
            {"pos": 1, "team": "Team A", "pts": 2, "g": 1, "w": 1,
             "l": 0, "pf": 70, "ps": 60},
        ])
    finally:
        conn.close()

    db_session.add(TrackedChampionship(
        team_id=default_team.id, provider="fip_api", comitato_codice="RLO",
        codice_campionato="1DM", codice_fase="1", codice_girone="85405",
        season_label="2026/2027", display_name="FIP DR3 H", active=True,
    ))
    db_session.commit()

    monkeypatch.setattr(fip_api, "fetch_games", lambda *a, **k: [])
    monkeypatch.setattr(
        fip_api, "fetch_standings",
        lambda *a, **k: (_ for _ in ()).throw(
            RuntimeError("FIP standings response was not a list: dict")
        ),
    )
    summary = championship_sync.sync_once()
    assert summary["championships"] == 1

    conn = external_store.connect(str(cache))
    try:
        standings = external_store.get_standings(conn, champ_id)
    finally:
        conn.close()
    assert [row["team"] for row in standings] == ["Team A"]
