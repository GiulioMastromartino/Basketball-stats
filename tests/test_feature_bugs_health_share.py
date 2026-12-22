"""Regression tests for FB-14 (sync probe), FB-15 (parent digest), FB-16
(share-link role check)."""

from datetime import datetime, timedelta

import pytest

from core.models import (
    Game,
    OrganizationMembership,
    PlayerStat,
    ShareLink,
    Team,
    TeamAssignment,
    User,
)


# ---------------------------------------------------------------------------
# FB-14: GET /health/sync monitor probe
# ---------------------------------------------------------------------------


def _pin_sidecar(tmp_path, monkeypatch):
    from core import external_store as store

    monkeypatch.setenv("EXT_CACHE_PATH", str(tmp_path / "sidecar.db"))
    return store


def _unconfigure_whatsapp(client):
    client.application.config.update(
        EVOLUTION_API_URL="", EVOLUTION_API_KEY="")


class TestHealthSyncProbe:
    def test_empty_sidecar_is_ok_and_includes_whatsapp(
            self, client, tmp_path, monkeypatch):
        _pin_sidecar(tmp_path, monkeypatch)
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")  # no login required
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok"
        assert data["whatsapp"] == "unknown"
        assert data["count"] == 0
        assert set(data) == {"status", "whatsapp", "count"}

    def test_fresh_championship_is_ok(self, client, tmp_path, monkeypatch):
        store = _pin_sidecar(tmp_path, monkeypatch)
        conn = store.connect()
        try:
            champ_id = store.upsert_championship(
                conn, provider="fip_api", comitato="C", campionato="A",
                display_name="Fresh Champ")
            store.touch_checked(conn, champ_id)
            store.log_sync(conn, champ_id, fetched=2, added=1)
        finally:
            conn.close()
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["status"] == "ok"
        assert data["count"] == 1
        assert "championships" not in data
        assert "Fresh Champ" not in resp.get_data(as_text=True)

    def test_stale_championship_is_503_stale(
            self, client, tmp_path, monkeypatch):
        store = _pin_sidecar(tmp_path, monkeypatch)
        conn = store.connect()
        try:
            store.upsert_championship(
                conn, provider="fip_api", comitato="C", campionato="A",
                display_name="Stale Champ")
            conn.execute(
                "UPDATE ext_championships SET last_checked="
                "'2000-01-01T00:00:00' WHERE display_name='Stale Champ'")
            conn.commit()
        finally:
            conn.close()
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["status"] == "stale"
        assert data["whatsapp"] == "unknown"
        assert data["count"] == 1
        assert "championships" not in data
        raw = resp.get_data(as_text=True)
        assert "Stale Champ" not in raw
        assert "last_checked" not in raw

    def test_recent_sync_error_is_503_stale(
            self, client, tmp_path, monkeypatch):
        store = _pin_sidecar(tmp_path, monkeypatch)
        conn = store.connect()
        try:
            champ_id = store.upsert_championship(
                conn, provider="fip_api", comitato="C", campionato="A",
                display_name="Erroring Champ")
            store.touch_checked(conn, champ_id)
            store.log_sync(conn, champ_id, error="upstream timeout")
        finally:
            conn.close()
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["status"] == "stale"
        assert data["count"] == 1
        assert "championships" not in data
        raw = resp.get_data(as_text=True)
        assert "upstream timeout" not in raw
        assert "recent_errors" not in raw
        assert "Erroring Champ" not in raw

    def test_snapshot_error_is_503_unknown(self, client, monkeypatch):
        def _boom():
            return {"error": "sidecar unavailable: /secret/path nope",
                    "championships": []}

        monkeypatch.setattr("core.sync_diff.sync_health_snapshot", _boom)
        _unconfigure_whatsapp(client)
        resp = client.get("/health/sync")
        assert resp.status_code == 503
        data = resp.get_json()
        assert data["status"] == "unknown"
        assert data["whatsapp"] == "unknown"
        assert data["count"] == 0
        assert "error" not in data
        assert "championships" not in data
        raw = resp.get_data(as_text=True)
        assert "sidecar unavailable" not in raw
        assert "/secret/path" not in raw

    def test_reports_whatsapp_connection_state(
            self, client, tmp_path, monkeypatch, mocker):
        from core.services import whatsapp_service

        _pin_sidecar(tmp_path, monkeypatch)
        mocker.patch.object(whatsapp_service, "get_connection_state",
                            return_value="open")
        resp = client.get("/health/sync")
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["whatsapp"] == "open"
        assert "championships" not in data


