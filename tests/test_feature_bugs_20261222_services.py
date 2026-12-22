"""Regression tests for FB-10 .. FB-13 (services / integrations fixes).

* FB-10: game-detail TOV% denominator is NBA play usage, not possessions.
* FB-11: player career highs are scoped to the requested team.
* FB-12: org export/import keeps tracked championships that differ only by sesso.
* FB-13: read-only auditors cannot mutate Google Drive link or preferences.
"""

from unittest import mock

import pytest
from cryptography.fernet import Fernet

from core.models import (
    Game,
    GoogleDriveConnection,
    GoogleDriveDocPref,
    OrganizationMembership,
    PlayerStat,
    Team,
    TeamAssignment,
    TrackedChampionship,
    User,
    db,
)
from core.services import drive_service
from core.services.analytics_service import AnalyticsService
from core.services.org_transfer_service import (
    export_organizations,
    import_organizations,
)


def _make_game(db_session, team_id, *, game_type="Season",
               date="01-10-2025", sort_date="2025-10-01"):
    game = Game(
        team_id=team_id,
        date=date,
        opponent="Opponent",
        team_score=70,
        opponent_score=60,
        result="W",
        game_type=game_type,
        sort_date=sort_date,
        source="MANUAL",
    )
    db_session.add(game)
    db_session.flush()
    return game


# ---------------------------------------------------------------------------
# FB-10: game-detail TOV% denominator
# ---------------------------------------------------------------------------


def test_game_detail_tov_pct_uses_play_usage_denominator(db_session, default_team):
    game = _make_game(db_session, default_team.id)
    db_session.add(PlayerStat(
        game_id=game.id,
        player_name="Turnover Tester",
        minutes="30:00",
        points=10,
        fga=50,
        fta=10,
        oreb=10,
        tov=10,
    ))
    db_session.commit()

    detail = AnalyticsService.build_game_detail(game.id)

    # NBA standard: TOV / (FGA + 0.44*FTA + TOV) * 100
    # 10 / (50 + 4.4 + 10) * 100 = 15.5%, not 10 / (50 + 4.4 - 10 + 10).
    assert detail["advanced"]["tov_pct"] == pytest.approx(15.5, abs=0.05)
    # Dean Oliver possessions stay the basis for possessions/pace/ratings.
    assert detail["advanced"]["possessions"] == pytest.approx(54.4, abs=0.05)


# ---------------------------------------------------------------------------
# FB-11: career highs are team-scoped
# ---------------------------------------------------------------------------


def test_player_career_highs_do_not_leak_across_teams(db_session, default_org,
                                                      default_team):
    team_a = default_team
    team_b = Team(name="Other Team", organization_id=default_org.id,
                  slug="other-team")
    db_session.add(team_b)
    db_session.flush()

    game_a = _make_game(db_session, team_a.id)
    game_b = _make_game(db_session, team_b.id, date="02-10-2025",
                        sort_date="2025-10-02")
    db_session.add_all([
        PlayerStat(
            game_id=game_a.id, player_name="Shared Name", minutes="20:00",
            points=10, reb=2, ast=1, stl=1, blk=0,
        ),
        PlayerStat(
            game_id=game_b.id, player_name="Shared Name", minutes="20:00",
            points=40, reb=9, ast=8, stl=5, blk=4,
        ),
    ])
    db_session.commit()

    detail = AnalyticsService.build_player_game_detail(
        "Shared Name", "Season", team_id=team_a.id
    )

    assert detail["career_highs"]["points"] == 10
    assert detail["career_highs"]["reb"] == 2
    assert detail["career_highs"]["ast"] == 1
    assert detail["career_highs"]["stl"] == 1
    assert detail["career_highs"]["blk"] == 0


# ---------------------------------------------------------------------------
# FB-12: export/import preserves TrackedChampionship rows differing by sesso
# ---------------------------------------------------------------------------


def test_org_transfer_keeps_tracked_championships_for_both_sexes(
    db_session, default_org, default_team
):
    common = dict(
        team_id=default_team.id,
        provider="fip_api",
        comitato_codice="RLO",
        province_codice="MI",
        codice_campionato="1DM",
        codice_fase="1",
        codice_girone="85405",
        season_label="2026/2027",
        display_name="Under 19",
    )
    db_session.add_all([
        TrackedChampionship(sesso="M", **common),
        TrackedChampionship(sesso="F", **common),
    ])
    db_session.commit()

    bundle = export_organizations([default_org.id])
    exported = bundle["organizations"][0]["teams"][0]
    assert len(exported["tracked_championships"]) == 2

    imported, _warnings = import_organizations(bundle)
    assert len(imported) == 1
    new_team = Team.query.filter_by(organization_id=imported[0].id).one()
    rows = TrackedChampionship.query.filter_by(team_id=new_team.id).all()
    assert len(rows) == 2
    assert {row.sesso for row in rows} == {"M", "F"}


