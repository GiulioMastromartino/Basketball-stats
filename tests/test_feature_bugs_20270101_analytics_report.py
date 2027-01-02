"""Regression tests for analytics-report bugs (FB-05, FB-06, FB-07).

- FB-05: /api/advanced/game/<id>/report quarters and score_progression must
  reflect GameEvents (SHOT/FT/OPP_SCORE) without double-counting matching
  ShotEvents.
- FB-06: /analytics/championship/sync-health must cross-check internal games
  using a full date (sort_date) even when Game.date is short (DD/MM).
- FB-07: advanced_analytics.html must render FT rate (ratio) as a percentage.
"""

import json
from pathlib import Path

from core.models import Game, GameEvent, PlayerStat, ShotEvent

REPO_ROOT = Path(__file__).resolve().parents[1]
ADVANCED_TEMPLATE = REPO_ROOT / "web" / "templates" / "advanced_analytics.html"


def _game(db_session, team, **overrides):
    defaults = dict(
        team_id=team.id,
        date="20-03-2025",
        sort_date="2025-03-20",
        opponent="Quarter Opp",
        team_score=15,
        opponent_score=10,
        result="W",
        game_type="Season",
        source="LIVE",
        schema_version=4,
    )
    defaults.update(overrides)
    game = Game(**defaults)
    db_session.add(game)
    db_session.flush()
    db_session.add(
        PlayerStat(
            game_id=game.id,
            player_name="Q Player",
            minutes="20:00",
            points=15,
            fgm=5,
            fga=10,
            ftm=3,
            fta=3,
            reb=4,
            ast=2,
        )
    )
    return game


# ---------------------------------------------------------------------------
# FB-05: advanced game report quarters + score progression
# ---------------------------------------------------------------------------


def test_fb05_game_report_quarters_and_progression(
    auth_client, db_session, default_team
):
    game = _game(db_session, default_team)
    db_session.add_all([
        ShotEvent(
            game_id=game.id, player_name="Q Player", shot_type="3pt",
            result="made", points=3, quarter=1, x_loc=250, y_loc=50,
        ),
        ShotEvent(
            game_id=game.id, player_name="Q Player", shot_type="2pt",
            result="made", points=2, quarter=2, x_loc=250, y_loc=50,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Q Player",
            shot_attempt="made", quarter=1, time_remaining="9:00",
            score_margin=2, timestamp=1000,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail='{"points": 3, "result": "made"}', quarter=1,
            time_remaining="8:00", score_margin=-1, timestamp=2000,
        ),
        GameEvent(
            game_id=game.id, event_type="FT_MADE", player_name="Q Player",
            shot_attempt="made", quarter=2, time_remaining="5:00",
            score_margin=0, timestamp=3000,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail='{"points": 2, "result": "made"}', quarter=2,
            time_remaining="4:00", score_margin=1, timestamp=4000,
        ),
    ])
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200
    data = resp.get_json()

    quarters = data["quarters"]
    assert quarters["1"] == {"team": 5, "opp": 3}
    assert quarters["2"] == {"team": 3, "opp": 2}
    assert quarters["3"] == {"team": 0, "opp": 0}
    assert quarters["4"] == {"team": 0, "opp": 0}

    progression = data["score_progression"]
    assert [p["timestamp"] for p in progression] == [1000, 2000, 3000, 4000]
    assert [p["team_score"] for p in progression] == [2, 2, 3, 3]
    assert [p["opp_score"] for p in progression] == [0, 3, 3, 5]
    assert [p["margin"] for p in progression] == [2, -1, 0, -2]
    assert [p["quarter"] for p in progression] == [1, 1, 2, 2]


def test_fb05_legacy_detail_forms(auth_client, db_session, default_team):
    game = _game(db_session, default_team, team_score=9, opponent_score=8)
    db_session.add_all([
        # Legacy FT event with ftm inside a JSON/dict detail.
        GameEvent(
            game_id=game.id, event_type="FT",
            detail='{"ftm": 2, "fta": 2}', quarter=1,
            timestamp=100,
        ),
        # Legacy numeric/digit OPP_SCORE details.
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE", detail="3",
            quarter=1, timestamp=200,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail=json.dumps({"points": 2}), quarter=2, timestamp=300,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_3PT", shot_attempt="made",
            quarter=2, timestamp=400,
        ),
        # JSON numeric OPP_SCORE detail.
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE", detail="2",
            quarter=3, timestamp=500,
        ),
    ])
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["quarters"]["1"] == {"team": 2, "opp": 3}
    assert data["quarters"]["2"] == {"team": 3, "opp": 2}
    assert data["quarters"]["3"] == {"team": 0, "opp": 2}

    progression = data["score_progression"]
    assert [p["team_score"] for p in progression] == [2, 2, 2, 5, 5]
    assert [p["opp_score"] for p in progression] == [0, 3, 5, 5, 7]