# ---------------------------------------------------------------------------
# FB-15: parent_digest template context
# ---------------------------------------------------------------------------


def _add_game(db_session, team, *, opponent, result, team_score,
              opponent_score, sort_date):
    game = Game(
        date=sort_date, opponent=opponent, team_score=team_score,
        opponent_score=opponent_score, result=result, game_type="Season",
        sort_date=sort_date, source="MANUAL", team_id=team.id,
    )
    db_session.add(game)
    db_session.commit()
    return game


def _add_stat(db_session, game, player_name, points):
    stat = PlayerStat(game_id=game.id, player_name=player_name,
                      points=points, minutes="20:00")
    db_session.add(stat)
    db_session.commit()
    return stat


class TestParentDigestPreview:
    def test_parent_digest_renders_team_stats(
            self, admin_client, db_session, default_org, default_team):
        g1 = _add_game(db_session, default_team, opponent="Rivals",
                       result="W", team_score=80, opponent_score=70,
                       sort_date="2024-01-01")
        g2 = _add_game(db_session, default_team, opponent="Others",
                       result="L", team_score=65, opponent_score=70,
                       sort_date="2024-01-08")
        # Player A: 20 & 10 -> 15.0 PPG; Player B: 12 & 14 -> 13.0 PPG.
        _add_stat(db_session, g1, "Player A", 20)
        _add_stat(db_session, g1, "Player B", 12)
        _add_stat(db_session, g2, "Player A", 10)
        _add_stat(db_session, g2, "Player B", 14)

        other_team = Team(name="Other Team", organization_id=default_org.id,
                          slug="other-digest-team")
        db_session.add(other_team)
        db_session.commit()
        g_other = _add_game(db_session, other_team, opponent="X", result="W",
                            team_score=100, opponent_score=50,
                            sort_date="2024-01-02")
        _add_stat(db_session, g_other, "Other Star", 50)

        resp = admin_client.post(
            "/share/comms-preview",
            json={"template": "parent_digest", "game_id": g1.id})
        assert resp.status_code == 200
        text = resp.get_json()["text"]
        assert "{{" not in text
        assert "Test Team" in text
        assert "Games: 2" in text
        assert "(1W-1L)" in text
        assert "Top scorer: Player A (15.0 PPG)" in text
        assert "Other Star" not in text
        assert "Other Team" not in text


# ---------------------------------------------------------------------------
# FB-16: share link mutations are GM/coach-only
# ---------------------------------------------------------------------------


def _make_member(db_session, org, team, username, *, is_gm=False,
                 is_coach=False, is_auditor=False):
    user = User(username=username, email=f"{username}@t.com",
                organization_id=org.id, is_auditor=is_auditor)
    user.set_password("pw123456")
    db_session.add(user)
    db_session.flush()
    db_session.add(OrganizationMembership(
        user_id=user.id, organization_id=org.id, is_gm=is_gm))
    db_session.add(TeamAssignment(
        user_id=user.id, team_id=team.id, is_coach=is_coach))
    db_session.commit()
    return user


def _login_as(client, user, team):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True
        sess["current_team_id"] = team.id
        sess["current_team_name"] = team.name


def _seed_share_link(db_session, team, game, user=None):
    link = ShareLink(
        team_id=team.id, target_type="game", target_id=game.id,
        token="fb16-existing-token", expires_at=datetime.utcnow()
        + timedelta(days=7), revoked=False,
        created_by=user.id if user else None,
    )
    db_session.add(link)
    db_session.commit()
    return link


