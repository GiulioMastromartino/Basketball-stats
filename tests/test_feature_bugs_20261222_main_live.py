"""Regression tests for FB-19..FB-23 (halftime, live-v2, admin, notify, season)."""

import json

import pytest

from core.halftime_summary import build_halftime_summary
from core.models import (
    AdminAudit,
    Game,
    GameEvent,
    Organization,
    OrganizationMembership,
    Player,
    PlayerStat,
    Season,
    ShotEvent,
    SystemSetting,
    Team,
    TeamAssignment,
    User,
    db,
)


# ---------------------------------------------------------------------------
# FB-19: halftime summary canonical shot sources
# ---------------------------------------------------------------------------


def test_halftime_collects_all_canonical_shot_events():
    payload = {
        "opponent": "Rivals",
        "team_score": 4,
        "opp_score": 0,
        "player_stats": {"Anna": {"points": 4}},
        "game_events": [
            {"event_type": "SHOT_2PT", "player_name": "Anna",
             "shot_attempt": "made", "quarter": 1, "team": "HOME",
             "x_loc": 250, "y_loc": 100},
            {"event_type": "SHOT_2PT", "player_name": "Anna",
             "shot_attempt": "made", "quarter": 1, "team": "HOME",
             "x_loc": 260, "y_loc": 110},
        ],
    }
    summary = build_halftime_summary(payload)

    assert len(summary["shot_maps"]["team"]) == 2
    assert summary["team_shooting"]["fga"] == 2
    assert summary["team_shooting"]["fgm"] == 2
    assert summary["quarterly_stats"]["1"]["fga"] == 2
    assert summary["quarterly_stats"]["1"]["fgm"] == 2


def test_halftime_canonical_shots_take_precedence_over_legacy_locations():
    payload = {
        "opponent": "Rivals",
        "team_score": 5,
        "opp_score": 0,
        "player_stats": {"Anna": {"points": 5}},
        "game_events": [
            {"event_type": "SHOT_2PT", "player_name": "Anna",
             "shot_attempt": "made", "quarter": 1, "team": "HOME"},
            {"event_type": "SHOT_3PT", "player_name": "Anna",
             "shot_attempt": "made", "quarter": 1, "team": "HOME"},
        ],
        # Stale duplicate locations must not be used when canonical rows exist.
        "shot_locations": [
            {"shooter": "Anna", "type": "2pt", "result": "missed",
             "points": 0, "quarter": 1},
        ],
    }
    summary = build_halftime_summary(payload)

    team_shots = summary["shot_maps"]["team"]
    assert len(team_shots) == 2
    assert [s["type"] for s in team_shots] == ["2pt", "3pt"]
    assert all(s["made"] for s in team_shots)
    assert summary["team_shooting"]["fga"] == 2
    assert summary["team_shooting"]["fgm"] == 2
    assert summary["quarterly_stats"]["1"]["fga"] == 2
    assert summary["quarterly_stats"]["1"]["pts"] == 5


def test_halftime_shot_events_only_quarterly_stats():
    payload = {
        "player_stats": {"A": {"points": 2}},
        "game_events": [],
        "shot_events": [
            {"player_name": "A", "shot_type": "2pt", "result": "made",
             "points": 2, "quarter": 1},
        ],
    }
    summary = build_halftime_summary(payload)

    assert summary["team_shooting"]["fga"] == 1
    assert summary["quarterly_stats"]["1"]["fga"] == 1
    assert summary["quarterly_stats"]["1"]["fgm"] == 1
    assert summary["quarterly_stats"]["1"]["pts"] == 2


# ---------------------------------------------------------------------------
# FB-20: live-v2 canonical shot outcome persists
# ---------------------------------------------------------------------------


def _live_payload(game_id, **overrides):
    payload = {
        "game_id": game_id,
        "event_type": "SHOT_2PT",
        "player_name": "John Doe",
        "team": "HOME",
        "period": 1,
        "clock": "09:30",
        "points": 2,
        "client_event_id": "fb20-canon-1",
    }
    payload.update(overrides)
    return payload


