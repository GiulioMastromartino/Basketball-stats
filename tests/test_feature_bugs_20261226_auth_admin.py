"""Regression tests for the 2026-12-26 auth/admin bug group.

Covers:

- FB-01: onboarding with an existing organization name must not 500 on the
  UNIQUE organizations.slug constraint; duplicate attempts get a unique slug
  (or clean validation flash) with no partial org/team/membership rows.
- FB-02: an authenticated org member with no TeamAssignment gets a 403
  instead of an infinite ``/`` -> ``/`` redirect loop (stale-session fallback
  and unauthenticated/DISABLE_AUTH paths stay intact).
- FB-03: ``delete_team`` never 500s when the team owns child rows from any
  non-null ``team_id`` FK table; blockers flash + redirect and the team stays.
- FB-04: ``delete_game`` removes ``Possession`` (and other derived rows) before
  deleting the game so the delete succeeds.
- FB-05: ``_calculate_player_season_averages`` excludes DNP (00:00) rows.
- FB-06: deleting a Player (admin form and GDPR API) removes linked
  ``TrainingAttendance`` rows before the player.
"""

from urllib.parse import urlparse

import pytest
from flask import g, has_app_context
from sqlalchemy.exc import IntegrityError

import web.routes.main as main_routes
from core.models import (
    DevelopmentGoal,
    Game,
    GameEvent,
    Lineup,
    LineupSegment,
    Organization,
    OrganizationMembership,
    Player,
    PlayerLineupStats,
    PlayerStat,
    Play,
    PlayType,
    Possession,
    ShareLink,
    ShotEvent,
    Team,
    TeamAssignment,
    TrackedChampionship,
    TrainingAttendance,
    TrainingSegmentTemplate,
    TrainingSession,
    User,
    WhatsAppGroup,
)
from web.routes.main import _calculate_player_season_averages


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _login_as(client, user_id):
    # The test fixtures keep an app context alive across requests, so
    # Flask-Login's per-request g._login_user cache must be cleared when
    # switching identities on the same test client.
    if has_app_context():
        g.pop("_login_user", None)
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user_id)
        sess["_fresh"] = True


def _flashes(client):
    with client.session_transaction() as sess:
        return [message for _category, message in sess.get("_flashes", [])]


def _make_user(db_session, username, *, org_id=None, is_gm=False, team_id=None):
    user = User(
        username=username,
        email=f"{username}@test.com",
        organization_id=org_id,
    )
    user.set_password("pw12345")
    db_session.add(user)
    db_session.flush()
    if org_id is not None:
        db_session.add(
            OrganizationMembership(
                user_id=user.id, organization_id=org_id, is_gm=is_gm
            )
        )
    if team_id is not None:
        db_session.add(
            TeamAssignment(user_id=user.id, team_id=team_id, is_coach=is_gm)
        )
    db_session.commit()
    return user


def _follow_chain(client, path, max_hops=10):
    """GET ``path`` without auto-redirects, following Location hop by hop."""
    chain = []
    current = path
    resp = client.get(current, follow_redirects=False)
    for _ in range(max_hops):
        chain.append((current, resp.status_code, resp.headers.get("Location")))
        if resp.status_code not in (301, 302, 303, 307, 308):
            return chain, resp
        location = resp.headers.get("Location")
        assert location, "redirect response without Location header"
        current = urlparse(location).path or "/"
        resp = client.get(current, follow_redirects=False)
    return chain, resp


# ---------------------------------------------------------------------------
# FB-01: onboarding duplicate organization name
# ---------------------------------------------------------------------------


