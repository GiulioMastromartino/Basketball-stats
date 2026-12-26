"""Regression tests for CodeRabbit review findings on PR #100.

Covers:
* usage-rate team-game count excludes stat-less games (draft fixtures)
* halftime shot fallbacks ignore legacy play-tag markers and free throws
* oversized integer minutes never raise OverflowError on live save
* org-transfer normalizes missing sesso and survives legacy SQLite keys
* game-report clutch stats exclude events with an unknown quarter
* auditor Google Drive auto-upload is blocked even with a pre-existing link
* Play Builder blocks save until the edit timeline has loaded
"""

from pathlib import Path
from unittest import mock

import pytest
from cryptography.fernet import Fernet
from sqlalchemy import text

from core.halftime_summary import build_halftime_summary
from core.models import (
    Game,
    GameEvent,
    GoogleDriveConnection,
    GoogleDriveDocPref,
    OrganizationMembership,
    PlayerStat,
    Team,
    TeamAssignment,
    TrackedChampionship,
    User,
)
from core.services import drive_service, game_service
from core.services.org_transfer_service import (
    export_organizations,
    import_organizations,
)


def _game(db_session, team_id, *, game_type="Season", sort_date="2025-10-01",
          opponent="Opponent", source="MANUAL"):
    game = Game(
        team_id=team_id,
        date=sort_date,
        opponent=opponent,
        team_score=70,
        opponent_score=60,
        result="W",
        game_type=game_type,
        sort_date=sort_date,
        source=source,
    )
    db_session.add(game)
    db_session.flush()
    return game


# ---------------------------------------------------------------------------
# Usage team-games sample
# ---------------------------------------------------------------------------


def test_usage_counts_only_games_in_team_stat_sample(
    auth_client, db_session, default_team
):
    g1 = _game(db_session, default_team.id, opponent="Real Game")
    db_session.add_all([
        PlayerStat(
            game_id=g1.id, player_name="Usage Sample", minutes="40:00",
            points=20, fgm=5, fga=10, fg_percent=50.0,
            tpm=0, tpa=0, tp_percent=0.0, ftm=0, fta=0, ft_percent=0.0,
            oreb=0, dreb=0, reb=0, ast=0, stl=0, blk=0, tov=0, pf=0,
        ),
        PlayerStat(
            game_id=g1.id, player_name="Team Volume", minutes="40:00",
            points=40, fgm=20, fga=40, fg_percent=50.0,
            tpm=0, tpa=0, tp_percent=0.0, ftm=0, fta=0, ft_percent=0.0,
            oreb=0, dreb=0, reb=0, ast=0, stl=0, blk=0, tov=0, pf=0,
        ),
    ])
    # External promotion creates a Draft game with no PlayerStat rows.
    _game(db_session, default_team.id, game_type="Draft",
          sort_date="2025-10-02", opponent="Draft Opponent", source="EXTERNAL")
    db_session.commit()

    # Player: 10 FGA + 0 FTA + 0 TOV = 10 plays; team: 50 FGA = 50 plays;
    # 1 team game * 200 team minutes -> 10*40/(40*50)*100 = 20.0%.
    usage = auth_client.get("/api/advanced/player/Usage%20Sample/usage")
    assert usage.status_code == 200, usage.data[:300]
    assert usage.get_json()["usage_rate"] == pytest.approx(20.0, abs=0.1)

    advanced = auth_client.get("/api/advanced/player/Usage%20Sample/advanced")
    assert advanced.status_code == 200, advanced.data[:300]
    assert advanced.get_json()["season_stats"]["usage_rate"] == pytest.approx(
        20.0, abs=0.1
    )


# ---------------------------------------------------------------------------
# Halftime: legacy play-tag markers, shot_events fallback, free throws
# ---------------------------------------------------------------------------


