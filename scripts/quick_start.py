import sys
from pathlib import Path
import os
import re

# Add project root to path
sys.path.append(str(Path(__file__).parent.parent))

from web import create_app
from core.models import db, bcrypt, User, Organization, Team, OrganizationMembership, TeamAssignment, PlayType, Game, Play


def _slugify(value, fallback="default"):
    """Turn a display name into a url-safe slug."""
    slug = re.sub(r"[^a-z0-9]+", "-", str(value or "").strip().lower()).strip("-")
    return slug or fallback


def _unique_org_slug(base_slug, exclude_id=None):
    candidate = base_slug
    suffix = 2
    while True:
        query = Organization.query.filter_by(slug=candidate)
        if exclude_id is not None:
            query = query.filter(Organization.id != exclude_id)
        if query.first() is None:
            return candidate
        candidate = f"{base_slug}-{suffix}"
        suffix += 1


def _unique_team_slug(org_id, base_slug, exclude_id=None):
    candidate = base_slug
    suffix = 2
    while True:
        query = Team.query.filter_by(organization_id=org_id, slug=candidate)
        if exclude_id is not None:
            query = query.filter(Team.id != exclude_id)
        if query.first() is None:
            return candidate
        candidate = f"{base_slug}-{suffix}"
        suffix += 1


def _ensure_org_and_team():
    """Resolve or create the default organization and team (slug-safe)."""
    org = Organization.query.order_by(Organization.id).first()
    if org is None:
        org = Organization(
            name="Default Organization",
            slug=_unique_org_slug("default-organization"),
        )
        db.session.add(org)
        db.session.flush()
    elif not org.slug:
        org.slug = _unique_org_slug(
            _slugify(org.name, "default-organization"), exclude_id=org.id
        )
        db.session.flush()

    team = Team.query.filter_by(
        organization_id=org.id, slug="default-team"
    ).first()
    if team is None:
        team = Team.query.filter_by(organization_id=org.id).order_by(Team.id).first()
    if team is None:
        team = Team(
            name="Default Team",
            organization_id=org.id,
            slug=_unique_team_slug(org.id, "default-team"),
        )
        db.session.add(team)
        db.session.flush()
    return org, team


def _ensure_play_types(team):
    """Ensure the default PlayTypes exist and are scoped to ``team``.

    PlayType.name is globally unique: link only legacy rows with no owner.
    A PlayType owned by another team is left untouched and reported as a
    conflict instead of being transferred.
    """
    created = []
    linked = []
    conflicts = []
    for t in ["Offense", "Defense", "Special"]:
        play_type = PlayType.query.filter_by(name=t).first()
        if play_type is None:
            db.session.add(PlayType(name=t, team_id=team.id))
            created.append(t)
        elif play_type.team_id == team.id:
            continue
        elif play_type.team_id is None:
            play_type.team_id = team.id
            linked.append(t)
        else:
            conflicts.append(t)
    if created or linked:
        db.session.commit()
    if created:
        print(f"Created PlayTypes: {', '.join(created)}")
    if linked:
        print(f"Linked PlayTypes to team: {', '.join(linked)}")
    if conflicts:
        print(
            "Warning: PlayTypes owned by another team (left unchanged): "
            + ", ".join(conflicts)
        )
    return created, linked, conflicts


def quick_start():
    app = create_app()
    with app.app_context():
        # 1. Create Tables
        db.create_all()

        # 2. Resolve/Create Org & Team first: PlayType.team_id is NOT NULL.
        org, team = _ensure_org_and_team()
        db.session.commit()

        # 3. Check/Create PlayTypes scoped to the team
        _ensure_play_types(team)

        # 4. Check/Create Admin
        # Use env vars if available, else defaults
        admin_email = os.getenv("ADMIN_EMAIL", "admin@local.com")
        admin_user = os.getenv("ADMIN_USERNAME", "admin")
        admin_pass = os.getenv("ADMIN_PASSWORD", "admin123")

        admin = User.query.filter_by(username=admin_user).first()
        if not admin:
            hashed_pw = bcrypt.generate_password_hash(admin_pass).decode("utf-8")

            admin = User(
                username=admin_user,
                email=admin_email,
                password_hash=hashed_pw,
                organization_id=org.id,
            )
            db.session.add(admin)
            db.session.flush()

            membership = OrganizationMembership(
                user_id=admin.id, organization_id=org.id, is_gm=True
            )
            db.session.add(membership)

            ta = TeamAssignment(user_id=admin.id, team_id=team.id, is_coach=True)
            db.session.add(ta)

            db.session.commit()
            print(f"Created Admin User: {admin_user} ({admin_email})")
        else:
            print("Admin user already exists")

        print("\nQuick start complete! You can now run 'flask run'")


if __name__ == "__main__":
    quick_start()