class TestOnboardingDuplicateOrg:
    def test_duplicate_org_name_gets_unique_slug_no_500(
        self, client, db_session
    ):
        existing = Organization(name="Org", slug="org")
        db_session.add(existing)
        db_session.commit()

        first = _make_user(db_session, "first_new")
        _login_as(client, first.id)
        resp = client.post(
            "/auth/onboarding",
            data={"organization_name": "Org", "team_name": "New Team"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        assert resp.status_code != 500

        db_session.expire_all()
        # The pre-existing org keeps its slug; exactly one org has slug "org".
        assert Organization.query.filter_by(slug="org").count() == 1
        assert Organization.query.filter_by(slug="org-2").count() == 1

        first = db_session.get(User, first.id)
        assert first.organization_id is not None
        org = db_session.get(Organization, first.organization_id)
        assert org.slug == "org-2"
        assert org.name == "Org"
        assert OrganizationMembership.query.filter_by(
            user_id=first.id, organization_id=org.id, is_gm=True
        ).count() == 1
        team = Team.query.filter_by(
            organization_id=org.id, name="New Team"
        ).first()
        assert team is not None
        assert TeamAssignment.query.filter_by(
            user_id=first.id, team_id=team.id, is_coach=True
        ).count() == 1

        # A second duplicate onboarding attempt gets the next free slug.
        second = _make_user(db_session, "second_new")
        _login_as(client, second.id)
        resp = client.post(
            "/auth/onboarding",
            data={"organization_name": "Org", "team_name": "New Team"},
            follow_redirects=False,
        )
        assert resp.status_code in (302, 303)
        db_session.expire_all()
        assert Organization.query.filter_by(slug="org").count() == 1
        assert Organization.query.filter_by(slug="org-3").count() == 1
        assert Team.query.filter_by(name="New Team").count() == 2
        second = db_session.get(User, second.id)
        assert second.organization_id is not None
        assert db_session.get(
            Organization, second.organization_id
        ).slug == "org-3"

    def test_onboarding_integrity_race_rolls_back_without_partial_rows(
        self, client, db_session, monkeypatch
    ):
        existing = Organization(name="Org", slug="org")
        db_session.add(existing)
        db_session.commit()

        user = _make_user(db_session, "race_user")
        _login_as(client, user.id)
        # Simulate a concurrent onboarding that claimed the slug between the
        # uniqueness lookup and the INSERT: the flush raises IntegrityError.
        monkeypatch.setattr(
            "web.routes.auth._unique_org_slug", lambda name: "org"
        )
        resp = client.post(
            "/auth/onboarding",
            data={
                "organization_name": "Racer Org",
                "team_name": "Partial Team",
            },
            follow_redirects=False,
        )
        assert resp.status_code == 200
        assert resp.status_code != 500
        # Rendering the onboarding template consumes the flash via base.html.
        assert b"could not be created" in resp.data, (
            "expected a clean validation/error message in the page"
        )

        db_session.expire_all()
        user = db_session.get(User, user.id)
        assert user.organization_id is None
        assert Organization.query.filter_by(slug="org").count() == 1
        assert Organization.query.filter_by(name="Racer Org").count() == 0
        assert Team.query.filter_by(name="Partial Team").count() == 0
        assert OrganizationMembership.query.filter_by(
            user_id=user.id
        ).count() == 0
        assert TeamAssignment.query.filter_by(user_id=user.id).count() == 0


# ---------------------------------------------------------------------------
# FB-02: teamless member redirect loop
# ---------------------------------------------------------------------------


class TestTeamlessAccess:
    def test_teamless_member_gets_403_not_self_redirect(
        self, client, db_session, default_org
    ):
        user = _make_user(
            db_session, "teamless", org_id=default_org.id, is_gm=False
        )
        _login_as(client, user.id)

        chain, resp = _follow_chain(client, "/")
        assert resp.status_code == 403
        assert [(path, code) for path, code, _ in chain] == [("/", 403)]
        assert resp.headers.get("Location") != "/"

        # The login redirect chain also terminates (never bounces / -> /).
        login_chain, login_resp = _follow_chain(client, "/auth/login")
        assert login_resp.status_code == 403
        paths = [path for path, _code, _loc in login_chain]
        assert len(paths) == len(set(paths)), f"redirect loop: {login_chain}"

        # Each request added at most its own flash (no runaway loop repeats).
        assert len(_flashes(client)) <= len(login_chain) + 1

    def test_stale_session_team_falls_back_to_assigned_team(
        self, client, db_session, default_org, default_team
    ):
        user = _make_user(
            db_session,
            "stale_fallback",
            org_id=default_org.id,
            team_id=default_team.id,
        )
        _login_as(client, user.id)
        with client.session_transaction() as sess:
            sess["current_team_id"] = 999999
            sess["current_team_name"] = "Gone Team"

        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 200
        with client.session_transaction() as sess:
            assert sess["current_team_id"] == default_team.id
            assert sess["current_team_name"] == default_team.name

    def test_stale_session_with_no_remaining_assignment_returns_403(
        self, client, db_session, default_org, default_team
    ):
        user = _make_user(
            db_session, "stale_revoked", org_id=default_org.id, is_gm=False
        )
        _login_as(client, user.id)
        with client.session_transaction() as sess:
            sess["current_team_id"] = default_team.id
            sess["current_team_name"] = default_team.name

        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 403
        with client.session_transaction() as sess:
            assert "current_team_id" not in sess
            assert "current_team_name" not in sess

    def test_unauthenticated_redirect_still_goes_to_landing(self, client):
        resp = client.get("/", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"] != "/"
        assert urlparse(resp.headers["Location"]).path == "/landing"
        assert client.get("/landing", follow_redirects=False).status_code == 200

    def test_login_disabled_allows_dashboard(self, monkeypatch):
        from web import create_app, db

        monkeypatch.setenv("DISABLE_AUTH", "1")
        disabled_app = create_app("testing")
        assert disabled_app.config.get("LOGIN_DISABLED") is True
        disabled_client = disabled_app.test_client()
        ctx = disabled_app.app_context()
        ctx.push()
        try:
            db.create_all()
            org = Organization(name="Dev Org", slug="dev-org")
            db.session.add(org)
            db.session.flush()
            team = Team(
                name="Dev Team", organization_id=org.id, slug="dev-team"
            )
            db.session.add(team)
            db.session.commit()
            with disabled_client.session_transaction() as sess:
                sess["current_team_id"] = team.id
                sess["current_team_name"] = team.name
            resp = disabled_client.get("/", follow_redirects=False)
            assert resp.status_code == 200
        finally:
            db.session.remove()
            db.drop_all()
            ctx.pop()


# ---------------------------------------------------------------------------
# FB-03: delete_team with team-owned child rows
# ---------------------------------------------------------------------------


def _child_tracked_championship(db, team_id):
    db.add(TrackedChampionship(team_id=team_id, display_name="Champ"))
    db.commit()


def _child_whatsapp_group(db, team_id):
    db.add(
        WhatsAppGroup(
            team_id=team_id, group_name="Squad", group_wa_id="12345@g.us"
        )
    )
    db.commit()


def _child_play(db, team_id):
    db.add(Play(team_id=team_id, name="Pick and roll"))
    db.commit()


def _child_play_type(db, team_id):
    db.add(PlayType(team_id=team_id, name="Offense"))
    db.commit()


def _child_lineup(db, team_id):
    db.add(
        Lineup(
            team_id=team_id,
            lineup_hash="lineup-hash-1",
            players=["A", "B", "C", "D", "E"],
        )
    )
    db.commit()


def _child_training_session(db, team_id):
    db.add(
        TrainingSession(
            team_id=team_id, title="Practice", session_date="2026-01-05"
        )
    )
    db.commit()


def _child_training_segment_template(db, team_id):
    db.add(
        TrainingSegmentTemplate(team_id=team_id, title="Warmup block")
    )
    db.commit()


def _child_development_goal(db, team_id):
    db.add(
        DevelopmentGoal(
            team_id=team_id,
            player_name="Prospect",
            metric="points",
            target=12.0,
        )
    )
    db.commit()


def _child_share_link(db, team_id):
    db.add(
        ShareLink(
            team_id=team_id,
            target_type="game",
            target_id=1,
            token="share-token-1",
        )
    )
    db.commit()


class TestDeleteTeamChildren:
    @pytest.mark.parametrize(
        "make_child",
        [
            pytest.param(_child_tracked_championship, id="tracked-championship"),
            pytest.param(_child_whatsapp_group, id="whatsapp-group"),
            pytest.param(_child_play, id="play"),
            pytest.param(_child_play_type, id="play-type"),
            pytest.param(_child_lineup, id="lineup"),
            pytest.param(_child_training_session, id="training-session"),
            pytest.param(
                _child_training_segment_template,
                id="training-segment-template",
            ),
            pytest.param(_child_development_goal, id="development-goal"),
            pytest.param(_child_share_link, id="share-link"),
        ],
    )
    def test_delete_team_with_child_is_blocked_not_500(
        self, admin_client, db_session, default_org, make_child
    ):
        team = Team(
            name="Child Team", organization_id=default_org.id, slug="child-team"
        )
        db_session.add(team)
        db_session.commit()
        team_id = team.id
        make_child(db_session, team_id)

        resp = admin_client.post(
            f"/teams/{team_id}/delete", follow_redirects=False
        )
        assert resp.status_code in (302, 303)
        assert resp.status_code != 500
        db_session.expire_all()
        assert Team.query.get(team_id) is not None
        assert any(
            "Cannot delete team" in message
            for message in _flashes(admin_client)
        )

    def test_delete_team_integrity_error_rolls_back_and_flashes(
        self, admin_client, db_session, default_org
    ):
        team = Team(
            name="Racing Team", organization_id=default_org.id, slug="racing-team"
        )
        db_session.add(team)
        db_session.commit()
        team_id = team.id

        with pytest.MonkeyPatch.context() as mp:
            def _boom():
                raise IntegrityError("DELETE FROM teams", {}, Exception("fk"))

            mp.setattr(main_routes.db.session, "commit", _boom)
            resp = admin_client.post(
                f"/teams/{team_id}/delete", follow_redirects=False
            )
        assert resp.status_code in (302, 303)
        assert resp.status_code != 500
        db_session.expire_all()
        assert Team.query.get(team_id) is not None
        assert any(
            "Cannot delete team" in message
            for message in _flashes(admin_client)
        )

    def test_delete_empty_team_still_works(
        self, admin_client, db_session, default_org
    ):
        team = Team(
            name="Empty Team", organization_id=default_org.id, slug="empty-team"
        )
        db_session.add(team)
        db_session.commit()
        team_id = team.id

        resp = admin_client.post(
            f"/teams/{team_id}/delete", follow_redirects=False
        )
        assert resp.status_code in (302, 303)
        db_session.expire_all()
        assert Team.query.get(team_id) is None
        assert any("deleted" in message for message in _flashes(admin_client))


# ---------------------------------------------------------------------------
# FB-04: delete_game with Possession and other derived rows
# ---------------------------------------------------------------------------


class TestDeleteGameWithPossessions:
    def test_delete_game_removes_possessions_and_derived_rows(
        self, admin_client, db_session, default_team
    ):
        game = Game(
            date="01-03-2024",
            opponent="Delete Me",
            team_score=60,
            opponent_score=50,
            result="W",
            game_type="Season",
            sort_date="2024-03-01",
            source="MANUAL",
            team_id=default_team.id,
        )
        db_session.add(game)
        db_session.flush()
        game_id = game.id

        e1 = GameEvent(
            game_id=game_id,
            event_type="SHOT_2PT",
            player_name="A",
            quarter=1,
            timestamp=1,
        )
        e2 = GameEvent(
            game_id=game_id,
            event_type="SHOT_2PT",
            player_name="A",
            quarter=1,
            timestamp=2,
        )
        stat = PlayerStat(
            game_id=game_id,
            player_name="A",
            minutes="20:00",
            points=2,
        )
        shot = ShotEvent(
            game_id=game_id,
            player_name="A",
            shot_type="2pt",
            result="made",
            points=2,
        )
        lineup = Lineup(
            team_id=default_team.id,
            lineup_hash="delete-game-lineup",
            players=["A", "B", "C", "D", "E"],
        )
        db_session.add_all([e1, e2, stat, shot, lineup])
        db_session.flush()
        segment = LineupSegment(
            game_id=game_id,
            start_timestamp=0,
            end_timestamp=100,
            quarter=1,
            players=["A", "B", "C", "D", "E"],
            lineup_hash="delete-game-lineup",
            lineup_id=lineup.id,
        )
        db_session.add(segment)
        db_session.flush()
        player_segment_stats = PlayerLineupStats(
            lineup_segment_id=segment.id, player_name="A", points=2
        )
        possession = Possession(
            game_id=game_id, start_event_id=e1.id, end_event_id=e2.id
        )
        db_session.add_all([player_segment_stats, possession])
        db_session.commit()
        lineup_id = lineup.id
        player_segment_stats_id = player_segment_stats.id
        possession_id = possession.id

        resp = admin_client.post(
            f"/game/{game_id}/delete", follow_redirects=False
        )
        assert resp.status_code in (302, 303)
        db_session.expire_all()
        assert db_session.get(Game, game_id) is None
        assert PlayerStat.query.filter_by(game_id=game_id).count() == 0
        assert ShotEvent.query.filter_by(game_id=game_id).count() == 0
        assert GameEvent.query.filter_by(game_id=game_id).count() == 0
        assert Possession.query.filter_by(game_id=game_id).count() == 0
        assert db_session.get(Possession, possession_id) is None
        assert LineupSegment.query.filter_by(game_id=game_id).count() == 0
        assert db_session.get(
            PlayerLineupStats, player_segment_stats_id
        ) is None
        assert db_session.get(Lineup, lineup_id) is None
        flashes = _flashes(admin_client)
        assert any("Deleted game" in message for message in flashes)
        assert not any("Error deleting game" in message for message in flashes)


# ---------------------------------------------------------------------------
# FB-05: season averages exclude DNP rows
# ---------------------------------------------------------------------------


def _make_game(db_session, team_id, sort_date, opponent):
    game = Game(
        date=sort_date,
        opponent=opponent,
        team_score=60,
        opponent_score=50,
        result="W",
        game_type="Season",
        sort_date=sort_date,
        source="MANUAL",
        team_id=team_id,
    )
    db_session.add(game)
    db_session.flush()
    return game


class TestSeasonAveragesExcludeDnp:
    def test_prior_dnp_row_excluded_from_averages_files(
        self, db_session, default_team
    ):
        g1 = _make_game(db_session, default_team.id, "2024-03-01", "Opp 1")
        g2 = _make_game(db_session, default_team.id, "2024-03-02", "Opp 2")
        g3 = _make_game(db_session, default_team.id, "2024-03-03", "Opp 3")
        db_session.add_all(
            [
                PlayerStat(
                    game_id=g1.id,
                    player_name="Avg Guy",
                    minutes="20:00",
                    points=20,
                    reb=4,
                    ast=2,
                    fgm=8,
                    fga=12,
                ),
                PlayerStat(
                    game_id=g2.id,
                    player_name="Avg Guy",
                    minutes="00:00",
                    points=0,
                    fgm=0,
                    fga=0,
                ),
            ]
        )
        db_session.commit()

        avg = _calculate_player_season_averages("Avg Guy", g3.id)
        assert avg["points"] == pytest.approx(20.0)
        assert avg["reb"] == pytest.approx(4.0)
        assert avg["ast"] == pytest.approx(2.0)
        assert avg["fgm"] == pytest.approx(8.0)
        assert avg["fga"] == pytest.approx(12.0)
        assert avg["fg_percent"] == pytest.approx(8 / 12 * 100)

    def test_only_dnp_prior_rows_return_zero_averages(
        self, db_session, default_team
    ):
        g1 = _make_game(db_session, default_team.id, "2024-03-01", "Opp 1")
        g2 = _make_game(db_session, default_team.id, "2024-03-02", "Opp 2")
        g3 = _make_game(db_session, default_team.id, "2024-03-03", "Opp 3")
        db_session.add_all(
            [
                PlayerStat(
                    game_id=g1.id,
                    player_name="Bench Guy",
                    minutes="00:00",
                    points=0,
                ),
                PlayerStat(
                    game_id=g2.id,
                    player_name="Bench Guy",
                    minutes="0",
                    points=0,
                ),
            ]
        )
        db_session.commit()

        avg = _calculate_player_season_averages("Bench Guy", g3.id)
        assert avg["points"] == 0.0
        assert avg["fg_percent"] == 0.0
        assert avg["fgm"] == 0.0


# ---------------------------------------------------------------------------
# FB-06: deleting a Player cleans up TrainingAttendance
# ---------------------------------------------------------------------------


class TestDeletePlayerTrainingAttendance:
    def test_admin_delete_player_removes_training_attendance(
        self, admin_client, db_session, default_team
    ):
        session = TrainingSession(
            team_id=default_team.id,
            title="Practice",
            session_date="2026-01-05",
        )
        db_session.add(session)
        db_session.flush()
        player = Player(
            team_id=default_team.id,
            name="Attendance Player",
            email="attendance.player@test.com",
        )
        db_session.add(player)
        db_session.flush()
        attendance = TrainingAttendance(
            session_id=session.id, player_id=player.id
        )
        db_session.add(attendance)
        db_session.commit()
        player_id = player.id
        attendance_id = attendance.id
        session_id = session.id

        resp = admin_client.post(
            f"/auth/players/{player_id}/delete", follow_redirects=False
        )
        assert resp.status_code in (302, 303)
        db_session.expire_all()
        assert db_session.get(Player, player_id) is None
        assert db_session.get(TrainingAttendance, attendance_id) is None
        assert TrainingAttendance.query.filter_by(
            session_id=session_id
        ).count() == 0
        # The training session itself is not owned by the player.
        assert db_session.get(TrainingSession, session_id) is not None
        assert any("deleted" in message for message in _flashes(admin_client))

    def test_gdpr_api_delete_player_removes_only_their_attendance(
        self, admin_client, db_session, default_team
    ):
        session = TrainingSession(
            team_id=default_team.id,
            title="Practice",
            session_date="2026-01-06",
        )
        db_session.add(session)
        db_session.flush()
        player = Player(
            team_id=default_team.id,
            name="Gdpr Player",
            email="gdpr.player@test.com",
        )
        other = Player(
            team_id=default_team.id,
            name="Other Player",
            email="other.player@test.com",
        )
        db_session.add_all([player, other])
        db_session.flush()
        attendance = TrainingAttendance(
            session_id=session.id, player_id=player.id
        )
        other_attendance = TrainingAttendance(
            session_id=session.id, player_id=other.id
        )
        db_session.add_all([attendance, other_attendance])
        db_session.commit()
        player_id = player.id
        other_id = other.id
        attendance_id = attendance.id
        other_attendance_id = other_attendance.id

        resp = admin_client.delete(f"/api/v1/players/{player_id}")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        db_session.expire_all()
        assert db_session.get(Player, player_id) is None
        assert db_session.get(TrainingAttendance, attendance_id) is None
        # Another player's attendance row in the same session is untouched.
        assert db_session.get(Player, other_id) is not None
        assert (
            db_session.get(TrainingAttendance, other_attendance_id)
            is not None
        )