class TestShareRoleCheck:
    def test_editor_cannot_create_or_revoke_share_link(
            self, auth_client, db_session, editor_user, default_team):
        game = _add_game(db_session, default_team, opponent="Rivals",
                         result="W", team_score=80, opponent_score=70,
                         sort_date="2024-01-01")
        resp = auth_client.post(
            "/share", json={"target_type": "game", "target_id": game.id})
        assert resp.status_code == 403
        assert resp.get_json()["error"] == "Coach or GM access required"
        assert ShareLink.query.count() == 0

        link = _seed_share_link(db_session, default_team, game, editor_user)
        resp = auth_client.delete(f"/share/{link.id}")
        assert resp.status_code == 403
        assert resp.get_json()["error"] == "Coach or GM access required"
        assert ShareLink.query.get(link.id).revoked is False

    def test_auditor_still_blocked_from_share_mutations(
            self, client, db_session, default_org, default_team):
        game = _add_game(db_session, default_team, opponent="Rivals",
                         result="W", team_score=80, opponent_score=70,
                         sort_date="2024-01-01")
        auditor = _make_member(
            db_session, default_org, default_team, "fb16_auditor",
            is_coach=True, is_auditor=True)
        _login_as(client, auditor, default_team)
        resp = client.post(
            "/share", json={"target_type": "game", "target_id": game.id})
        assert resp.status_code == 403
        assert "read-only" in resp.get_json()["error"]
        assert ShareLink.query.count() == 0

        link = _seed_share_link(db_session, default_team, game, auditor)
        resp = client.delete(f"/share/{link.id}")
        assert resp.status_code == 403
        assert ShareLink.query.get(link.id).revoked is False

    def test_non_gm_coach_can_create_and_revoke(
            self, client, db_session, default_org, default_team):
        game = _add_game(db_session, default_team, opponent="Rivals",
                         result="W", team_score=80, opponent_score=70,
                         sort_date="2024-01-01")
        coach = _make_member(
            db_session, default_org, default_team, "fb16_coach",
            is_gm=False, is_coach=True)
        _login_as(client, coach, default_team)
        resp = client.post(
            "/share", json={"target_type": "game", "target_id": game.id})
        assert resp.status_code == 201
        link_id = resp.get_json()["id"]
        resp = client.delete(f"/share/{link_id}")
        assert resp.status_code == 200
        assert ShareLink.query.get(link_id).revoked is True

    def test_gm_can_create_and_revoke(
            self, admin_client, db_session, default_team):
        game = _add_game(db_session, default_team, opponent="Rivals",
                         result="W", team_score=80, opponent_score=70,
                         sort_date="2024-01-01")
        resp = admin_client.post(
            "/share", json={"target_type": "game", "target_id": game.id})
        assert resp.status_code == 201
        link_id = resp.get_json()["id"]
        resp = admin_client.delete(f"/share/{link_id}")
        assert resp.status_code == 200
        assert ShareLink.query.get(link_id).revoked is True

    def test_role_query_db_error_is_not_masked_as_403(
            self, auth_client, db_session, default_team, monkeypatch):
        game = _add_game(db_session, default_team, opponent="Rivals",
                         result="W", team_score=80, opponent_score=70,
                         sort_date="2024-01-01")

        class _FailingQuery:
            @staticmethod
            def filter_by(*args, **kwargs):
                raise RuntimeError("database unavailable")

        class _FailingTeamAssignment:
            query = _FailingQuery()

        monkeypatch.setattr(
            "web.routes.share.TeamAssignment", _FailingTeamAssignment)
        with pytest.raises(RuntimeError, match="database unavailable"):
            auth_client.post(
                "/share", json={"target_type": "game", "target_id": game.id})
        assert ShareLink.query.count() == 0

    def test_login_disabled_allows_share_mutation(
            self, client, db_session, default_team):
        game = _add_game(db_session, default_team, opponent="Rivals",
                         result="W", team_score=80, opponent_score=70,
                         sort_date="2024-01-01")
        client.application.config["LOGIN_DISABLED"] = True
        with client.session_transaction() as sess:
            sess["current_team_id"] = default_team.id
        resp = client.post(
            "/share", json={"target_type": "game", "target_id": game.id})
        assert resp.status_code == 201
        link_id = resp.get_json()["id"]
        resp = client.delete(f"/share/{link_id}")
        assert resp.status_code == 200
        assert ShareLink.query.get(link_id).revoked is True
