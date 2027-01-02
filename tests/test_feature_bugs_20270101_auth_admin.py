"""Regression tests for the 2027-01-01 G3 auth-admin bug group.

- FB-08: ``create_user`` must actually send the WorkOS invitation and only
  claim the invitation was sent when that call succeeded. If the invitation
  fails, the local user is still created but the flash must say so truthfully
  without raising a 500.
- FB-09: ``delete_user`` must detach nullable user foreign keys
  (``ShareLink.created_by``, ``AdminAudit.actor_id``) before deleting the
  user so FK-enforcing databases (PostgreSQL, SQLite with
  ``PRAGMA foreign_keys=ON``) delete the user instead of returning a 500.
"""

from types import SimpleNamespace
from unittest.mock import patch

from sqlalchemy import text

from core.models import (
    AdminAudit,
    OrganizationMembership,
    ShareLink,
    TeamAssignment,
    User,
)


def _flashes(client):
    with client.session_transaction() as sess:
        return list(sess.get("_flashes", []))


# ---------------------------------------------------------------------------
# FB-08: create_user must send the WorkOS invitation
# ---------------------------------------------------------------------------


def test_create_user_sends_workos_invitation(admin_client, db_session):
    with patch(
        "web.routes.auth.create_workos_user",
        return_value=SimpleNamespace(id="wos-user-1"),
    ) as create_mock, patch(
        "web.routes.auth.send_workos_invitation"
    ) as invite_mock:
        resp = admin_client.post(
            "/auth/users/create",
            data={"email": "newuser@example.com"},
            follow_redirects=False,
        )

    assert resp.status_code == 302
    create_mock.assert_called_once_with(email="newuser@example.com")
    invite_mock.assert_called_once_with(email="newuser@example.com")

    db_session.expire_all()
    user = User.query.filter_by(email="newuser@example.com").first()
    assert user is not None
    assert user.workos_id == "wos-user-1"

    flashes = _flashes(admin_client)
    assert any(
        category == "success" and "invitation has been sent" in message.lower()
        for category, message in flashes
    ), flashes


def test_create_user_workos_create_failure_does_not_invite_or_create(
    admin_client, db_session
):
    with patch(
        "web.routes.auth.create_workos_user",
        side_effect=RuntimeError("workos down"),
    ), patch(
        "web.routes.auth.send_workos_invitation"
    ) as invite_mock:
        resp = admin_client.post(
            "/auth/users/create",
            data={"email": "failedcreate@example.com"},
            follow_redirects=False,
        )

    assert resp.status_code == 200
    invite_mock.assert_not_called()

    db_session.expire_all()
    assert (
        User.query.filter_by(email="failedcreate@example.com").first() is None
    )

    # The failure path renders create_user.html directly, which consumes the
    # flash into the response body rather than leaving it in the session.
    body = resp.get_data(as_text=True)
    assert "Failed to create user" in body
    assert "invitation has been sent" not in body.lower()

    flashes = _flashes(admin_client)
    assert not any(
        "invitation has been sent" in message.lower()
        for _category, message in flashes
    ), flashes


def test_create_user_invitation_failure_warns_and_keeps_user(
    admin_client, db_session
):
    with patch(
        "web.routes.auth.create_workos_user",
        return_value=SimpleNamespace(id="wos-user-2"),
    ), patch(
        "web.routes.auth.send_workos_invitation",
        side_effect=RuntimeError("workos unavailable"),
    ):
        resp = admin_client.post(
            "/auth/users/create",
            data={"email": "uninvited@example.com"},
            follow_redirects=False,
        )

    assert resp.status_code == 302

    db_session.expire_all()
    user = User.query.filter_by(email="uninvited@example.com").first()
    assert user is not None
    assert user.workos_id == "wos-user-2"

    flashes = _flashes(admin_client)
    assert not any(
        "invitation has been sent" in message.lower()
        for _category, message in flashes
    ), flashes
    assert any(
        category == "warning" and "could not be sent" in message.lower()
        for category, message in flashes
    ), flashes


# ---------------------------------------------------------------------------
# FB-09: delete_user must detach ShareLink / AdminAudit references
# ---------------------------------------------------------------------------


def test_delete_user_detaches_share_links_with_fk_enforcement(
    admin_client, db_session, admin_user, default_org, default_team
):
    target = User(
        username="coachx",
        email="coachx@test.com",
        organization_id=default_org.id,
    )
    target.set_password("pw123456")
    db_session.add(target)
    db_session.flush()
    db_session.add(
        OrganizationMembership(
            user_id=target.id, organization_id=default_org.id, is_gm=False
        )
    )
    db_session.add(
        TeamAssignment(
            user_id=target.id, team_id=default_team.id, is_coach=True
        )
    )
    link = ShareLink(
        team_id=default_team.id,
        target_type="game",
        target_id=1,
        token="x" * 43,
        created_by=target.id,
    )
    other_link = ShareLink(
        team_id=default_team.id,
        target_type="game",
        target_id=2,
        token="y" * 43,
        created_by=admin_user.id,
    )
    audit = AdminAudit(
        actor_id=target.id,
        organization_id=default_org.id,
        action="share.create",
        summary="target created a share link",
    )
    db_session.add_all([link, other_link, audit])
    db_session.commit()

    target_id = target.id
    link_id = link.id
    other_link_id = other_link.id
    audit_id = audit.id

    db_session.execute(text("PRAGMA foreign_keys=ON"))
    try:
        resp = admin_client.post(
            f"/auth/users/{target_id}/delete",
            follow_redirects=False,
        )
    finally:
        db_session.rollback()
        db_session.execute(text("PRAGMA foreign_keys=OFF"))

    assert resp.status_code == 302

    db_session.expire_all()
    assert User.query.get(target_id) is None

    detached = db_session.get(ShareLink, link_id)
    assert detached is not None
    assert detached.created_by is None

    unaffected = db_session.get(ShareLink, other_link_id)
    assert unaffected is not None
    assert unaffected.created_by == admin_user.id

    kept_audit = db_session.get(AdminAudit, audit_id)
    assert kept_audit is not None
    assert kept_audit.actor_id is None