def test_halftime_legacy_play_events_do_not_replace_shot_locations():
    payload = {
        "opponent": "Rivals",
        "player_stats": {"Anna": {"points": 4}},
        # Legacy tracker play-selection event: no outcome, no coordinates.
        "game_events": [{
            "type": "SHOT_2PT", "player": "Anna",
            "detail": {"play_id": 8, "play_name": "Motion"},
            "quarter": 1, "clockSeconds": 50,
        }],
        "shot_locations": [
            {"shooter": "Anna", "type": "2pt", "points": 2,
             "result": "made", "quarter": 1, "x": 250, "y": 100},
            {"shooter": "Anna", "type": "2pt", "points": 2,
             "result": "made", "quarter": 1, "x": 260, "y": 110},
        ],
    }
    summary = build_halftime_summary(payload)
    shots = summary["shot_maps"]["team"]
    assert len(shots) == 2
    assert all(s["made"] and s["x"] is not None for s in shots)
    assert summary["team_shooting"]["fga"] == 2
    assert summary["team_shooting"]["fgm"] == 2
    assert summary["quarterly_stats"]["1"]["fga"] == 2
    assert summary["quarterly_stats"]["1"]["fgm"] == 2
    assert summary["quarterly_stats"]["1"]["pts"] == 4


def test_halftime_incomplete_play_events_fall_back_to_shot_events():
    payload = {
        "player_stats": {"Anna": {"points": 2}},
        "game_events": [{
            "event_type": "SHOT_2PT", "player_name": "Anna",
            "shot_attempt": None, "quarter": 1,
            "detail": {"play_id": 8},
        }],
        "shot_events": [{
            "player_name": "Anna", "shot_type": "2pt", "result": "made",
            "points": 2, "quarter": 1, "x_loc": 250, "y_loc": 100,
        }],
    }
    summary = build_halftime_summary(payload)
    assert len(summary["shot_maps"]["team"]) == 1
    assert summary["shot_maps"]["team"][0]["made"] is True
    assert summary["shot_maps"]["team"][0]["x"] == 250
    assert summary["team_shooting"]["fga"] == 1
    assert summary["team_shooting"]["fgm"] == 1
    assert summary["quarterly_stats"]["1"]["fga"] == 1
    assert summary["quarterly_stats"]["1"]["fgm"] == 1
    assert summary["quarterly_stats"]["1"]["pts"] == 2


def test_halftime_shot_event_fallbacks_exclude_free_throws():
    payload = {
        "player_stats": {"Anna": {"points": 1}},
        "game_events": [{
            "event_type": "FT_MADE", "player_name": "Anna", "quarter": 1,
            "team": "HOME",
        }],
        "shot_events": [{
            "player_name": "Anna", "shot_type": "ft", "result": "made",
            "points": 1, "quarter": 1,
        }],
    }
    summary = build_halftime_summary(payload)
    assert summary["shot_maps"]["team"] == []
    assert summary["team_shooting"]["fga"] == 0
    q1 = summary["quarterly_stats"]["1"]
    assert q1["fga"] == 0 and q1["fgm"] == 0
    assert q1["ftm"] == 1 and q1["fta"] == 1 and q1["pts"] == 1


# ---------------------------------------------------------------------------
# Minutes normalization: huge integer must not raise OverflowError
# ---------------------------------------------------------------------------


def test_normalize_minutes_clamps_huge_integer_before_float():
    huge = 10 ** 309
    assert game_service._validate_minutes(huge) == "999:59"
    assert game_service._validate_minutes(-huge) == "00:00"
    assert game_service._validate_minutes(25) == "25:00"


def test_live_save_with_huge_numeric_minutes_does_not_500(
    auth_client, db_session, default_team
):
    resp = auth_client.post("/live-game/save", json={
        "date": "2024-02-17",
        "opponent": "Huge Minutes Opp",
        "team_score": 10,
        "opponent_score": 8,
        "player_stats": {
            "Huge Minutes": {"points": 10, "fgm": 4, "fga": 8,
                             "minutes": 10 ** 309},
        },
    })
    assert resp.status_code == 201, resp.data[:300]
    game = Game.query.filter_by(opponent="Huge Minutes Opp").one()
    stat = PlayerStat.query.filter_by(game_id=game.id).one()
    assert stat.minutes == "999:59"


# ---------------------------------------------------------------------------
# Organization transfer: sesso default + legacy SQLite uniqueness
# ---------------------------------------------------------------------------


def _tracked_common(team_id):
    return dict(
        team_id=team_id,
        provider="fip_api",
        comitato_codice="RLO",
        province_codice="MI",
        codice_campionato="1DM",
        codice_fase="1",
        codice_girone="85405",
        season_label="2026/2027",
        display_name="Under 19",
    )