class TestLiveV2CanonicalOutcome:
    def test_canonical_shot_2pt_made(self, auth_client, sample_game):
        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(sample_game.id, shot_attempt="made"),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.event_type == "SHOT_2PT"
        assert event.shot_attempt == "made"
        shot = ShotEvent.query.filter_by(game_id=sample_game.id).one()
        assert shot.result == "made"
        assert shot.points == 2

    def test_canonical_shot_2pt_missed(self, auth_client, sample_game):
        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                shot_attempt="missed",
                points=2,
                client_event_id="fb20-canon-miss",
            ),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.shot_attempt == "missed"
        shot = ShotEvent.query.filter_by(game_id=sample_game.id).one()
        assert shot.result == "missed"
        assert shot.points == 0

    def test_canonical_shot_reads_result_and_made_fields(
        self, auth_client, sample_game
    ):
        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                event_type="SHOT_3PT",
                result="made",
                points=None,
                client_event_id="fb20-result",
            ),
        )
        assert resp.status_code == 201
        shot = ShotEvent.query.filter_by(game_id=sample_game.id).one()
        assert shot.shot_type == "3pt"
        assert shot.result == "made"
        assert shot.points == 3

        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                made=False,
                points=2,
                client_event_id="fb20-made-false",
            ),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.shot_attempt == "missed"

    def test_ft_shorthand_and_explicit_outcome(self, auth_client, sample_game):
        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                event_type="FT",
                shot_attempt="made",
                points=1,
                client_event_id="fb20-ft-made",
            ),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.event_type == "FT_MADE"
        assert event.shot_attempt == "made"
        shot = ShotEvent.query.filter_by(game_id=sample_game.id).one()
        assert shot.shot_type == "ft"
        assert shot.result == "made"
        assert shot.points == 1

        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                event_type="FT",
                shot_attempt="missed",
                points=1,
                client_event_id="fb20-ft-miss",
            ),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.event_type == "FT_MISS"
        assert event.shot_attempt == "missed"
        shots = ShotEvent.query.filter_by(game_id=sample_game.id).order_by(
            ShotEvent.id
        ).all()
        assert shots[1].result == "missed"
        assert shots[1].points == 0

        # Existing shorthand actions still work.
        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                event_type="FT MADE",
                points=1,
                client_event_id="fb20-ft-shorthand-made",
            ),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.event_type == "FT_MADE"
        assert event.shot_attempt == "made"

        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id,
                event_type="FT",
                client_event_id="fb20-ft-default",
            ),
        )
        assert resp.status_code == 201
        event = GameEvent.query.get(json.loads(resp.data)["id"])
        assert event.event_type == "FT_MISS"
        assert event.shot_attempt == "missed"

    def test_invalid_shot_outcome_rejected(self, auth_client, sample_game):
        resp = auth_client.post(
            "/api/live-v2/events",
            json=_live_payload(
                sample_game.id, shot_attempt="sideways",
                client_event_id="fb20-invalid",
            ),
        )
        assert resp.status_code == 400
        assert GameEvent.query.filter_by(game_id=sample_game.id).count() == 0


# ---------------------------------------------------------------------------
# FB-21: admin authority only counts GM memberships
# ---------------------------------------------------------------------------


class TestAdminGmAuthority:
    def _plain_membership_org(self, db_session, admin_user):
        other = Organization(name="Plain Org", slug="plain-org")
        db_session.add(other)
        db_session.flush()
        db_session.add(OrganizationMembership(
            user_id=admin_user.id, organization_id=other.id, is_gm=False
        ))
        db_session.commit()
        return other

    def test_plain_membership_org_not_deletable(
        self, admin_client, db_session, admin_user
    ):
        other = self._plain_membership_org(db_session, admin_user)
        resp = admin_client.post(
            f"/orgs/{other.id}/delete", follow_redirects=True
        )
        assert resp.status_code == 200
        assert Organization.query.get(other.id) is not None

    def test_team_not_transferable_to_plain_membership_org(
        self, admin_client, db_session, admin_user, default_team
    ):
        other = self._plain_membership_org(db_session, admin_user)
        original_org_id = default_team.organization_id
        resp = admin_client.post(
            f"/teams/{default_team.id}/transfer",
            data={"organization_id": other.id}, follow_redirects=True,
        )
        assert resp.status_code == 200
        db_session.expire_all()
        assert Team.query.get(default_team.id).organization_id == original_org_id

    def test_audit_entries_of_plain_membership_org_hidden(
        self, admin_client, db_session, admin_user, default_org
    ):
        other = self._plain_membership_org(db_session, admin_user)
        db_session.add(AdminAudit(
            actor_id=admin_user.id, organization_id=default_org.id,
            action="test", summary="fb21-own-org-entry",
        ))
        db_session.add(AdminAudit(
            actor_id=admin_user.id, organization_id=other.id,
            action="test", summary="fb21-plain-org-entry",
        ))
        db_session.commit()
        resp = admin_client.get("/admin/activity")
        assert resp.status_code == 200
        assert b"fb21-own-org-entry" in resp.data
        assert b"fb21-plain-org-entry" not in resp.data


