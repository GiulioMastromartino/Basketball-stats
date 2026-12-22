"""Regression tests for two UI template audit findings.

1. The sidebar team switcher POSTs to /switch-team via onchange, so it must
   carry a hidden csrf_token just like every other POST form; otherwise it
   fails with HTTP 400 in normal (CSRF-enabled) auth mode.
2. The Players card view used to render a fake Active / Inactive / All
   button group with no handlers or wiring; those dead controls are removed
   while the working Show Player / game type / exclude filters stay.
"""

import re

from core.models import (
    OrganizationMembership,
    Team,
    TeamAssignment,
    User,
    db,
)


def _make_user_with_two_teams(db_session, org, team):
    second = Team(
        name="Second Team",
        organization_id=org.id,
        slug="second-team",
    )
    db_session.add(second)
    db_session.flush()

    user = User(
        username="ui_audit_user",
        email="ui-audit@example.com",
        organization_id=org.id,
    )
    user.set_password("pw12345")
    db_session.add(user)
    db_session.flush()
    db_session.add(
        OrganizationMembership(user_id=user.id, organization_id=org.id, is_gm=False)
    )
    db_session.add(TeamAssignment(user_id=user.id, team_id=team.id))
    db_session.add(TeamAssignment(user_id=user.id, team_id=second.id))
    db_session.commit()
    return user, second


def _login_session(client, user, team_id):
    with client.session_transaction() as sess:
        sess["_user_id"] = str(user.id)
        sess["_fresh"] = True
        sess["current_team_id"] = team_id


def test_team_switcher_form_ships_csrf_token(
    app, db_session, default_org, default_team
):
    app.config["WTF_CSRF_ENABLED"] = True
    user, second_team = _make_user_with_two_teams(
        db_session, default_org, default_team
    )
    client = app.test_client()
    _login_session(client, user, default_team.id)

    response = client.get("/")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    match = re.search(
        r'<form[^>]*action="/switch-team"[^>]*>(.*?)</form>', html, re.S
    )
    assert match, "multi-team sidebar must render the switch-team form"
    form = match.group(1)
    token_match = re.search(
        r'<input[^>]*name="csrf_token"[^>]*value="([^"]+)"', form
    )
    assert token_match, "switch-team form is missing hidden csrf_token input"
    assert token_match.group(1), "csrf_token value should be populated"
    assert 'onchange="this.form.submit()"' in form

    # Without the token the POST is rejected by CSRFProtect.
    missing = client.post("/switch-team", data={"team_id": second_team.id})
    assert missing.status_code == 400

    # With the rendered token the switch succeeds.
    ok = client.post(
        "/switch-team",
        data={"team_id": second_team.id, "csrf_token": token_match.group(1)},
    )
    assert ok.status_code == 302
    with client.session_transaction() as sess:
        assert sess["current_team_id"] == second_team.id


def test_players_cards_have_no_dead_activity_filter_buttons(
    app, db_session, default_org, default_team
):
    user, _ = _make_user_with_two_teams(db_session, default_org, default_team)
    client = app.test_client()
    _login_session(client, user, default_team.id)

    response = client.get("/players")
    assert response.status_code == 200
    html = response.get_data(as_text=True)

    for label, extra in (
        ("Active", " active"),
        ("Inactive", ""),
        ("All", ""),
    ):
        assert (
            f'<button type="button" class="btn btn-outline{extra}">{label}</button>'
            not in html
        ), f"dead {label!r} filter button must be removed"

    # Working filter controls are kept.
    assert 'id="playerCardFilter"' in html
    assert 'id="gameTypeFilter"' in html
    assert 'id="excludePlayerFilter"' in html