def test_org_transfer_dedupes_missing_sesso_with_explicit_m(
    db_session, default_org, default_team
):
    db_session.add(TrackedChampionship(
        sesso="M", **_tracked_common(default_team.id)
    ))
    db_session.commit()
    bundle = export_organizations([default_org.id])
    rows = bundle["organizations"][0]["teams"][0]["tracked_championships"]
    assert len(rows) == 1
    omitted = dict(rows[0])
    omitted.pop("sesso", None)
    rows.append(omitted)

    imported, warnings = import_organizations(bundle)
    new_team = Team.query.filter_by(organization_id=imported[0].id).one()
    stored = TrackedChampionship.query.filter_by(team_id=new_team.id).all()
    assert len(stored) == 1
    assert stored[0].sesso == "M"


def _create_legacy_tracked_table(db_session):
    db_session.execute(text("DROP TABLE tracked_championships"))
    db_session.execute(text(
        "CREATE TABLE tracked_championships ("
        " id INTEGER NOT NULL PRIMARY KEY,"
        " team_id INTEGER NOT NULL,"
        " provider VARCHAR(30) NOT NULL,"
        " comitato_codice VARCHAR(20) NOT NULL,"
        " province_codice VARCHAR(20) NOT NULL,"
        " codice_campionato VARCHAR(20) NOT NULL,"
        " codice_fase VARCHAR(20) NOT NULL,"
        " codice_girone VARCHAR(20) NOT NULL,"
        " season_label VARCHAR(20) NOT NULL,"
        " display_name VARCHAR(150) NOT NULL,"
        " sesso VARCHAR(5) NOT NULL DEFAULT 'M',"
        " active BOOLEAN NOT NULL DEFAULT 1,"
        " created_at DATETIME NOT NULL,"
        " CONSTRAINT uq_legacy_tracked UNIQUE (team_id, provider,"
        "  comitato_codice, province_codice, codice_campionato,"
        "  codice_fase, codice_girone, season_label))"
    ))
    db_session.commit()


def test_org_transfer_survives_legacy_sqlite_unique_constraint(
    db_session, default_org, default_team
):
    common = _tracked_common(default_team.id)
    db_session.add_all([
        TrackedChampionship(sesso="M", **common),
        TrackedChampionship(sesso="F", **common),
    ])
    db_session.commit()
    bundle = export_organizations([default_org.id])
    _create_legacy_tracked_table(db_session)

    imported, warnings = import_organizations(bundle)
    new_team = Team.query.filter_by(organization_id=imported[0].id).one()
    stored = TrackedChampionship.query.filter_by(team_id=new_team.id).all()
    # Legacy SQLite key cannot hold both sexes; import succeeds with one row
    # and reports the skipped duplicate instead of rolling back the bundle.
    assert len(stored) == 1
    assert any("sesso" in w.lower() or "legacy" in w.lower() for w in warnings)


# ---------------------------------------------------------------------------
# Advanced game report: unknown quarter is not clutch
# ---------------------------------------------------------------------------


def test_game_report_clutch_excludes_unknown_quarter(
    auth_client, db_session, default_team
):
    game = _game(db_session, default_team.id, opponent="Q None Opp")
    db_session.add(PlayerStat(
        game_id=game.id, player_name="Clutch Q", minutes="30:00", points=4,
        fgm=2, fga=2, fg_percent=100.0, oreb=0, dreb=0, reb=0,
        ast=0, stl=0, blk=0, tov=0, pf=0,
    ))
    db_session.add_all([
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Clutch Q",
            shot_attempt="made", quarter=None, time_remaining="04:00",
            score_margin=2, timestamp=100,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_2PT", player_name="Clutch Q",
            shot_attempt="made", quarter=4, time_remaining="04:00",
            score_margin=2, timestamp=200,
        ),
        GameEvent(
            game_id=game.id, event_type="SHOT_3PT", player_name="Clutch Q",
            shot_attempt="made", quarter=5, time_remaining="04:00",
            score_margin=2, timestamp=300,
        ),
    ])
    db_session.commit()

    resp = auth_client.get(f"/api/advanced/game/{game.id}/report")
    assert resp.status_code == 200, resp.data[:300]
    clutch = resp.get_json()["clutch"]
    assert clutch["plays"] == 2
    assert clutch["points"] == 5
    assert clutch["fga"] == 2
    assert clutch["fgm"] == 2