# ---------------------------------------------------------------------------
# FB-22: notification and season-average scoping
# ---------------------------------------------------------------------------


class TestNotificationAndAveragesScoping:
    def _setup_orgs(self, db_session, default_org, default_team):
        org_b = Organization(name="Other Org", slug="other-org-fb22")
        db_session.add(org_b)
        db_session.flush()
        team_b = Team(name="Team B", organization_id=org_b.id, slug="team-b")
        db_session.add(team_b)
        db_session.flush()

        gm_a = User(username="fb22_gm_a", email="fb22_gm_a@test.com",
                    organization_id=default_org.id)
        gm_a.set_password("password123")
        db_session.add(gm_a)
        db_session.flush()
        db_session.add(OrganizationMembership(
            user_id=gm_a.id, organization_id=default_org.id, is_gm=True
        ))

        member_a = User(username="fb22_member_a", email="fb22_member_a@test.com",
                        organization_id=default_org.id)
        member_a.set_password("password123")
        db_session.add(member_a)
        db_session.flush()
        db_session.add(OrganizationMembership(
            user_id=member_a.id, organization_id=default_org.id, is_gm=False
        ))

        member_b = User(username="fb22_member_b", email="fb22_member_b@test.com",
                        organization_id=org_b.id)
        member_b.set_password("password123")
        db_session.add(member_b)
        db_session.flush()
        db_session.add(OrganizationMembership(
            user_id=member_b.id, organization_id=org_b.id, is_gm=False
        ))
        db_session.commit()
        return org_b, team_b, gm_a, member_a, member_b

    def test_notifications_scoped_to_game_org_and_team(
        self, db_session, default_org, default_team, monkeypatch
    ):
        _, team_b, _, member_a, member_b = self._setup_orgs(
            db_session, default_org, default_team
        )
        db_session.add(Player(
            name="John Doe", email="jd_team_b@test.com", active=True,
            team_id=team_b.id,
        ))
        db_session.commit()

        game = Game(
            team_id=default_team.id, date="10-01-2026", opponent="Current",
            team_score=80, opponent_score=70, result="W",
            game_type="Season", sort_date="2026-01-10", source="MANUAL",
        )
        db_session.add(game)
        db_session.flush()
        db_session.add(PlayerStat(
            game_id=game.id, player_name="John Doe", minutes="30:00",
            points=10, fgm=4, fga=8,
        ))
        SystemSetting.set_value("notify_game_added", "true", "")
        SystemSetting.set_value("send_player_reports", "true", "")
        db_session.commit()

        import web.routes.main as main_mod

        notified_users = []
        notified_players = []
        monkeypatch.setattr(
            main_mod, "notify_game",
            lambda users, g, **kw: notified_users.extend(users),
        )
        monkeypatch.setattr(
            main_mod, "notify_player_performance",
            lambda player, name, g, stats, avg: notified_players.append(player),
        )

        main_mod._notify_users_game_saved(game)

        assert [u.id for u in notified_users] == [member_a.id]
        assert member_b.id not in [u.id for u in notified_users]
        assert notified_players == []

    def test_season_averages_scoped_to_same_team_and_season(
        self, db_session, default_org, default_team
    ):
        import web.routes.main as main_mod

        _, team_b, _, _, _ = self._setup_orgs(
            db_session, default_org, default_team
        )
        season = Season(
            team_id=default_team.id, name="2025/26",
            start_date="2025-09-01", end_date="2026-06-30", is_active=True,
        )
        other_season = Season(
            team_id=default_team.id, name="2024/25",
            start_date="2024-09-01", end_date="2025-06-30",
        )
        db_session.add_all([season, other_season])
        db_session.flush()

        def make_game(team, sort_date, season_id=None, points=0):
            game = Game(
                team_id=team.id, date=sort_date, opponent=f"Opp {sort_date}",
                team_score=80, opponent_score=70, result="W",
                game_type="Season", sort_date=sort_date, source="MANUAL",
                season_id=season_id,
            )
            db_session.add(game)
            db_session.flush()
            db_session.add(PlayerStat(
                game_id=game.id, player_name="John Doe", minutes="30:00",
                points=points, fgm=4, fga=8,
            ))
            db_session.flush()
            return game

        # Other team's prior game: must not leak in.
        make_game(team_b, "2025-12-01", points=50)
        # Same team, other season: must not leak in.
        make_game(default_team, "2025-11-01", season_id=other_season.id,
                  points=30)
        # Same team + season, prior: counts.
        make_game(default_team, "2026-01-01", season_id=season.id, points=10)
        # Same team + season but later date with a lower id than current:
        # must be excluded by sort_date, not included by Game.id ordering.
        make_game(default_team, "2026-03-01", season_id=season.id, points=100)
        current = make_game(default_team, "2026-02-01",
                            season_id=season.id, points=20)
        db_session.commit()

        avg = main_mod._calculate_player_season_averages("John Doe", current.id)
        assert avg["points"] == 10.0

    def test_season_averages_zero_when_only_other_team_history(
        self, db_session, default_org, default_team
    ):
        import web.routes.main as main_mod

        _, team_b, _, _, _ = self._setup_orgs(
            db_session, default_org, default_team
        )
        other_game = Game(
            team_id=team_b.id, date="01-01-2026", opponent="Other",
            team_score=120, opponent_score=60, result="W",
            game_type="Season", sort_date="2026-01-01", source="MANUAL",
        )
        db_session.add(other_game)
        db_session.flush()
        db_session.add(PlayerStat(
            game_id=other_game.id, player_name="John Doe", minutes="30:00",
            points=50, fgm=20, fga=30,
        ))
        current = Game(
            team_id=default_team.id, date="10-01-2026", opponent="Current",
            team_score=80, opponent_score=70, result="W",
            game_type="Season", sort_date="2026-01-10", source="MANUAL",
        )
        db_session.add(current)
        db_session.flush()
        db_session.add(PlayerStat(
            game_id=current.id, player_name="John Doe", minutes="30:00",
            points=10, fgm=4, fga=8,
        ))
        db_session.commit()

        avg = main_mod._calculate_player_season_averages("John Doe", current.id)
        assert avg["points"] == 0.0