# ---------------------------------------------------------------------------
# FB-13: read-only auditors cannot mutate Google Drive connection/prefs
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


def _make_auditor(db_session, org, team):
    user = User(
        username="drive_auditor", email="drive_auditor@example.com",
        organization_id=org.id, is_auditor=True,
    )
    user.set_password("password")
    db_session.add(user)
    db_session.flush()
    db_session.add(OrganizationMembership(
        user_id=user.id, organization_id=org.id, is_gm=False,
    ))
    db_session.add(TeamAssignment(
        user_id=user.id, team_id=team.id, is_coach=False,
    ))
    db_session.commit()
    return user


def _login(client, user, team):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True
        sess["current_team_id"] = team.id
        sess["current_team_name"] = team.name


def _seed_drive(db_session, user):
    conn = GoogleDriveConnection(
        user_id=user.id,
        refresh_token_enc=drive_service.encrypt_token("refresh-token"),
        access_token_enc=drive_service.encrypt_token("access-token"),
        token_uri=drive_service.TOKEN_ENDPOINT,
        scopes=" ".join(drive_service.SCOPES),
        status=GoogleDriveConnection.STATUS_ACTIVE,
        auto_upload=False,
    )
    pref = GoogleDriveDocPref(user_id=user.id, doc_type="trainings",
                              enabled=False)
    db_session.add_all([conn, pref])
    db_session.commit()
    return conn, pref


def test_auditor_can_view_drive_settings_page(
    app, client, db_session, default_org, default_team
):
    _enable_drive(app)
    auditor = _make_auditor(db_session, default_org, default_team)
    _login(client, auditor, default_team)

    resp = client.get("/integrations/google")
    assert resp.status_code == 200
    assert b"Connect Google Drive" in resp.data


def test_auditor_cannot_start_google_drive_link(
    app, client, db_session, default_org, default_team
):
    _enable_drive(app)
    auditor = _make_auditor(db_session, default_org, default_team)
    _login(client, auditor, default_team)

    with mock.patch.object(drive_service, "build_state") as build_state:
        resp = client.get("/integrations/google/start")

    assert resp.status_code == 403
    assert not build_state.called


def test_auditor_cannot_complete_google_drive_callback(
    app, client, db_session, default_org, default_team
):
    _enable_drive(app)
    auditor = _make_auditor(db_session, default_org, default_team)
    _login(client, auditor, default_team)
    state = drive_service.build_state(auditor.id)

    with mock.patch.object(drive_service, "connect") as connect:
        resp = client.get(
            f"/integrations/google/callback?code=abc&state={state}"
        )

    assert resp.status_code == 403
    assert not connect.called
    assert drive_service.get_connection(auditor.id) is None


def test_auditor_cannot_disconnect_google_drive(
    app, client, db_session, default_org, default_team
):
    _enable_drive(app)
    auditor = _make_auditor(db_session, default_org, default_team)
    conn, pref = _seed_drive(db_session, auditor)
    conn_id, pref_id = conn.id, pref.id
    _login(client, auditor, default_team)

    resp = client.post("/integrations/google/disconnect")

    assert resp.status_code == 403
    db_session.expire_all()
    assert GoogleDriveConnection.query.get(conn_id) is not None
    assert GoogleDriveDocPref.query.get(pref_id) is not None


def test_auditor_cannot_update_google_drive_prefs(
    app, client, db_session, default_org, default_team
):
    _enable_drive(app)
    auditor = _make_auditor(db_session, default_org, default_team)
    conn, pref = _seed_drive(db_session, auditor)
    conn_id, pref_id = conn.id, pref.id
    _login(client, auditor, default_team)

    resp = client.post("/integrations/google/prefs", data={
        "auto_upload": "on",
        "doc_type_trainings": "on",
    })

    assert resp.status_code == 403
    db_session.expire_all()
    conn = GoogleDriveConnection.query.get(conn_id)
    pref = GoogleDriveDocPref.query.get(pref_id)
    assert conn is not None and conn.auto_upload is False
    assert pref is not None and pref.enabled is False