def test_fb05_duplicate_game_event_and_shot_event_not_double_counted(
    auth_client, db_session, default_team
):
    game = _game(db_session, default_team)
    db_session.add_all([
        ShotEvent(
            game_id=game.id, player_name="Q Player", shot_type="2pt",
            result="made", points=2, quarter=1, x_loc=250, y_loc=50,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Q Player",
            shot_attempt="made", quarter=1, time_remaining="9:00",
            timestamp=1000,
        ),
    ])
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["quarters"]["1"]["team"] == 2


def test_fb05_legacy_ft_detail_multi_make_reconciliation(
    auth_client, db_session, default_team
):
    """Legacy FT detail ftm=2 matches two made FT ShotEvents (not four total)."""
    game = _game(db_session, default_team)
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="FT", player_name="Q Player",
            detail='{"ftm": 2, "fta": 2}', quarter=1, timestamp=1000,
        ),
        ShotEvent(
            game_id=game.id, player_name="Q Player", shot_type="ft",
            result="made", points=1, quarter=1, x_loc=250, y_loc=50,
        ),
        ShotEvent(
            game_id=game.id, player_name="Q Player", shot_type="ft",
            result="made", points=1, quarter=1, x_loc=250, y_loc=50,
        ),
    ])
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["quarters"]["1"]["team"] == 2
    assert [p["team_score"] for p in data["score_progression"]] == [2]


def test_fb05_report_falls_back_to_final_opponent_score_without_opp_events(
    auth_client, db_session, default_team
):
    """Imported/legacy games without usable OPP_SCORE events keep the final
    opponent total on the last progression point instead of reporting 0."""
    game = _game(db_session, default_team, team_score=2, opponent_score=10)
    db_session.add(
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Q Player",
            shot_attempt="made", quarter=1, time_remaining="9:00",
            timestamp=1000,
        )
    )
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200
    data = resp.get_json()
    progression = data["score_progression"]
    assert progression
    assert progression[-1]["team_score"] == 2
    assert progression[-1]["opp_score"] == 10
    assert progression[-1]["margin"] == -8


def test_fb05_report_keeps_event_opponent_score_over_game_total(
    auth_client, db_session, default_team
):
    """Usable OPP_SCORE events remain authoritative over game.opponent_score."""
    game = _game(db_session, default_team, team_score=2, opponent_score=10)
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Q Player",
            shot_attempt="made", quarter=1, timestamp=1000,
        ),
        GameEvent(
            game_id=game.id, event_type="OPP_SCORE",
            detail='{"points": 3}', quarter=1, timestamp=2000,
        ),
    ])
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200
    progression = resp.get_json()["score_progression"]
    assert progression[-1]["opp_score"] == 3
    assert progression[-1]["margin"] == -1


# ---------------------------------------------------------------------------
# FB-06: sync-health score cross-check uses full sort_date
# ---------------------------------------------------------------------------


def test_fb06_sync_health_uses_full_date_for_score_cross_check(
    admin_client, db_session, default_team, tmp_path, monkeypatch
):
    from core import external_store as store

    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "sidecar.db"))
    default_team.name = "Sharks"
    db_session.add(Game(
        team_id=default_team.id, date="15/03", sort_date="2025-03-15",
        opponent="Rivals", team_score=78, opponent_score=70, result="W",
        game_type="Season", source="IMPORT",
    ))
    db_session.commit()

    conn = store.connect()
    try:
        cid = store.upsert_championship(
            conn, provider="playbasket_html", comitato="RLO",
            campionato="DR4", fase="1", girone="M", season="2025/2026",
            display_name="DR4 M",
        )
        store.upsert_game(
            conn, cid,
            {"round": "Andata 1", "date": "15/03/2025", "home": "Sharks",
             "away": "Rivals", "home_score": 80, "away_score": 70},
        )
    finally:
        conn.close()

    resp = admin_client.get("/analytics/championship/sync-health")
    assert resp.status_code == 200
    data = resp.get_json()
    mismatches = data["score_mismatches"]
    assert len(mismatches) == 1
    assert mismatches[0]["internal"] == "78-70"
    assert mismatches[0]["external"] == "80-70"


# ---------------------------------------------------------------------------
# FB-07: FT rate template renders ratio as percentage
# ---------------------------------------------------------------------------


def test_fb07_ft_rate_rendered_as_percentage():
    tpl = ADVANCED_TEMPLATE.read_text(encoding="utf-8")
    assert "(f.ft_rate||0).toFixed(1)" not in tpl
    assert "Math.min(f.ft_rate||0,100)" not in tpl
    assert "ftrPct" in tpl
    assert "(f.ft_rate || 0) * 100" in tpl
    assert "Math.min(ftrPct, 100)" in tpl