# ---------------------------------------------------------------------------
# FB-23: switching team/org resets stale season selection
# ---------------------------------------------------------------------------


def _live_save_payload(opponent="Season Reset Opp", date="2024-03-10"):
    return {
        "date": date,
        "opponent": opponent,
        "team_score": 75,
        "opponent_score": 68,
        "game_type": "Season",
        "player_stats": {
            "John Doe": {
                "points": 18, "fgm": 7, "fga": 14, "tpm": 2, "tpa": 5,
                "ftm": 2, "fta": 3, "oreb": 1, "dreb": 4, "ast": 3,
                "stl": 2, "blk": 1, "tov": 2, "pf": 3, "plus_minus": 8,
                "minutes": "24:30",
            }
        },
    }


class TestSeasonResetOnTeamSwitch:
    def test_switch_team_clears_stale_season_for_save(
        self, auth_client, db_session, default_org, default_team, editor_user
    ):
        team_b = Team(
            name="Team B", organization_id=default_org.id, slug="season-team-b"
        )
        db_session.add(team_b)
        db_session.flush()
        db_session.add(TeamAssignment(
            user_id=editor_user.id, team_id=team_b.id, is_coach=False
        ))
        season = Season(
            team_id=default_team.id, name="2025/26",
            start_date="2025-09-01", end_date="2026-06-30", is_active=True,
        )
        db_session.add(season)
        db_session.commit()

        resp = auth_client.get(f"/season/switch?season={season.id}")
        assert resp.status_code == 302
        with auth_client.session_transaction() as sess:
            assert sess.get("current_season_id") == season.id

        resp = auth_client.post(
            "/switch-team", data={"team_id": team_b.id}
        )
        assert resp.status_code == 302
        with auth_client.session_transaction() as sess:
            assert sess.get("current_team_id") == team_b.id
            assert sess.get("current_season_id") not in (season.id,)

        resp = auth_client.post(
            "/live-game/save", json=_live_save_payload(),
            content_type="application/json",
        )
        assert resp.status_code == 201, resp.get_data(as_text=True)

    def test_switch_org_clears_stale_season_for_save(
        self, auth_client, db_session, default_org, default_team, editor_user
    ):
        org_b = Organization(name="Org B", slug="season-org-b")
        db_session.add(org_b)
        db_session.flush()
        team_b = Team(name="Org B Team", organization_id=org_b.id,
                      slug="season-org-b-team")
        db_session.add(team_b)
        db_session.flush()
        db_session.add(OrganizationMembership(
            user_id=editor_user.id, organization_id=org_b.id, is_gm=False
        ))
        db_session.add(TeamAssignment(
            user_id=editor_user.id, team_id=team_b.id, is_coach=False
        ))
        season = Season(
            team_id=default_team.id, name="2025/26",
            start_date="2025-09-01", end_date="2026-06-30", is_active=True,
        )
        db_session.add(season)
        db_session.commit()

        resp = auth_client.get(f"/season/switch?season={season.id}")
        assert resp.status_code == 302
        assert auth_client.post(
            "/switch-org", data={"org_id": org_b.id}
        ).status_code == 302
        with auth_client.session_transaction() as sess:
            assert sess.get("current_team_id") == team_b.id
            assert sess.get("current_season_id") not in (season.id,)

        resp = auth_client.post(
            "/live-game/save", json=_live_save_payload(opponent="Org Switch Opp"),
            content_type="application/json",
        )
        assert resp.status_code == 201, resp.get_data(as_text=True)


