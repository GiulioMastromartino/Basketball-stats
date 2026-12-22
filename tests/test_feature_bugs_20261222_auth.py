"""Regression tests for FB-01/FB-02 (20261222):

- FB-01: A GM must not update/delete a Player belonging to another org.
- FB-02: WhatsApp group toggle/delete must be scoped to the team in the URL.

In LOGIN_DISABLED dev mode the existing behaviour is preserved via
``require_own_org`` (no-op when auth is disabled).
"""

import pytest

from core.models import (
    Organization,
    OrganizationMembership,
    Player,
    Team,
    TeamAssignment,
    User,
    WhatsAppGroup,
)


def _make_other_org_team(db_session):
    other_org = Organization(name="Other Org", slug="other-org")
    db_session.add(other_org)
    db_session.flush()
    other_team = Team(
        name="Other Team", organization_id=other_org.id, slug="other-team"
    )
    db_session.add(other_team)
    db_session.commit()
    return other_org, other_team


def _make_player(db_session, team_id, name, email=None, active=True):
    player = Player(
        name=name,
        email=email or f"{name.lower().replace(' ', '.')}@test.com",
        active=active,
        team_id=team_id,
    )
    db_session.add(player)
    db_session.commit()
    return player


# ---------------------------------------------------------------------------
# FB-01 — Player update/delete must stay within the GM's organization
# ---------------------------------------------------------------------------


def test_cross_org_gm_cannot_update_foreign_player(
    admin_client, db_session, default_org, default_team
):
    _, other_team = _make_other_org_team(db_session)
    foreign_player = _make_player(
        db_session, other_team.id, "Foreign Player",
        email="foreign@other.com", active=True,
    )
    pid = foreign_player.id

    resp = admin_client.post(
        f"/auth/players/{pid}/update",
        data={
            "update_email": "true",
            "email": "hijacked@evil.com",
            "update_active": "true",
            # omit "active" -> would deactivate the player
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302

    db_session.expire_all()
    player = Player.query.get(pid)
    assert player is not None
    assert player.email == "foreign@other.com"
    assert player.active is True
    assert player.team_id == other_team.id


def test_cross_org_gm_cannot_delete_foreign_player(
    admin_client, db_session, default_org, default_team
):
    _, other_team = _make_other_org_team(db_session)
    foreign_player = _make_player(
        db_session, other_team.id, "Delete Me", active=True,
    )
    pid = foreign_player.id

    resp = admin_client.post(
        f"/auth/players/{pid}/delete", follow_redirects=False
    )
    assert resp.status_code == 302

    db_session.expire_all()
    assert Player.query.get(pid) is not None


def test_own_org_gm_can_update_and_delete_player(
    admin_client, db_session, default_team
):
    player = _make_player(
        db_session, default_team.id, "Own Player",
        email="own@test.com", active=True,
    )
    pid = player.id

    resp = admin_client.post(
        f"/auth/players/{pid}/update",
        data={
            "update_email": "true",
            "email": "updated@test.com",
            "update_active": "true",
            "active": "on",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db_session.expire_all()
    updated = Player.query.get(pid)
    assert updated.email == "updated@test.com"
    assert updated.active is True

    resp = admin_client.post(
        f"/auth/players/{pid}/update",
        data={"update_active": "true"},  # no active -> deactivate
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db_session.expire_all()
    assert Player.query.get(pid).active is False

    resp = admin_client.post(
        f"/auth/players/{pid}/delete", follow_redirects=False
    )
    assert resp.status_code == 302
    db_session.expire_all()
    assert Player.query.get(pid) is None


# ---------------------------------------------------------------------------
# FB-02 — WhatsApp group toggle/delete must be scoped to URL team
# ---------------------------------------------------------------------------


def _make_group(db_session, team_id, name, wa_id, active=True):
    group = WhatsAppGroup(
        team_id=team_id, group_name=name, group_wa_id=wa_id, active=active
    )
    db_session.add(group)
    db_session.commit()
    return group


def test_cross_org_group_toggle_and_delete_rejected(
    admin_client, db_session, default_team
):
    _, other_team = _make_other_org_team(db_session)
    foreign_group = _make_group(
        db_session, other_team.id, "Foreign Group", "120363000@foreign",
        active=True,
    )
    gid = foreign_group.id

    resp = admin_client.post(
        f"/auth/admin/teams/{default_team.id}/whatsapp-groups",
        data={"action": "toggle", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 404
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid).active is True

    resp = admin_client.post(
        f"/auth/admin/teams/{default_team.id}/whatsapp-groups",
        data={"action": "delete", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 404
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid) is not None


def test_same_org_other_team_group_toggle_and_delete_rejected(
    admin_client, db_session, default_org, default_team
):
    second_team = Team(
        name="Second Team", organization_id=default_org.id, slug="second-team"
    )
    db_session.add(second_team)
    db_session.commit()
    other_group = _make_group(
        db_session, second_team.id, "Second Team Group", "120363000@second",
        active=True,
    )
    gid = other_group.id

    resp = admin_client.post(
        f"/auth/admin/teams/{default_team.id}/whatsapp-groups",
        data={"action": "toggle", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 404
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid).active is True

    resp = admin_client.post(
        f"/auth/admin/teams/{default_team.id}/whatsapp-groups",
        data={"action": "delete", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 404
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid) is not None


def test_own_team_group_add_toggle_delete_works(
    admin_client, db_session, default_team
):
    url = f"/auth/admin/teams/{default_team.id}/whatsapp-groups"

    resp = admin_client.post(
        url,
        data={
            "action": "add",
            "group_name": "Own Group",
            "group_wa_id": " 120363000@own ",
        },
        follow_redirects=False,
    )
    assert resp.status_code == 302
    group = WhatsAppGroup.query.filter_by(team_id=default_team.id).first()
    assert group is not None
    assert group.group_name == "Own Group"
    assert group.group_wa_id == "120363000@own"
    assert group.active is True
    gid = group.id

    resp = admin_client.post(
        url,
        data={"action": "toggle", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid).active is False

    resp = admin_client.post(
        url,
        data={"action": "toggle", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid).active is True

    resp = admin_client.post(
        url,
        data={"action": "delete", "group_id": str(gid)},
        follow_redirects=False,
    )
    assert resp.status_code == 302
    db_session.expire_all()
    assert WhatsAppGroup.query.get(gid) is None