# ---------------------------------------------------------------------------
# Drive auto-upload guard for auditors
# ---------------------------------------------------------------------------


def _enable_drive(app):
    app.config.update(
        GOOGLE_DRIVE_CLIENT_ID="test-client-id",
        GOOGLE_DRIVE_CLIENT_SECRET="test-secret",
        GOOGLE_DRIVE_TOKEN_KEY=Fernet.generate_key().decode(),
        GOOGLE_DRIVE_REDIRECT_URI=(
            "http://localhost:8080/integrations/google/callback"
        ),
        GOOGLE_DRIVE_ROOT_FOLDER="HoopsLab",
    )


def _seed_active_drive(db_session, user):
    db_session.add(GoogleDriveConnection(
        user_id=user.id,
        refresh_token_enc=drive_service.encrypt_token("refresh-token"),
        access_token_enc=drive_service.encrypt_token("access-token"),
        token_uri=drive_service.TOKEN_ENDPOINT,
        scopes=" ".join(drive_service.SCOPES),
        status=GoogleDriveConnection.STATUS_ACTIVE,
        auto_upload=True,
    ))
    db_session.add(GoogleDriveDocPref(
        user_id=user.id, doc_type="trainings", enabled=True,
    ))
    db_session.commit()


def test_auditor_drive_auto_upload_is_blocked_even_with_existing_link(
    app, db_session, default_org, default_team
):
    _enable_drive(app)
    auditor = User(
        username="cr_auditor", email="cr_auditor@example.com",
        organization_id=default_org.id, is_auditor=True,
    )
    auditor.set_password("password")
    db_session.add(auditor)
    db_session.flush()
    db_session.add(OrganizationMembership(
        user_id=auditor.id, organization_id=default_org.id, is_gm=False,
    ))
    db_session.add(TeamAssignment(
        user_id=auditor.id, team_id=default_team.id, is_coach=False,
    ))
    db_session.commit()
    _seed_active_drive(db_session, auditor)
    assert drive_service.auto_upload_enabled(auditor.id, "trainings") is True

    with mock.patch.object(
        drive_service, "_sync_once", return_value="drive-file-id"
    ) as sync_once:
        result = drive_service.enqueue_or_upload(
            auditor.id, "trainings", default_team, "training.pdf", b"%PDF",
            target_type="training_session", target_id=1,
        )
    assert result is None
    assert not sync_once.called


def test_non_auditor_drive_auto_upload_still_works(
    app, db_session, default_org, default_team
):
    _enable_drive(app)
    user = User(
        username="cr_coach", email="cr_coach@example.com",
        organization_id=default_org.id, is_auditor=False,
    )
    user.set_password("password")
    db_session.add(user)
    db_session.flush()
    db_session.add(OrganizationMembership(
        user_id=user.id, organization_id=default_org.id, is_gm=False,
    ))
    db_session.add(TeamAssignment(
        user_id=user.id, team_id=default_team.id, is_coach=True,
    ))
    db_session.commit()
    _seed_active_drive(db_session, user)

    with mock.patch.object(
        drive_service, "_sync_once", return_value="drive-file-id"
    ) as sync_once:
        result = drive_service.enqueue_or_upload(
            user.id, "trainings", default_team, "training.pdf", b"%PDF",
            target_type="training_session", target_id=1,
        )
    assert result == "drive-file-id"
    assert sync_once.called


# ---------------------------------------------------------------------------
# Play Builder: save must wait for an edit timeline to load
# ---------------------------------------------------------------------------


def test_playbuilder_blocks_save_until_edit_timeline_loads():
    js = (
        Path(__file__).resolve().parents[1]
        / "web" / "static" / "js" / "playbuilder" / "app.js"
    ).read_text(encoding="utf-8")
    assert "this.isPlayLoaded = !this.config.playId" in js
    assert "if (!this.isPlayLoaded)" in js