class TestAuditorReadOnlyOrgScope:
    """Auditors keep read-only visibility of their membership organizations."""

    def _login_auditor(self, client, db_session, default_org, default_team,
                       username="fb21_auditor"):
        auditor = User(
            username=username, email=f"{username}@test.com",
            organization_id=default_org.id, is_auditor=True,
        )
        auditor.set_password("password123")
        db_session.add(auditor)
        db_session.flush()
        db_session.add(OrganizationMembership(
            user_id=auditor.id, organization_id=default_org.id, is_gm=False
        ))
        db_session.commit()
        with client.session_transaction() as sess:
            sess["_user_id"] = str(auditor.id)
            sess["_fresh"] = True
            sess["current_team_id"] = default_team.id
            sess["current_team_name"] = default_team.name
        return auditor

    def test_auditor_admin_panel_shows_own_org_and_team(
        self, client, db_session, default_org, default_team
    ):
        self._login_auditor(client, db_session, default_org, default_team)
        resp = client.get("/admin")
        assert resp.status_code == 200
        assert default_org.name.encode() in resp.data
        assert default_team.name.encode() in resp.data

    def test_auditor_activity_shows_own_org_entries(
        self, client, db_session, default_org, default_team
    ):
        auditor = self._login_auditor(
            client, db_session, default_org, default_team,
            username="fb21_auditor_activity",
        )
        db_session.add(AdminAudit(
            actor_id=auditor.id, organization_id=default_org.id,
            action="test", summary="auditor-own-org-entry",
        ))
        db_session.commit()
        resp = client.get("/admin/activity")
        assert resp.status_code == 200
        assert b"auditor-own-org-entry" in resp.data

    def test_auditor_can_export_own_org_bundle(
        self, client, db_session, default_org, default_team
    ):
        self._login_auditor(
            client, db_session, default_org, default_team,
            username="fb21_auditor_export",
        )
        resp = client.get(f"/admin/orgs/export?org_id={default_org.id}")
        assert resp.status_code == 200
        payload = json.loads(resp.data)
        assert [o["name"] for o in payload["organizations"]] == [default_org.name]
